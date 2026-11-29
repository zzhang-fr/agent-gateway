# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The extension runtime starts with the WebChannel, before any client sends a frame."""

from __future__ import annotations

import asyncio

import pytest

from agent_gateway.channel_manager.base import RobotMessageRouter
from agent_gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig
from agent_gateway.transport import uvicorn_listener


class _Listener:
    """A listener that starts at once and runs until it is closed."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.closed = asyncio.Event()

    async def start(self) -> None:
        return None

    async def wait_ready(self) -> None:
        return None

    async def wait_closed(self) -> None:
        await self.closed.wait()

    async def stop(self) -> None:
        self.closed.set()


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> WebChannel:
    monkeypatch.setattr(uvicorn_listener, "UvicornListener", _Listener)
    monkeypatch.setattr(
        "agent_gateway.channel_manager.web.web_channel_app.build_web_channel_app", lambda _channel: object(),
    )
    return WebChannel(WebChannelConfig(enabled=True, host="127.0.0.1", port=0), RobotMessageRouter())


@pytest.mark.asyncio
async def test_the_extension_runtime_starts_without_a_client(channel, monkeypatch) -> None:
    started = asyncio.Event()

    async def ensure_extensions(ws=None) -> None:
        assert ws is None
        started.set()

    monkeypatch.setattr(channel, "ensure_extensions", ensure_extensions)
    serving = asyncio.create_task(channel.start())

    await asyncio.wait_for(started.wait(), timeout=5)

    channel._listener.closed.set()  # pylint: disable=protected-access
    await asyncio.wait_for(serving, timeout=5)


@pytest.mark.asyncio
async def test_a_failed_start_is_logged_and_the_channel_keeps_serving(channel, monkeypatch, caplog) -> None:
    async def ensure_extensions(ws=None) -> None:
        raise RuntimeError("no runtime")

    monkeypatch.setattr(channel, "ensure_extensions", ensure_extensions)
    serving = asyncio.create_task(channel.start())
    for _ in range(100):
        if "the extension runtime did not start" in caplog.text:
            break
        await asyncio.sleep(0.01)

    assert "the extension runtime did not start: no runtime" in caplog.text
    assert not serving.done()
    channel._listener.closed.set()  # pylint: disable=protected-access
    await asyncio.wait_for(serving, timeout=5)
