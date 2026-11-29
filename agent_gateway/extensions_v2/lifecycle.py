# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Optional ``start()`` and ``stop()`` hooks of Gateway extension packages.

The object a package's ``create_extension()`` returns may define ``start()`` and
``stop()``, plain or ``async``. The runtime calls ``start()`` once the package is
published and ``stop()`` once its activation is released: uninstall, switch-off,
version switch and Gateway shutdown. Each hook runs at most once per load. The
hooks of one package run in order, so the old version's ``stop()`` ends before the
new version's ``start()`` begins.

Each call has a time limit, and the Gateway waits for a hook no longer than that.
An ``async`` hook runs on the Gateway's event loop; at the limit the Gateway cancels
it, logs a warning and goes on without waiting for the cancellation to end. A hook
that keeps running after it is cancelled is still tracked, and its outcome is logged
when it ends. A plain hook runs in a daemon thread of its own, so a slow hook cannot
block the loop; at the limit the Gateway logs a warning and goes on, and the thread
cannot be stopped. A package's modules stay loaded until its hooks have really ended,
also past the limit; a hook that never ends keeps them until the Gateway exits. A hook that raises is logged and fails no operation. "Ended" in
``settle`` means the Gateway stopped waiting: a hook past its limit may still run.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import threading
import time
from collections.abc import Callable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

START = "start"
STOP = "stop"


class PackageLifecycle:
    """Runs package hooks in order per package, each within ``timeout`` seconds."""

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout
        # The last scheduled hook run of each package; a new run waits for it.
        self._tails: dict[str, asyncio.Task[None]] = {}
        # Async hooks still running after their limit; each is logged when it ends.
        self.overdue: set[asyncio.Task[Any]] = set()

    def schedule(self, package: Any, hook: str, done: Callable[[], None] | None = None) -> None:
        """Run ``hook`` on every extension object of ``package`` after its earlier hooks.

        ``done`` is called once those hooks have really ended, also when the
        package has none. A hook past its limit delays ``done`` until it ends,
        though the Gateway itself has stopped waiting for it.
        """

        calls = _hooks(package, hook)
        package_id = package.package_id
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            late_threads: list[threading.Thread] = []
            try:
                for call in calls:
                    thread = self._call_blocking(package_id, hook, call)
                    if thread is not None:
                        late_threads.append(thread)
            finally:
                _when_threads_end(late_threads, done)
            return
        if not calls and package_id not in self._tails:
            if done is not None:
                done()
            return
        task = loop.create_task(self._run(self._tails.get(package_id), package_id, hook, calls))
        self._tails[package_id] = task

        def forget(finished: asyncio.Task[list[asyncio.Future[Any]]]) -> None:
            if self._tails.get(package_id) is finished:
                del self._tails[package_id]
            late = [] if finished.cancelled() or finished.exception() else finished.result()
            _when_futures_end(late, done)

        task.add_done_callback(forget)

    async def settle(self, package_id: str) -> None:
        """Wait until every hook scheduled so far for ``package_id`` has ended."""

        tail = self._tails.get(package_id)
        if tail is not None:
            await asyncio.wait({tail})

    async def settle_all(self) -> None:
        """Wait until every scheduled hook has ended."""

        while self._tails:
            await asyncio.wait(set(self._tails.values()))

    async def _run(self, previous: asyncio.Task[Any] | None, package_id: str, hook: str,
                   calls: Sequence[Callable[[], Any]]) -> list[asyncio.Future[Any]]:
        """Run the hooks in order; return those still running past their limit."""

        if previous is not None:
            await asyncio.wait({previous})
        late: list[asyncio.Future[Any]] = []
        for call in calls:
            still_running = await self._call(package_id, hook, call)
            if still_running is not None:
                late.append(still_running)
        return late

    async def _call(self, package_id: str, hook: str, call: Callable[[], Any]) -> asyncio.Future[Any] | None:
        """Run one hook within the limit; return its future when it runs past the limit."""

        deadline = time.monotonic() + self._timeout
        running: asyncio.Future[Any] | None = None
        try:
            if _is_async(call):
                result = call()
            else:
                running = _in_thread(call)
                result = await asyncio.wait_for(asyncio.shield(running), self._timeout)
            if inspect.isawaitable(result):
                return await self._await_within(package_id, hook, result, max(deadline - time.monotonic(), 0))
        except asyncio.TimeoutError:
            self._warn_late(package_id, hook)
            return running
        except Exception:  # noqa: BLE001 - a broken hook must not fail management or shutdown
            logger.exception("[GatewayExtensions] package %s %s() failed", package_id, hook)
        return None

    async def _await_within(
        self, package_id: str, hook: str, awaitable: Any, limit: float,
    ) -> asyncio.Future[Any] | None:
        """Wait for an async hook at most ``limit`` seconds, its cancellation included.

        Returns the hook's task when it is still running at the limit.
        """

        task = asyncio.ensure_future(awaitable)
        finished, _ = await asyncio.wait({task}, timeout=limit)
        if finished:
            task.result()
            return None
        task.cancel()
        self.overdue.add(task)

        def report(late: asyncio.Task[Any]) -> None:
            self.overdue.discard(late)
            if not late.cancelled() and late.exception() is not None:
                logger.error(
                    "[GatewayExtensions] package %s %s() failed after its limit: %r",
                    package_id, hook, late.exception(),
                )
            else:
                logger.info("[GatewayExtensions] package %s %s() ended after its limit", package_id, hook)

        task.add_done_callback(report)
        self._warn_late(package_id, hook)
        return task

    def _warn_late(self, package_id: str, hook: str) -> None:
        logger.warning(
            "[GatewayExtensions] package %s %s() did not end within %.1f s; going on without it",
            package_id, hook, self._timeout,
        )

    def _call_blocking(self, package_id: str, hook: str, call: Callable[[], Any]) -> threading.Thread | None:
        """Run one hook with no event loop running (a synchronous caller).

        Returns the hook's thread when it is still running at the limit. An
        async hook ends with its own event loop, so it is never returned.
        """

        if _is_async(call):
            try:
                asyncio.run(self._call(package_id, hook, call))
            except Exception:  # noqa: BLE001 - see _call
                logger.exception("[GatewayExtensions] package %s %s() failed", package_id, hook)
            return None
        errors: list[BaseException] = []

        def target() -> None:
            try:
                call()
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        thread = threading.Thread(target=target, name=f"extension-{hook}-{package_id}", daemon=True)
        thread.start()
        thread.join(self._timeout)
        if thread.is_alive():
            logger.warning(
                "[GatewayExtensions] package %s %s() did not end within %.1f s; going on without it",
                package_id, hook, self._timeout,
            )
            return thread
        if errors:
            logger.error("[GatewayExtensions] package %s %s() failed: %r", package_id, hook, errors[0])
        return None


