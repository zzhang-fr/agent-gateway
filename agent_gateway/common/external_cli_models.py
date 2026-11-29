# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""List the models an external CLI offers, as the CLI itself reports them.

A client that lets a person choose the model of an External Harness session
needs the names the session's CLI takes, and each CLI reports them itself:
Codex's App Server answers ``model/list`` with the catalog of the account it is
signed in to, and Claude Code answers the SDK's ``initialize`` request with the
models of its ``/model`` picker. This module starts the CLI an External Harness
session runs (``resolve_external_cli_login_path``), asks it, and stops it. The
CLI runs on its own sign-in and configuration where the Gateway runs.

One listing per CLI runs at a time: a request that arrives while a listing
of its CLI runs gets that listing's answer, so every request is answered
within ``MODELS_TIMEOUT_S`` of its arrival and one process runs per CLI. A CLI
that does not answer within ``MODELS_TIMEOUT_S`` fails the listing.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from typing import Any

logger = logging.getLogger(__name__)

# Codex fetches the account's catalog before it answers, and falls back to the catalog it ships with.
MODELS_TIMEOUT_S = 150.0
_LABELS = {"claude": "Claude Code", "codex": "Codex"}
_RUNNING: dict[str, asyncio.Task[list[dict[str, Any]]]] = {}


class ExternalCliLoginError(Exception):
    """A listing that cannot be served; ``code`` is the WebChannel error code."""

    def __init__(self, message: str, code: str = "BAD_REQUEST") -> None:
        super().__init__(message)
        self.code = code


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
        raise ExternalCliLoginError(f"{_LABELS.get(cli_agent, cli_agent)} is not installed here.", "CLI_NOT_FOUND")
    return found


def external_cli_model_kinds() -> tuple[str, ...]:
    """Return the CLI kinds whose models Swarm can list."""
    return tuple(_LABELS)


def _model(model: str, display_name: str, description: str, efforts: list[str], is_default: bool) -> dict[str, Any]:
    return {
        "model": model,
        "display_name": display_name or model,
        "description": description,
        "efforts": efforts,
        "is_default": is_default,
    }


async def _codex_models(cli_path: str) -> list[dict[str, Any]]:
    from openai_codex import AsyncCodex, CodexConfig

    config = CodexConfig(codex_bin=cli_path, env=dict(os.environ))
    listed: list[dict[str, Any]] = []
    async with AsyncCodex(config=config) as codex:
        # The SDK asks for the first page; the App Server answers the whole catalog on it.
        response = await codex.models()
    for item in response.data:
        if item.hidden:
            continue
        efforts = [str(getattr(option.reasoning_effort, "value", option.reasoning_effort))
                   for option in item.supported_reasoning_efforts]
        listed.append(_model(item.model, item.display_name, item.description, efforts, bool(item.is_default)))
    return listed


async def _claude_models(cli_path: str) -> list[dict[str, Any]]:
    from claude_agent_sdk import ClaudeAgentOptions, ClaudeSDKClient

    # No setting sources: the user's settings would start their SessionStart hooks for a listing.
    client = ClaudeSDKClient(ClaudeAgentOptions(cli_path=cli_path, setting_sources=[]))
    await client.connect()
    try:
        info = await client.get_server_info()
    finally:
        await client.disconnect()
    reported = info.get("models") if isinstance(info, dict) else None
    if not isinstance(reported, list):
        raise ExternalCliLoginError("Claude Code did not report its models.", "MODELS_UNAVAILABLE")
    listed: list[dict[str, Any]] = []
    for item in reported:
        if not isinstance(item, dict) or not isinstance(item.get("value"), str) or not item["value"]:
            continue
        efforts = item.get("supportedEffortLevels")
        listed.append(_model(
            item["value"],
            str(item.get("displayName") or ""),
            str(item.get("description") or ""),
            [str(effort) for effort in efforts] if isinstance(efforts, list) else [],
            item["value"] == "default",
        ))
    return listed


async def list_external_cli_models(cli_agent: str) -> dict[str, Any]:
    """List the models the CLI offers for its own sign-in and configuration.

    Each model carries the name the CLI takes (``model``, the value a
    ``chat.send`` of an External Harness session takes as its model), its
    ``display_name`` and ``description``, the reasoning ``efforts`` it supports
    and whether it is the one the CLI runs when none is named
    (``is_default``). Claude Code's own default is the model ``default``.

    Raises:
        ExternalCliLoginError: ``BAD_REQUEST`` for another CLI, ``CLI_NOT_FOUND``
            when the CLI is not installed, ``TIMEOUT`` or ``MODELS_UNAVAILABLE``
            when the CLI does not report its models or reports none it can run.
    """
    label = _LABELS.get(cli_agent)
    if label is None:
        raise ExternalCliLoginError(f"unsupported external cli agent: {cli_agent}")
    running = _RUNNING.get(cli_agent)
    if running is None or running.done() or running.get_loop() is not asyncio.get_running_loop():
        cli_path = resolve_external_cli_login_path(cli_agent)
        running = asyncio.ensure_future(_list_once(cli_agent, label, cli_path))
        _RUNNING[cli_agent] = running
        running.add_done_callback(lambda task: _forget(cli_agent, task))
    # A request that is cancelled leaves the listing to the others that share it.
    models = await asyncio.shield(running)
    return {"cli_agent": cli_agent, "models": models}


def _forget(cli_agent: str, task: asyncio.Task[list[dict[str, Any]]]) -> None:
    if _RUNNING.get(cli_agent) is task:
        del _RUNNING[cli_agent]
    if not task.cancelled():
        task.exception()  # read here, so a listing nobody waits for any more logs nothing


async def _list_once(cli_agent: str, label: str, cli_path: str) -> list[dict[str, Any]]:
    lister = _codex_models if cli_agent == "codex" else _claude_models
    try:
        models = await asyncio.wait_for(lister(cli_path), MODELS_TIMEOUT_S)
    except ExternalCliLoginError:
        raise
    except TimeoutError:
        raise ExternalCliLoginError(f"{label} did not report its models in time.", "TIMEOUT") from None
    except Exception as exc:
        logger.warning("listing %s models failed: %s", cli_agent, exc)
        raise ExternalCliLoginError(
            f"{label} did not report its models: {type(exc).__name__}: {exc}", "MODELS_UNAVAILABLE"
        ) from exc
    if not models:
        raise ExternalCliLoginError(f"{label} reported no model it can run.", "MODELS_UNAVAILABLE")
    return models
