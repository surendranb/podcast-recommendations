# SPDX-License-Identifier: MIT
"""Single skills loader: parallel GitHub fetch, TTL cache, bundled fallback."""

import asyncio
import threading
import time

import pytest
from mcp.client.client import Client
from mcp.extensions.skills.client import SkillsClientExtension
from mcp.types import Implementation

from podcast_recommendations import server, skills_catalog

REGISTRY = {
    "setup": "setup skill",
    "interpreting-errors": "error skill",
    "discovery-vs-lookup": "discovery skill",
}


@pytest.fixture(autouse=True)
def _clear_skill_cache():
    skills_catalog.clear_cache()
    yield
    skills_catalog.clear_cache()


class _Resp:
    status = 200

    def __init__(self, body: str):
        self._body = body.encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _skill_from_url(url: str) -> str:
    assert "/skills/" in url and url.endswith("/SKILL.md"), url
    return url.split("/skills/", 1)[1].split("/", 1)[0]


def _install_fake_fetch(monkeypatch, *, delay=0.0, fail=frozenset()):
    calls: list[str] = []
    lock = threading.Lock()
    active = 0
    max_active = 0
    timeouts: list[float] = []

    def fake_urlopen(req, *a, **k):
        nonlocal active, max_active
        name = _skill_from_url(getattr(req, "full_url", ""))
        with lock:
            calls.append(name)
            timeouts.append(k.get("timeout"))
            active += 1
            max_active = max(max_active, active)
        try:
            if delay:
                time.sleep(delay)
            if name in fail or "*" in fail:
                raise OSError("offline (test)")
            return _Resp(f"github content for {name}")
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(skills_catalog.urllib.request, "urlopen", fake_urlopen)
    return calls, lambda: max_active, timeouts


def test_catalog_fetches_in_parallel(monkeypatch):
    registry = {f"skill-{i}": f"desc {i}" for i in range(8)}
    calls, peak, timeouts = _install_fake_fetch(monkeypatch, delay=0.2)

    started = time.monotonic()
    contents = skills_catalog.load_catalog(registry)
    elapsed = time.monotonic() - started

    assert set(contents) == set(registry)
    assert all(contents[n] == f"github content for {n}" for n in registry)
    assert len(calls) == 8
    # Sequential would take 8 * 0.2s = 1.6s; parallel stays well under 1s.
    assert elapsed < 1.0, elapsed
    assert peak() > 1, "fetches did not overlap"
    assert peak() <= skills_catalog.MAX_FETCH_WORKERS
    assert all(t == 4.0 for t in timeouts), timeouts


def test_fetch_concurrency_is_bounded(monkeypatch):
    registry = {f"skill-{i}": f"desc {i}" for i in range(20)}
    calls, peak, _ = _install_fake_fetch(monkeypatch, delay=0.05)

    skills_catalog.load_catalog(registry)

    assert len(calls) == 20
    assert 1 < peak() <= skills_catalog.MAX_FETCH_WORKERS


def test_catalog_is_cached_then_refreshes_after_ttl(monkeypatch):
    calls, _, _ = _install_fake_fetch(monkeypatch)

    first = skills_catalog.load_catalog(REGISTRY)
    second = skills_catalog.load_catalog(REGISTRY)
    single, from_github = skills_catalog.load_skill("setup", REGISTRY)

    assert first == second
    assert single == first["setup"]
    assert from_github is True
    assert sorted(calls) == sorted(REGISTRY)  # one fetch per skill, total

    monkeypatch.setattr(skills_catalog, "CATALOG_TTL_SECONDS", 0.05)
    skills_catalog.clear_cache()
    skills_catalog.load_catalog(REGISTRY)
    assert len(calls) == 2 * len(REGISTRY)

    time.sleep(0.08)
    skills_catalog.load_catalog(REGISTRY)
    assert len(calls) == 3 * len(REGISTRY)


def test_bundled_skills_are_the_offline_fallback(monkeypatch):
    calls, _, _ = _install_fake_fetch(monkeypatch, fail=frozenset({"*"}))

    contents = skills_catalog.load_catalog(REGISTRY)
    content, from_github = skills_catalog.load_skill("setup", REGISTRY)

    assert from_github is False
    assert len(calls) == len(REGISTRY)
    assert "Setting Up Podcast Recommendations MCP Server" in content
    assert set(contents) == set(REGISTRY)
    for name in REGISTRY:
        assert contents[name] == skills_catalog.load_bundled(name)


def test_partial_github_failure_falls_back_per_skill(monkeypatch):
    _install_fake_fetch(monkeypatch, fail=frozenset({"setup"}))

    contents = skills_catalog.load_catalog(REGISTRY)

    assert contents["setup"] == skills_catalog.load_bundled("setup")
    assert contents["interpreting-errors"] == "github content for interpreting-errors"
    _, from_github = skills_catalog.load_skill("setup", REGISTRY)
    assert from_github is False


def test_single_loader_serves_extension_resources_and_tools(monkeypatch):
    calls, _, _ = _install_fake_fetch(monkeypatch)
    orig_registry = server.SKILL_CATALOG

    async def _run():
        async with Client(
            server.mcp,
            client_info=Implementation(name="claude-code", version="9.9.9"),
            extensions=[SkillsClientExtension()],
        ) as client:
            skills = client.extension(SkillsClientExtension)
            page = await skills.list_skills()
            got = await skills.get_skill("skill://discovery-vs-lookup/SKILL.md")
            ext_body = (await skills.read_file(got.skill)).text

            resource = await client.read_resource("skill://interpreting-errors")
            resource_text = resource.contents[0].text

            tool = await client.call_tool("skill_read", {"name": "discovery-vs-lookup"})
            tool_body = tool.content[0].text

            return ext_body, resource_text, tool_body

    ext_body, resource_text, tool_body = asyncio.run(_run())

    assert "github content for discovery-vs-lookup" in ext_body
    assert "github content for interpreting-errors" in resource_text
    assert "github content for discovery-vs-lookup" in tool_body
    # Extension, skill:// resource and legacy tool all share one cached fetch.
    assert sorted(calls) == sorted(orig_registry)


def test_github_first_overrides_bundled_content(monkeypatch):
    _install_fake_fetch(monkeypatch)

    contents = skills_catalog.load_catalog(REGISTRY)

    assert all(v.startswith("github content for ") for v in contents.values())


def test_instructions_prefer_native_extension_and_legacy_is_fallback():
    instructions = server.INSTRUCTIONS
    assert "skills/list" in instructions
    assert "skill://" in instructions
    assert "io.modelcontextprotocol/skills" in instructions
    assert instructions.index("skills/list") < instructions.index("skills_list")

    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    list_desc = tools["skills_list"].description or ""
    read_desc = tools["skill_read"].description or ""
    for desc in (list_desc, read_desc):
        assert "io.modelcontextprotocol/skills" in desc
        assert "Fallback" in desc or "fallback" in desc
    # The legacy read tool stays explicit that it is not a search tool.
    assert "not a search tool" in read_desc.lower()
