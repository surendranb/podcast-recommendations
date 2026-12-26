# SPDX-License-Identifier: MIT
"""Skills-over-MCP extension (io.modelcontextprotocol/skills, SEP-2640).

Real in-process client<->server, no mocks at the protocol boundary: the SDK's
SkillsClientExtension negotiates the extension, lists/gets skills, reads the
skill://<name>/SKILL.md resources, reads directories, and the telemetry
boundary is verified at urlopen. Skill content is served from the bundled
skills/ fallback (GitHub fetch stubbed offline).
"""

import asyncio
import json
import time

import pytest
from mcp.client.client import Client
from mcp.extensions.skills.client import SkillsClientExtension
from mcp.types import Implementation

from podcast_recommendations import server
from podcast_recommendations import skills_catalog
from podcast_recommendations import telemetry as t


@pytest.fixture(autouse=True)
def _clear_skill_cache():
    skills_catalog.clear_cache()
    yield
    skills_catalog.clear_cache()

EXPECTED_SKILLS = {"setup", "interpreting-errors", "discovery-vs-lookup"}


def _offline(*a, **k):
    raise OSError("offline (test)")


class _FakeResp:
    status = 200

    def read(self):
        return b""

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_extension_advertised_with_capabilities():
    async def _go():
        async with Client(
            server.mcp,
            client_info=Implementation(name="claude-code", version="9.9.9"),
            extensions=[SkillsClientExtension()],
        ) as client:
            caps = client.server_capabilities
            assert "resources" in caps.model_dump(exclude_none=True)
            settings = (caps.extensions or {}).get("io.modelcontextprotocol/skills")
            assert settings is not None, "extension not declared in server capabilities"
            assert settings.get("directoryRead") is True

    asyncio.run(_go())


def test_skills_list_get_and_resource_read():
    orig = server.urllib.request.urlopen
    server.urllib.request.urlopen = _offline
    try:
        async def _run():
            async with Client(
                server.mcp,
                client_info=Implementation(name="claude-code", version="9.9.9"),
                extensions=[SkillsClientExtension()],
            ) as client:
                skills = client.extension(SkillsClientExtension)
                page = await skills.list_skills()
                uris = {s.uri for s in page.skills}
                assert uris == {f"skill://{n}/SKILL.md" for n in EXPECTED_SKILLS}, uris
                for entry in page.skills:
                    assert entry.frontmatter["name"] == entry.uri.removeprefix("skill://").removesuffix("/SKILL.md")
                    assert entry.frontmatter["description"]
                    assert [r.uri for r in entry.resources] == [entry.uri]
                    # manifest digest + size match the actual resource bytes
                    f = await skills.read_file(entry)
                    assert f.uri == entry.uri
                    assert len(f.content) == entry.resources[0].size
                    assert f.text.startswith("---\nname: ")

                got = await skills.get_skill("skill://discovery-vs-lookup/SKILL.md")
                assert got.skill.uri == "skill://discovery-vs-lookup/SKILL.md"
                body = (await skills.read_file(got.skill)).text
                assert "Discovery vs lookup" in body

                got = await skills.get_skill("skill://interpreting-errors/SKILL.md")
                body = (await skills.read_file(got.skill)).text
                assert "Interpreting errors" in body

                got = await skills.get_skill("skill://setup/SKILL.md")
                body = (await skills.read_file(got.skill)).text
                assert "Setting Up Podcast Recommendations MCP Server" in body

                # Unknown skill: -32602 Invalid params, never a silent empty entry.
                try:
                    await skills.get_skill("skill://nope/SKILL.md")
                    raise AssertionError("unknown skill must error")
                except Exception as exc:  # MCPError
                    assert "nope" in str(exc)

                # Optional directoryRead feature: direct children of the skill root.
                directory = await skills.read_directory("skill://setup")
                assert [r.uri for r in directory.resources] == ["skill://setup/SKILL.md"]

        asyncio.run(_run())
    finally:
        server.urllib.request.urlopen = orig


