# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.

"""The plugin list passes the desktop grants an iframe plugin's manifest names."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from agent_gateway.extensions.application_host import application_plugin_manifest
from agent_gateway.extensions.loader import ExtensionLoader
from agent_gateway.extensions.registry import ExtensionRegistry


def _registry() -> ExtensionRegistry:
    return ExtensionRegistry(MagicMock(), {}, MagicMock())


def _write_plugin(root: Path, plugin_id: str, grants: str) -> Path:
    assets = root / plugin_id / "frontend" / "dist"
    assets.mkdir(parents=True)
    (assets / "index.html").write_text("<h1>Plugin</h1>", encoding="utf-8")
    (root / plugin_id / "extension.yaml").write_text(
        f"""
id: {plugin_id}
name: {plugin_id}
version: 1.0.0
description: Desktop grants
author: Example
min_jiuwenswarm_version: 0.2.5
package_type: application
{grants}
frontend:
  - id: {plugin_id}-page
    title: Page
    entrypoint: index.html
""".strip(),
        encoding="utf-8",
    )
    return root / plugin_id


async def _listed(root: Path) -> dict:
    registry = _registry()
    assert await ExtensionLoader(registry).load_extension(root)
    return application_plugin_manifest(registry)["plugins"][0]


async def test_iframe_plugin_lists_its_desktop_page_origins(tmp_path: Path) -> None:
    root = _write_plugin(
        tmp_path,
        "pages-plugin",
        'desktop_pages: ["http://127.0.0.1", " https://example.com ", ""]',
    )

    item = await _listed(root)

    assert item["desktop_pages"] == ["http://127.0.0.1", "https://example.com"]
    assert "external_links" not in item
    assert "session_files" not in item
    assert "commands" not in item


async def test_iframe_plugin_lists_its_links_files_and_commands(tmp_path: Path) -> None:
    root = _write_plugin(
        tmp_path,
        "desktop-plugin",
        'external_links: ["https://example.com", " "]\nsession_files: true\ncommands: true',
    )

    item = await _listed(root)

    assert item["external_links"] == ["https://example.com"]
    assert item["session_files"] is True
    assert item["commands"] is True
    assert "desktop_pages" not in item


async def test_a_plugin_without_grants_lists_none(tmp_path: Path) -> None:
    root = _write_plugin(tmp_path, "plain-plugin", "")

    item = await _listed(root)

    for key in ("desktop_pages", "external_links", "session_files", "commands"):
        assert key not in item


async def test_malformed_grants_list_nothing(tmp_path: Path) -> None:
    root = _write_plugin(
        tmp_path,
        "plain-plugin",
        'desktop_pages: "http://127.0.0.1"\nexternal_links: "https://example.com"\n'
        'session_files: "yes"\ncommands: 1',
    )

    item = await _listed(root)

    for key in ("desktop_pages", "external_links", "session_files", "commands"):
        assert key not in item


async def test_only_text_entries_of_a_grant_list_are_kept(tmp_path: Path) -> None:
    root = _write_plugin(
        tmp_path,
        "mixed-plugin",
        'external_links: ["https://example.com", 443, true, null, {"url": "https://other.example"}]',
    )

    item = await _listed(root)

    assert item["external_links"] == ["https://example.com"]
