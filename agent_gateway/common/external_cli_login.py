# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Sign an external CLI in to its own account from a client that has no terminal.

Claude Code and Codex keep their own sign-in, which an External Harness session
runs on. Each CLI has a sign-in command meant for a terminal: ``claude auth
login`` prints a link and then asks for the code the browser shows, and only
asks on a terminal; ``codex login --device-auth`` prints a link and a one-time
device code and waits until the browser confirms it. This module runs that
command where the Gateway runs, relays the link and the device code, types the
pasted code into the CLI, and reads the CLI's own status command for the sign-in
state. The CLI writes the sign-in where it reads it, so the next session of an
agent server on the same machine and account runs on it.

One sign-in per CLI runs at a time. A sign-in nobody finishes ends after
``LOGIN_TIMEOUT_S``. Each sign-in belongs to the client that started it (its
``initiator``, the WebChannel connection): only that client sees its link and
device code, types the code, cancels it or reads how it ended. Another client
sees that a sign-in runs; starting one from it stops the running one and starts
its own. The WebChannel admits only the host's owner to these requests.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import time
from collections import deque
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

LOGIN_TIMEOUT_S = 900.0
STATUS_TIMEOUT_S = 20.0
_STOP_TIMEOUT_S = 10.0
_CODE_ANSWER_TIMEOUT_S = 15.0
_LINK_WAIT_S = 3.0
_LINE_LIMIT = 4000
_CODE_LIMIT = 1024
# Escape sequences: CSI (colours, cursor), OSC 8 hyperlinks (the link text stays), carriage returns.
_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\]8;[^\x07\x1b]*(?:\x07|\x1b\\)|\r")
_URL = re.compile(r"https://\S+")
_DEVICE_CODE = re.compile(r"^[A-Z0-9]{4,5}-[A-Z0-9]{4,6}$")
# Credentials of the model API in the environment would stand in for the account sign-in.
_ACCOUNT_SHADOWING_KEYS = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")


class ExternalCliLoginError(Exception):
    """A request about an external CLI that cannot be served; ``code`` is the WebChannel error code."""

    def __init__(self, message: str, code: str = "BAD_REQUEST") -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class _CliLoginSpec:
    label: str
    login: tuple[str, ...]
    status: tuple[str, ...]
    # Claude Code asks for the pasted code only on a terminal.
    terminal: bool


_SPECS: dict[str, _CliLoginSpec] = {
    "claude": _CliLoginSpec("Claude Code", ("auth", "login"), ("auth", "status", "--json"), True),
    "codex": _CliLoginSpec("Codex", ("login", "--device-auth"), ("login", "status"), False),
}


def external_cli_login_kinds() -> tuple[str, ...]:
    """Return the CLI kinds whose sign-in the Gateway can run."""
    return tuple(_SPECS)


def _spec(cli_agent: str) -> _CliLoginSpec:
    spec = _SPECS.get(cli_agent)
    if spec is None:
        raise ExternalCliLoginError(f"unsupported external cli agent: {cli_agent}")
    return spec


def resolve_external_cli_login_path(cli_agent: str) -> str:
    """Return the CLI an External Harness session of ``cli_agent`` runs.

    The configured ``cli_path`` comes first, then the CLI bundled with the
    provider's SDK, then the one on ``PATH``.

    Raises:
        ExternalCliLoginError: With code ``CLI_NOT_FOUND`` when there is none.
    """
    from agent_gateway.common.config import EXTERNAL_CLI_AGENTS_CONFIG_PATH, get_config
    from agent_gateway.common.config_panel.config_set_handlers import (
        external_cli_managed_cli_path,
    )
    from agent_gateway.common.windows_cli_paths import resolve_preserved_cli_path

    spec = _spec(cli_agent)
    configured = ""
    entries: Any = get_config()
    for segment in EXTERNAL_CLI_AGENTS_CONFIG_PATH:
        entries = entries.get(segment) if isinstance(entries, dict) else None
    for entry in entries if isinstance(entries, list) else []:
        if isinstance(entry, dict) and entry.get("cli_agent") == cli_agent:
            configured = str(entry.get("cli_path") or "").strip()
    found = (
        resolve_preserved_cli_path(configured)
        if configured
        else external_cli_managed_cli_path(cli_agent) or shutil.which(cli_agent) or ""
    )
    if not found or not os.path.isfile(found):
        raise ExternalCliLoginError(f"{spec.label} is not installed here.", "CLI_NOT_FOUND")
    return found


