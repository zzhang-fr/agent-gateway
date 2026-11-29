# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""Unit tests for listing the models an external CLI offers."""

import asyncio
import sys
import types
from types import SimpleNamespace

import pytest

from agent_gateway.common import external_cli_models as models_module
from agent_gateway.common.external_cli_models import ExternalCliLoginError


def _codex_model(model, *, hidden=False, is_default=False, efforts=("low", "high")):
    return SimpleNamespace(
        model=model,
        display_name=model.upper(),
        description=f"{model} for coding",
        hidden=hidden,
        is_default=is_default,
        supported_reasoning_efforts=[
            SimpleNamespace(reasoning_effort=SimpleNamespace(value=effort)) for effort in efforts
        ],
    )


@pytest.fixture
def fake_sdks(monkeypatch: pytest.MonkeyPatch):
    """Stand-ins for the two SDKs, answering as Codex's App Server and Claude Code's initialize do."""
    seen: dict[str, object] = {}

    class FakeCodexConfig:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeAsyncCodex:
        def __init__(self, config):
            seen["codex_config"] = config.kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            seen["codex_closed"] = True

        async def models(self):
            seen["codex_listings"] = int(seen.get("codex_listings", 0)) + 1
            if seen.get("codex_slow"):
                await asyncio.sleep(10)
            if "codex_release" in seen:
                await seen["codex_release"].wait()
            return SimpleNamespace(
                data=seen.get("codex_data", [
                    _codex_model("gpt-6-sol", is_default=True),
                    _codex_model("gpt-6-luna", efforts=("low",)),
                    _codex_model("codex-auto-review", hidden=True),
                ]),
                next_cursor=None,
            )

    class FakeOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeClaudeClient:
        def __init__(self, options):
            seen["claude_options"] = options.kwargs

        async def connect(self):
            seen["claude_connected"] = True

        async def get_server_info(self):
            return seen.get("claude_info", {
                "commands": [],
                "models": [
                    {"value": "default", "displayName": "Default (recommended)", "description": "Use the default model",
                     "supportedEffortLevels": ["low", "high"]},
                    {"value": "sonnet", "displayName": "Sonnet", "description": "For routine tasks"},
                    {"displayName": "no value"},
                ],
            })

        async def disconnect(self):
            seen["claude_disconnected"] = True

    monkeypatch.setitem(sys.modules, "openai_codex",
                        types.SimpleNamespace(AsyncCodex=FakeAsyncCodex, CodexConfig=FakeCodexConfig))
    monkeypatch.setitem(sys.modules, "claude_agent_sdk",
                        types.SimpleNamespace(ClaudeSDKClient=FakeClaudeClient, ClaudeAgentOptions=FakeOptions))
    monkeypatch.setattr(models_module, "resolve_external_cli_login_path", lambda cli_agent: f"/opt/{cli_agent}")
    return seen


@pytest.mark.asyncio
async def test_codex_models_come_from_its_app_server_without_hidden_ones(fake_sdks) -> None:
    listed = await models_module.list_external_cli_models("codex")

    assert listed["cli_agent"] == "codex"
    assert listed["models"] == [
        {"model": "gpt-6-sol", "display_name": "GPT-6-SOL", "description": "gpt-6-sol for coding",
         "efforts": ["low", "high"], "is_default": True},
        {"model": "gpt-6-luna", "display_name": "GPT-6-LUNA", "description": "gpt-6-luna for coding",
         "efforts": ["low"], "is_default": False},
    ]
    assert fake_sdks["codex_config"]["codex_bin"] == "/opt/codex"
    assert fake_sdks["codex_closed"] is True


@pytest.mark.asyncio
async def test_claude_models_come_from_its_initialize_answer(fake_sdks) -> None:
    listed = await models_module.list_external_cli_models("claude")

    assert [model["model"] for model in listed["models"]] == ["default", "sonnet"]
    assert listed["models"][0]["is_default"] is True
    assert listed["models"][0]["efforts"] == ["low", "high"]
    assert listed["models"][1] == {"model": "sonnet", "display_name": "Sonnet", "description": "For routine tasks",
                                   "efforts": [], "is_default": False}
    assert fake_sdks["claude_options"] == {"cli_path": "/opt/claude", "setting_sources": []}
    assert fake_sdks["claude_disconnected"] is True