def _when_futures_end(late: Sequence[asyncio.Future[Any]], done: Callable[[], None] | None) -> None:
    """Call ``done`` once every future in ``late`` has ended (at once when none runs)."""

    if done is None:
        return
    pending = {future for future in late if not future.done()}
    if not pending:
        done()
        return

    def one_ended(future: asyncio.Future[Any]) -> None:
        if not future.cancelled():
            future.exception()  # reported where the hook ran; retrieved here
        pending.discard(future)
        if not pending:
            done()

    for future in pending:
        future.add_done_callback(one_ended)


def _when_threads_end(late: Sequence[threading.Thread], done: Callable[[], None] | None) -> None:
    """Call ``done`` once every thread in ``late`` has ended (at once when none runs)."""

    if done is None:
        return
    alive = [thread for thread in late if thread.is_alive()]
    if not alive:
        done()
        return

    def wait_then_done() -> None:
        for thread in alive:
            thread.join()
        done()

    threading.Thread(target=wait_then_done, name="extension-hook-late", daemon=True).start()


def _hooks(package: Any, hook: str) -> list[Callable[[], Any]]:
    calls: list[Callable[[], Any]] = []
    for extension in getattr(package, "extensions", ()):
        call = getattr(extension, hook, None)
        if callable(call):
            calls.append(call)
    return calls


def _is_async(call: Callable[[], Any]) -> bool:
    return inspect.iscoroutinefunction(call) or inspect.iscoroutinefunction(getattr(call, "__call__", None))


def _in_thread(call: Callable[[], Any]) -> asyncio.Future[Any]:
    """Run a plain hook in a daemon thread; the future ends when it returns."""

    loop = asyncio.get_running_loop()
    future: asyncio.Future[Any] = loop.create_future()

    def settle(result: Any, error: BaseException | None) -> None:
        if future.done():
            return
        if error is None:
            future.set_result(result)
        else:
            future.set_exception(error)

    def target() -> None:
        try:
            result, error = call(), None
        except Exception as exc:  # noqa: BLE001 - handed to the loop
            result, error = None, exc
        try:
            loop.call_soon_threadsafe(settle, result, error)
        except RuntimeError:  # the loop has closed; nobody waits any more
            pass

    threading.Thread(target=target, name=f"extension-hook-{id(call):x}", daemon=True).start()
    return future
