# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""A cancelled start of the extension runtime shuts down what it started."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from agent_gateway.channel_manager.base import RobotMessageRouter
from agent_gateway.channel_manager.web.web_connect import WebChannel, WebChannelConfig
from agent_gateway.extensions_v2 import assembly
from agent_gateway.extensions_v2.management import local_cli


@pytest.mark.asyncio
async def test_a_cancelled_start_shuts_the_runtime_down(monkeypatch) -> None:
    starting = asyncio.Event()
    calls: list[str] = []

    class Runtime:
        async def start(self) -> None:
            calls.append("start")
            starting.set()
            await asyncio.Event().wait()

        async def shutdown(self) -> None:
            calls.append("shutdown")

    runtime = Runtime()
    monkeypatch.setattr(assembly, "_ASSEMBLY", None)
    monkeypatch.setattr(assembly, "load_gateway_config", lambda _config: SimpleNamespace(enabled=True))
    monkeypatch.setattr(
        assembly, "_build_assembly", lambda _channel, _settings: SimpleNamespace(runtime=runtime),
    )

    install = asyncio.create_task(assembly.install_gateway_extensions(object()))
    await asyncio.wait_for(starting.wait(), timeout=5)
    install.cancel()
    with pytest.raises(asyncio.CancelledError):
        await install

    assert calls == ["start", "shutdown"]
    assert assembly.get_gateway_assembly() is None


@pytest.mark.asyncio
async def test_stopping_the_channel_while_the_local_cli_starts_undoes_the_installation(monkeypatch) -> None:
    cli_starting = asyncio.Event()
    calls: list[str] = []

    class Runtime:
        async def start(self) -> None:
            calls.append("start")

        async def shutdown(self) -> None:
            calls.append("shutdown")

    async def stuck_cli(_runtime) -> None:
        cli_starting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(assembly, "_ASSEMBLY", None)
    monkeypatch.setattr(assembly, "load_gateway_config", lambda _config: SimpleNamespace(enabled=True))
    monkeypatch.setattr(
        assembly, "_build_assembly", lambda _channel, _settings: SimpleNamespace(runtime=Runtime()),
    )
    monkeypatch.setattr(local_cli, "start_local_cli", stuck_cli)
    channel = WebChannel(WebChannelConfig(enabled=True, host="127.0.0.1", port=0), RobotMessageRouter())
    channel._extensions_start = asyncio.create_task(channel.ensure_extensions())  # pylint: disable=protected-access
    await asyncio.wait_for(cli_starting.wait(), timeout=5)
    assert assembly.get_gateway_assembly() is not None

    await asyncio.wait_for(channel.stop(), timeout=5)

    assert calls == ["start", "shutdown"]
    assert assembly.get_gateway_assembly() is None