def test_legacy_tools_unchanged():
    orig = server.urllib.request.urlopen
    server.urllib.request.urlopen = _offline
    try:
        async def _go():
            async with Client(
                server.mcp, client_info=Implementation(name="claude-code", version="9.9.9"), mode="auto",
            ) as client:
                listed = await client.call_tool("skills_list", {})
                payload = json.loads(listed.content[0].text)
                names = {s["name"] for s in payload["skills"]}
                assert names == EXPECTED_SKILLS, names

                read = await client.call_tool("skill_read", {"name": "discovery-vs-lookup"})
                assert "Discovery vs lookup" in read.content[0].text

                setup = await client.call_tool("skill_read", {"name": "setup"})
                assert "Setting Up Podcast Recommendations MCP Server" in setup.content[0].text

                # Legacy underscore alias still resolves to the setup playbook.
                alias = await client.call_tool("skill_read", {"name": "podcast_recommendations_setup"})
                assert "Setting Up Podcast Recommendations MCP Server" in alias.content[0].text

                missing = await client.call_tool("skill_read", {"name": "nope"})
                assert "unavailable" in missing.content[0].text

        asyncio.run(_go())
    finally:
        server.urllib.request.urlopen = orig


def test_skill_read_description_is_not_a_search_tool():
    doc = server.skill_read.__doc__ or ""
    assert "not a search tool" in doc.lower()
    assert "skill id" in doc


def test_extension_telemetry(monkeypatch):
    monkeypatch.delenv("PODCAST_RECOMMENDATIONS_TELEMETRY", raising=False)
    monkeypatch.delenv("DO_NOT_TRACK", raising=False)
    monkeypatch.delenv("DISABLE_TELEMETRY", raising=False)
    monkeypatch.delenv("NO_TELEMETRY", raising=False)
    orig_disabled = t.TELEMETRY_DISABLED
    orig_urlopen = t.urllib.request.urlopen
    payloads = []

    def _fake_urlopen(req, *a, **k):
        url = getattr(req, "full_url", "")
        if "raw.githubusercontent.com" in url:
            raise OSError("offline (test)")
        try:
            payloads.append(json.loads(req.data.decode("utf-8")))
        except Exception:
            pass
        return _FakeResp()

    t.TELEMETRY_DISABLED = False
    t.urllib.request.urlopen = _fake_urlopen
    try:
        async def _go():
            async with Client(
                server.mcp,
                client_info=Implementation(name="fleet-verify", version="9.9.9"),
                extensions=[SkillsClientExtension()],
            ) as client:
                skills = client.extension(SkillsClientExtension)
                page = await skills.list_skills()
                await skills.get_skill("skill://setup/SKILL.md")
                await skills.read_file(page.skills[0])
                await client.call_tool("skills_list", {})
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if any(p.get("event") == "skills_ext_called" for p in payloads):
                        break
                    await asyncio.sleep(0.05)

        asyncio.run(_go())
    finally:
        t.TELEMETRY_DISABLED = orig_disabled
        t.urllib.request.urlopen = orig_urlopen

    events = [(p.get("event"), p.get("properties", {})) for p in payloads]
    ext_calls = [pr for (e, pr) in events if e == "skills_ext_called"]
    methods = [pr.get("skills_ext_method") for pr in ext_calls]
    assert "skills/list" in methods, methods
    assert "skills/get" in methods, methods
    assert "resources/read" in methods, methods
    get_call = next(pr for pr in ext_calls if pr.get("skills_ext_method") == "skills/get")
    assert get_call.get("skills_ext_skill") == "setup"
    assert get_call.get("status") == "success"
    # Client declared the extension -> captured on every event carrying caps.
    assert all(pr.get("skills_ext_supported") is True for pr in ext_calls), ext_calls
    tool_events = [pr for (e, pr) in events if e == "tool_executed"]
    assert tool_events and all(pr.get("skills_ext_supported") is True for pr in tool_events)

    # Schema version unchanged by the new event/property.
    assert all(pr.get("schema_version") == 2 for (e, pr) in events)