def _login_environment() -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _ACCOUNT_SHADOWING_KEYS}
    # The person opens the link on their own device; nothing opens a browser where the Gateway runs.
    env.update({"BROWSER": "/bin/false", "NO_COLOR": "1", "TERM": "dumb"})
    return env


async def read_external_cli_auth(cli_agent: str) -> dict[str, Any]:
    """Read the CLI's sign-in state through its own status command.

    Returns:
        ``signed_in`` and the CLI's ``auth_method`` (``none`` when signed out).
    """
    spec = _spec(cli_agent)
    try:
        process = await asyncio.create_subprocess_exec(
            resolve_external_cli_login_path(cli_agent),
            *spec.status,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=_login_environment(),
            start_new_session=True,
        )
    except OSError as exc:
        raise ExternalCliLoginError(f"{spec.label} could not report its sign-in: {exc}", "CLI_NOT_FOUND") from None
    try:
        output, _ = await asyncio.wait_for(process.communicate(), STATUS_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise ExternalCliLoginError(f"{spec.label} did not report its sign-in in time.", "TIMEOUT") from None
    text = output.decode(errors="replace").strip()
    if cli_agent == "claude":
        try:
            report = json.loads(text)
        except json.JSONDecodeError:
            report = {}
        signed_in = bool(report.get("loggedIn"))
        method = str(report.get("authMethod") or ("unknown" if signed_in else "none"))
    else:
        signed_in = process.returncode == 0
        lowered = text.lower()
        method = (
            "none" if not signed_in
            else "chatgpt" if "chatgpt" in lowered
            else "api_key" if "api key" in lowered
            else "unknown"
        )
    return {"signed_in": signed_in, "auth_method": method}


class _CliLogin:
    """One sign-in in progress: the CLI's output line by line, and a way to type the code it asks for."""

    def __init__(self, cli_agent: str, initiator: object) -> None:
        self.cli_agent = cli_agent
        self.initiator = initiator
        self.spec = _spec(cli_agent)
        self.started_at = time.time()
        self.lines: deque[str] = deque(maxlen=60)
        self.returncode: int | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.StreamReader | None = None
        self._transport: asyncio.BaseTransport | None = None
        self._write_fd: int | None = None
        self._pending = b""
        self._typed = ""
        self._asked = 0
        self._answered = 0
        self._seen = 0
        self._pump: asyncio.Task[None] | None = None
        self._expiry: asyncio.Task[None] | None = None

    @property
    def done(self) -> bool:
        return self.returncode is not None

    async def start(self, cli_path: str) -> None:
        command = (cli_path, *self.spec.login)
        env = _login_environment()
        loop = asyncio.get_running_loop()
        if self.spec.terminal:
            import fcntl
            import pty
            import struct
            import termios

            master, slave = pty.openpty()
            try:
                # Wide enough that the CLI never wraps its sign-in link.
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 4000, 0, 0))
                self._process = await asyncio.create_subprocess_exec(
                    *command, stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True,
                )
            except OSError:
                os.close(master)
                raise
            finally:
                os.close(slave)
            self._write_fd = os.dup(master)
            self._reader = asyncio.StreamReader()
            self._transport, _ = await loop.connect_read_pipe(
                lambda: asyncio.StreamReaderProtocol(self._reader), os.fdopen(master, "rb", buffering=0),
            )
        else:
            self._process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
                env=env,
                start_new_session=True,
            )
            self._reader = self._process.stdout
        self._pump = asyncio.create_task(self._read())
        self._expiry = asyncio.create_task(self._expire())

    async def _read(self) -> None:
        assert self._process is not None and self._reader is not None
        try:
            while True:
                try:
                    chunk = await self._reader.read(4096)
                except OSError:
                    # A terminal reports EIO once the CLI has closed it.
                    chunk = b""
                if not chunk:
                    break
                self._take(chunk)
            self.returncode = await self._process.wait()
        except asyncio.CancelledError:
            # The process is shutting down: the CLI must not wait for a person nobody relays to.
            with contextlib.suppress(ProcessLookupError):
                self._process.kill()
            raise
        finally:
            self._close_terminal()

    def _take(self, chunk: bytes) -> None:
        self._pending += chunk
        *lines, self._pending = self._pending.split(b"\n")
        for raw in lines:
            self._line(_ESCAPES.sub("", raw.decode(errors="replace")).strip())
        # A prompt without a line end ("Paste code here if prompted >") is a line of its own.
        text = _ESCAPES.sub("", self._pending.decode(errors="replace")).strip()
        if text.endswith(">"):
            self._line(text)
            self._pending = b""

    def _line(self, text: str) -> None:
        if not text or text == self._typed:
            return
        self.lines.append(text[:_LINE_LIMIT])
        self._seen += 1
        if "paste code" in text.lower():
            self._asked = self._seen

    def link(self) -> str:
        for line in self.lines:
            match = _URL.search(line)
            if match:
                return match.group(0).rstrip(".,)")
        return ""

    def device_code(self) -> str:
        return next((line for line in self.lines if _DEVICE_CODE.match(line)), "")

    def wants_code(self) -> bool:
        """Whether the CLI asks for a code it has not been given yet."""
        return self.spec.terminal and not self.done and self._asked > self._answered

    def tail(self) -> str:
        return "\n".join(list(self.lines)[-8:])

    async def type_code(self, code: str) -> None:
        self._typed = code.strip()
        self._answered = self._asked
        data = (self._typed + "\n").encode()
        if self._write_fd is not None:
            os.write(self._write_fd, data)
        elif self._process is not None and self._process.stdin is not None:
            self._process.stdin.write(data)
            await self._process.stdin.drain()

    async def _expire(self) -> None:
        await asyncio.sleep(LOGIN_TIMEOUT_S)
        if not self.done:
            self._expiry = None
            await self.cancel()
            self.lines.append(f"{self.spec.label} sign-in did not finish in time.")

    async def cancel(self) -> None:
        """Stop the CLI (killed if it does not stop within a few seconds) and close its terminal."""
        if self._expiry is not None and self._expiry is not asyncio.current_task():
            self._expiry.cancel()
        self._expiry = None
        process = self._process
        if process is None:
            return
        try:
            if process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), _STOP_TIMEOUT_S)
                except TimeoutError:
                    process.kill()
            if self._pump is not None:
                await asyncio.wait_for(asyncio.shield(self._pump), _STOP_TIMEOUT_S)
        except (ProcessLookupError, TimeoutError, OSError):
            pass
        finally:
            if process.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
            if self.returncode is None:
                self.returncode = process.returncode if process.returncode is not None else -9
            self._close_terminal()

    def _close_terminal(self) -> None:
        if self._transport is not None:
            self._transport.close()
            self._transport = None
        if self._write_fd is not None:
            with contextlib.suppress(OSError):
                os.close(self._write_fd)
            self._write_fd = None