@pytest.mark.asyncio
async def test_a_cli_that_reports_no_models_fails_the_listing(fake_sdks) -> None:
    fake_sdks["claude_info"] = {"commands": []}
    with pytest.raises(ExternalCliLoginError) as raised:
        await models_module.list_external_cli_models("claude")
    assert raised.value.code == "MODELS_UNAVAILABLE"
    assert fake_sdks["claude_disconnected"] is True


@pytest.mark.asyncio
async def test_a_cli_that_does_not_answer_in_time_fails_the_listing(fake_sdks, monkeypatch) -> None:
    fake_sdks["codex_slow"] = True
    monkeypatch.setattr(models_module, "MODELS_TIMEOUT_S", 0.05)
    with pytest.raises(ExternalCliLoginError) as raised:
        await models_module.list_external_cli_models("codex")
    assert raised.value.code == "TIMEOUT"


@pytest.mark.asyncio
async def test_another_cli_or_a_missing_one_is_refused(fake_sdks, monkeypatch) -> None:
    with pytest.raises(ExternalCliLoginError) as raised:
        await models_module.list_external_cli_models("gemini")
    assert raised.value.code == "BAD_REQUEST"

    def missing(cli_agent):
        raise ExternalCliLoginError("Codex is not installed here.", "CLI_NOT_FOUND")

    monkeypatch.setattr(models_module, "resolve_external_cli_login_path", missing)
    with pytest.raises(ExternalCliLoginError) as raised:
        await models_module.list_external_cli_models("codex")
    assert raised.value.code == "CLI_NOT_FOUND"


@pytest.mark.asyncio
@pytest.mark.parametrize("cli_agent", ["claude", "codex"])
async def test_a_catalog_with_no_model_to_run_fails_the_listing(fake_sdks, cli_agent) -> None:
    # Claude Code reports an empty list; Codex reports hidden models only.
    fake_sdks["claude_info"] = {"models": [{"displayName": "no value"}]}
    fake_sdks["codex_data"] = [_codex_model("codex-auto-review", hidden=True)]
    with pytest.raises(ExternalCliLoginError) as raised:
        await models_module.list_external_cli_models(cli_agent)
    assert raised.value.code == "MODELS_UNAVAILABLE"


@pytest.mark.asyncio
async def test_a_request_during_a_listing_shares_it(fake_sdks) -> None:
    fake_sdks["codex_release"] = asyncio.Event()
    first = asyncio.create_task(models_module.list_external_cli_models("codex"))
    await asyncio.sleep(0)
    second = asyncio.create_task(models_module.list_external_cli_models("codex"))
    await asyncio.sleep(0)
    fake_sdks["codex_release"].set()

    assert await first == await second
    assert fake_sdks["codex_listings"] == 1
    # A request after the listing ended starts a new one.
    await models_module.list_external_cli_models("codex")
    assert fake_sdks["codex_listings"] == 2


@pytest.mark.asyncio
async def test_a_request_that_waits_is_answered_within_the_budget_of_its_arrival(fake_sdks, monkeypatch) -> None:
    fake_sdks["codex_slow"] = True
    monkeypatch.setattr(models_module, "MODELS_TIMEOUT_S", 0.2)
    loop = asyncio.get_running_loop()
    first = asyncio.create_task(models_module.list_external_cli_models("codex"))
    await asyncio.sleep(0.1)
    arrived = loop.time()
    with pytest.raises(ExternalCliLoginError) as raised:
        await models_module.list_external_cli_models("codex")
    assert raised.value.code == "TIMEOUT"
    assert loop.time() - arrived < 0.2
    with pytest.raises(ExternalCliLoginError):
        await first
    assert fake_sdks["codex_listings"] == 1


@pytest.mark.asyncio
async def test_a_cancelled_request_leaves_the_shared_listing_running(fake_sdks) -> None:
    fake_sdks["codex_release"] = asyncio.Event()
    first = asyncio.create_task(models_module.list_external_cli_models("codex"))
    await asyncio.sleep(0)
    second = asyncio.create_task(models_module.list_external_cli_models("codex"))
    await asyncio.sleep(0)
    first.cancel()
    await asyncio.sleep(0)
    fake_sdks["codex_release"].set()

    assert [model["model"] for model in (await second)["models"]] == ["gpt-6-sol", "gpt-6-luna"]
    assert first.cancelled()
