# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for running an external CLI's own sign-in from a client without a terminal."""

import asyncio
import os
import sys
from pathlib import Path

import pytest

from agent_gateway.common import external_cli_login as login_module
from agent_gateway.common.external_cli_login import (
    ExternalCliLoginError,
    ExternalCliLogins,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the stand-in CLIs are POSIX scripts")

# Stand-ins for the two CLIs, driven by the same arguments and output as the real ones: Claude Code prints its link as
# a terminal hyperlink and asks for the code on a terminal only; Codex prints a link and a device code and waits.
# Each refuses to sign in when it would open a browser here or when a model API key would stand in for the account.
# The client that starts the sign-ins of a test; another client is a new object.
ME = object()

_CLAUDE = r'''
import json, os, sys
store = os.environ["FAKE_CLI_HOME"] + "/.credentials.json"
args = sys.argv[1:]
if args[:2] == ["auth", "status"]:
    signed_in = os.path.exists(store)
    print(json.dumps({"loggedIn": signed_in, "authMethod": "claude.ai" if signed_in else "none"}))
    sys.exit(0 if signed_in else 1)
if args[:2] == ["auth", "login"]:
    if not os.isatty(0):
        print("Raw mode is not supported", flush=True)
        sys.exit(1)
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("BROWSER") != "/bin/false":
        print("an API key in the environment, or a browser to open", flush=True)
        sys.exit(3)
    url = "https://claude.com/cai/oauth/authorize?code=true&response_type=code&code_challenge_method=S256&state=s1"
    print("Opening browser to sign in…")
    print(f"If the browser didn't open, visit: \x1b]8;;{url}\x07{url}\x1b]8;;\x07")
    sys.stdout.write("Paste code here if prompted > ")
    sys.stdout.flush()
    code = sys.stdin.readline().strip()
    if code == "good-code":
        open(store, "w").write("{}")
        print("Login successful.", flush=True)
        sys.exit(0)
    print("OAuth error: Invalid code", flush=True)
    sys.exit(1)
sys.exit(2)
'''

_CODEX = r'''
import os, sys, time
store = os.environ["FAKE_CLI_HOME"] + "/auth.json"
args = sys.argv[1:]
if args == ["login", "status"]:
    if os.path.exists(store):
        print("Logged in using ChatGPT")
        sys.exit(0)
    print("Not logged in")
    sys.exit(1)
if args == ["login", "--device-auth"]:
    if os.environ.get("BROWSER") != "/bin/false":
        sys.exit(3)
    print("1. Open this link in your browser and sign in to your account")
    print("   \x1b[94mhttps://auth.openai.com/codex/device\x1b[0m")
    print("2. Enter this one-time code \x1b[90m(expires in 15 minutes)\x1b[0m")
    print("   \x1b[94mABCD-12345\x1b[0m", flush=True)
    while not os.path.exists(os.environ["FAKE_CLI_HOME"] + "/confirmed"):
        time.sleep(0.05)
    open(store, "w").write("{}")
    print("Successfully logged in", flush=True)
    sys.exit(0)
sys.exit(2)
'''


@pytest.fixture
def cli_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    scripts = {}
    for name, body in (("claude", _CLAUDE), ("codex", _CODEX)):
        script = tmp_path / name
        script.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
        script.chmod(0o755)
        scripts[name] = str(script)
    monkeypatch.setenv("FAKE_CLI_HOME", str(home))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-key")
    monkeypatch.setattr(login_module, "resolve_external_cli_login_path", lambda cli_agent: scripts[cli_agent])
    return home


@pytest.mark.asyncio
async def test_claude_sign_in_relays_link_and_takes_pasted_code(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    before = await logins.status("claude", ME)
    assert before["status"] == "none" and before["signed_in"] is False

    started = await logins.start("claude", ME)
    assert started["status"] == "waiting"
    assert started["url"].startswith("https://claude.com/cai/oauth/authorize?")
    assert "\x1b" not in started["url"] and started["url"].endswith("state=s1")
    assert started["wants_code"] is True

    finished = await logins.submit_code("claude", "good-code", ME)
    assert finished["status"] == "done"
    assert finished["signed_in"] is True and finished["auth_method"] == "claude.ai"
    assert (cli_home / ".credentials.json").is_file()
    assert (await logins.status("claude", ME))["status"] == "none"


@pytest.mark.asyncio
async def test_claude_sign_in_reports_a_wrong_code(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    await logins.start("claude", ME)
    failed = await logins.submit_code("claude", "bad-code", ME)
    assert failed["status"] == "failed" and failed["signed_in"] is False
    assert "Invalid code" in failed["message"]
    assert not (cli_home / ".credentials.json").exists()


@pytest.mark.asyncio
async def test_code_is_refused_while_no_cli_asks_for_one(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    with pytest.raises(ExternalCliLoginError) as raised:
        await logins.submit_code("claude", "good-code", ME)
    assert raised.value.code == "LOGIN_NOT_WAITING"
    await logins.start("codex", ME)
    with pytest.raises(ExternalCliLoginError):
        await logins.submit_code("codex", "good-code", ME)
    await logins.close()


@pytest.mark.asyncio
async def test_cancel_stops_the_cli_and_leaves_no_sign_in(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    first = await logins.start("claude", ME)
    again = await logins.start("claude", ME)
    assert again["url"] == first["url"]
    cancelled = await logins.cancel("claude", ME)
    assert cancelled["status"] == "none" and cancelled["signed_in"] is False
    assert not (cli_home / ".credentials.json").exists()


@pytest.mark.asyncio
async def test_a_sign_in_belongs_to_the_client_that_started_it(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    other = object()
    started = await logins.start("claude", ME)
    assert started["started_here"] is True and started["wants_code"] is True

    seen = await logins.status("claude", other)
    assert seen["status"] == "waiting" and seen["started_here"] is False
    assert seen["url"] == "" and seen["user_code"] == "" and seen["wants_code"] is False
    for operation in (lambda: logins.submit_code("claude", "good-code", other), lambda: logins.cancel("claude", other)):
        with pytest.raises(ExternalCliLoginError) as raised:
            await operation()
        assert raised.value.code == "LOGIN_STARTED_ELSEWHERE"
    assert (await logins.status("claude", ME))["url"] == started["url"]

    # Starting from another client stops the running sign-in and starts its own.
    first = logins._runs["claude"]
    taken = await logins.start("claude", other)
    assert first.done and logins._runs["claude"] is not first
    assert taken["started_here"] is True and taken["url"] == started["url"]
    mine = await logins.status("claude", ME)
    assert mine["started_here"] is False and mine["url"] == ""
    finished = await logins.submit_code("claude", "good-code", other)
    assert finished["status"] == "done" and finished["signed_in"] is True


@pytest.mark.asyncio
async def test_codex_sign_in_relays_link_and_device_code(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    started = await logins.start("codex", ME)
    assert started["status"] == "waiting"
    assert started["url"] == "https://auth.openai.com/codex/device"
    assert started["user_code"] == "ABCD-12345"
    assert started["wants_code"] is False

    (cli_home / "confirmed").write_text("", encoding="utf-8")
    for _ in range(100):
        state = await logins.status("codex", ME)
        if state["status"] != "waiting":
            break
        await asyncio.sleep(0.05)
    assert state["status"] == "done"
    assert state["signed_in"] is True and state["auth_method"] == "chatgpt"


@pytest.mark.asyncio
async def test_unknown_cli_is_refused(cli_home: Path) -> None:
    with pytest.raises(ExternalCliLoginError) as raised:
        await ExternalCliLogins().status("gemini", ME)
    assert raised.value.code == "BAD_REQUEST"


def test_missing_cli_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    from agent_gateway.common.config_panel import config_set_handlers

    monkeypatch.setattr(login_module.shutil, "which", lambda name: None)
    monkeypatch.setattr(config_set_handlers, "external_cli_managed_cli_path", lambda cli_agent: "")
    monkeypatch.setattr("agent_gateway.common.config.get_config", dict)
    with pytest.raises(ExternalCliLoginError) as raised:
        login_module.resolve_external_cli_login_path("codex")
    assert raised.value.code == "CLI_NOT_FOUND"


def test_the_configured_cli_comes_first(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from agent_gateway.common.config_panel import config_set_handlers

    configured = tmp_path / "my-claude"
    configured.write_text("", encoding="utf-8")
    managed = tmp_path / "managed-claude"
    managed.write_text("", encoding="utf-8")
    monkeypatch.setattr(config_set_handlers, "external_cli_managed_cli_path", lambda cli_agent: str(managed))
    monkeypatch.setattr(
        "agent_gateway.common.config.get_config",
        lambda: {"modes": {"team": {"jiuwen_team": {"external_cli_agents": [
            {"cli_agent": "codex", "cli_path": "/elsewhere/codex"}, {"cli_agent": "claude", "cli_path": str(configured)},
        ]}}}},
    )
    assert login_module.resolve_external_cli_login_path("claude") == str(configured)
    monkeypatch.setattr("agent_gateway.common.config.get_config", dict)
    assert login_module.resolve_external_cli_login_path("claude") == str(managed)


@pytest.mark.asyncio
async def test_a_code_of_more_than_one_printable_line_is_refused(cli_home: Path) -> None:
    logins = ExternalCliLogins()
    await logins.start("claude", ME)
    for code in ("good-code\nmore", "good\x1bcode", "x" * 1025, "   "):
        with pytest.raises(ExternalCliLoginError) as raised:
            await logins.submit_code("claude", code, ME)
        assert raised.value.code == "BAD_REQUEST"
    state = await logins.status("claude", ME)
    assert state["status"] == "waiting" and state["wants_code"] is True
    finished = await logins.submit_code("claude", "  good-code  ", ME)
    assert finished["status"] == "done" and finished["signed_in"] is True


@pytest.mark.asyncio
async def test_a_sign_in_nobody_finishes_stops(cli_home: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(login_module, "LOGIN_TIMEOUT_S", 0.3)
    logins = ExternalCliLogins()
    started = await logins.start("codex", ME)
    assert started["status"] == "waiting"
    await asyncio.sleep(0.8)
    state = await logins.status("codex", ME)
    assert state["status"] == "failed" and state["signed_in"] is False
    assert "did not finish in time" in state["message"]
    assert not (cli_home / "auth.json").exists()


@pytest.mark.asyncio
async def test_a_cli_that_cannot_run_is_reported(cli_home: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    broken = tmp_path / "broken"
    broken.write_text("not a program", encoding="utf-8")
    broken.chmod(0o644)
    monkeypatch.setattr(login_module, "resolve_external_cli_login_path", lambda cli_agent: str(broken))
    for operation in (ExternalCliLogins().status, ExternalCliLogins().start):
        with pytest.raises(ExternalCliLoginError) as raised:
            await operation("codex", ME)
        assert raised.value.code == "CLI_NOT_FOUND"