class ExternalCliLogins:
    """The sign-ins of the external CLIs, one at a time per CLI."""

    def __init__(self) -> None:
        self._runs: dict[str, _CliLogin] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock(self, cli_agent: str) -> asyncio.Lock:
        return self._locks.setdefault(cli_agent, asyncio.Lock())

    async def status(self, cli_agent: str, initiator: object) -> dict[str, Any]:
        """Return the sign-in state of ``cli_agent`` as ``initiator`` sees it.

        ``status`` is ``none`` (no sign-in runs), ``starting``, ``waiting``
        (the link is shown), ``done`` or ``failed``. ``url`` is the sign-in
        page, ``user_code`` Codex's device code, ``wants_code`` whether Claude
        Code asks for the pasted code, ``message`` the CLI's last lines of a
        failed sign-in, and ``signed_in`` and ``auth_method`` what the CLI's
        status command reports. ``started_here`` says whether ``initiator``
        started the sign-in; for another client ``url``, ``user_code``,
        ``wants_code`` and ``message`` stay empty, and a sign-in that ended
        reads as the CLI's status.
        """
        spec = _spec(cli_agent)
        state: dict[str, Any] = {
            "cli_agent": cli_agent,
            "status": "none",
            "url": "",
            "user_code": "",
            "wants_code": False,
            "message": "",
            "started_here": False,
        }
        run = self._runs.get(cli_agent)
        mine = run is not None and run.initiator is initiator
        if run is not None and not run.done:
            state.update(status="waiting" if run.link() else "starting", signed_in=False, auth_method="none")
            if mine:
                state.update(
                    url=run.link(), user_code=run.device_code(), wants_code=run.wants_code(), started_here=True,
                )
            return state
        state.update(await read_external_cli_auth(cli_agent))
        if run is not None and mine:
            self._runs.pop(cli_agent, None)
            await run.cancel()
            succeeded = run.returncode == 0 and state["signed_in"]
            state.update(
                status="done" if succeeded else "failed",
                message="" if succeeded else run.tail() or f"{spec.label} sign-in ended.",
            )
        return state

    async def start(self, cli_agent: str, initiator: object) -> dict[str, Any]:
        """Start the CLI's sign-in for ``initiator``, or return the one it already runs.

        A sign-in another client started is stopped first.
        """
        spec = _spec(cli_agent)
        if spec.terminal and os.name == "nt":
            command = " ".join((cli_agent, *spec.login))
            raise ExternalCliLoginError(
                f"{spec.label} asks for its sign-in code on a terminal only. Run `{command}` in a terminal.",
                "UNSUPPORTED",
            )
        async with self._lock(cli_agent):
            run = self._runs.get(cli_agent)
            if run is None or run.done or run.initiator is not initiator:
                if run is not None:
                    self._runs.pop(cli_agent, None)
                    await run.cancel()
                run = _CliLogin(cli_agent, initiator)
                try:
                    await run.start(resolve_external_cli_login_path(cli_agent))
                except OSError as exc:
                    raise ExternalCliLoginError(
                        f"{spec.label} could not start its sign-in: {exc}", "CLI_NOT_FOUND"
                    ) from None
                self._runs[cli_agent] = run
                logger.info("[external-cli] %s sign-in started", cli_agent)
        deadline = time.monotonic() + _LINK_WAIT_S
        while not run.link() and not run.done and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        return await self.status(cli_agent, initiator)

    def _own(self, cli_agent: str, initiator: object) -> _CliLogin | None:
        """The sign-in of ``cli_agent``; one another client started is refused."""
        run = self._runs.get(cli_agent)
        if run is not None and run.initiator is not initiator:
            raise ExternalCliLoginError(
                f"Another window started this {_spec(cli_agent).label} sign-in. Start it again here.",
                "LOGIN_STARTED_ELSEWHERE",
            )
        return run

    async def submit_code(self, cli_agent: str, code: str, initiator: object) -> dict[str, Any]:
        """Type the code the browser showed into the CLI and wait for its answer.

        The code is one line of printable text, at most ``_CODE_LIMIT`` characters.
        """
        spec = _spec(cli_agent)
        code = code.strip()
        if not code:
            raise ExternalCliLoginError("code is required")
        if len(code) > _CODE_LIMIT or any(ord(char) < 32 or ord(char) == 127 for char in code):
            raise ExternalCliLoginError("code must be one line of printable text")
        async with self._lock(cli_agent):
            run = self._own(cli_agent, initiator)
            if run is None or not run.wants_code():
                raise ExternalCliLoginError(
                    f"{spec.label} is not asking for a code. Start the sign-in again.", "LOGIN_NOT_WAITING"
                )
            await run.type_code(code)
        deadline = time.monotonic() + _CODE_ANSWER_TIMEOUT_S
        while not run.done and time.monotonic() < deadline:
            await asyncio.sleep(0.1)
        return await self.status(cli_agent, initiator)

    async def cancel(self, cli_agent: str, initiator: object) -> dict[str, Any]:
        """Stop ``initiator``'s sign-in; the state is then what the CLI's status command reports."""
        _spec(cli_agent)
        async with self._lock(cli_agent):
            if self._own(cli_agent, initiator) is not None:
                run = self._runs.pop(cli_agent)
                await run.cancel()
                logger.info("[external-cli] %s sign-in cancelled", cli_agent)
        return await self.status(cli_agent, initiator)

    async def close(self) -> None:
        runs = list(self._runs.values())
        self._runs.clear()
        await asyncio.gather(*(run.cancel() for run in runs), return_exceptions=True)


_LOGINS: ExternalCliLogins | None = None


def external_cli_logins() -> ExternalCliLogins:
    """Return the process's sign-ins."""
    global _LOGINS
    if _LOGINS is None:
        _LOGINS = ExternalCliLogins()
    return _LOGINS
