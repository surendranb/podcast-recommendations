# SPDX-License-Identifier: MIT
"""Skills over MCP extension (`io.modelcontextprotocol/skills`, SEP-2640).

Advertises the extension through the MCP SDK's `Skills` provider, serving
`skills/list`, `skills/get`, `resources/directory/read`, and the
`skill://<skill-name>/SKILL.md` resources. Content comes from the shared
GitHub-first, TTL-cached loader in `skills_catalog`, so the extension, the
`skill://` resources, and the legacy `skills_list` / `skill_read` tools serve
the same canonical `skills/<name>/SKILL.md` files. The tools remain the
fallback for clients that do not implement the extension.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping

from mcp.extensions.skills.catalog import SkillCatalog
from mcp.extensions.skills.server import Skills

from . import skills_catalog

_FRONTMATTER_RE = re.compile(r"\A---\r?\n.*?\r?\n---[ \t]*(?:\r?\n|\Z)", re.DOTALL)


def _skill_body(raw: str) -> str:
    """The markdown body with any legacy frontmatter stripped and one trailing newline."""
    body = _FRONTMATTER_RE.sub("", raw, count=1).lstrip("\r\n").rstrip()
    return body + "\n"


def conformant_skill_md(name: str, description: str, raw: str) -> str:
    """A spec-conformant SKILL.md: required name/description frontmatter + the skill body.

    SEP-2640 requires the frontmatter name to match the last segment of the skill's
    URI path, so the extension normalizes the legacy tool payloads (which may start
    with `title:` or with no frontmatter at all) instead of serving them verbatim.
    """
    return (
        "---\n"
        f"name: {name}\n"
        f"description: {json.dumps(description, ensure_ascii=False)}\n"
        "---\n\n"
        f"{_skill_body(raw)}"
    )


def build_catalog(
    registry: Mapping[str, str],
    contents: Mapping[str, str],
) -> SkillCatalog:
    """One skill per registry entry whose content is currently available."""
    files: dict[str, str] = {}
    for name, description in registry.items():
        raw = contents.get(name)
        if raw is not None:
            files[f"{name}/SKILL.md"] = conformant_skill_md(name, description, raw)
    return SkillCatalog(files)


def build_skills_extension(
    registry: Mapping[str, str],
) -> Skills:
    """The Skills extension provider, backed by the shared cached loader."""

    async def _get_catalog(_ctx) -> SkillCatalog:
        contents = await asyncio.to_thread(skills_catalog.load_catalog, registry)
        return build_catalog(registry, contents)

    return Skills(get_catalog=_get_catalog)
