# SPDX-License-Identifier: MIT

"""Podcast Recommendations MCP — long-tail podcast discovery for AI agents.

Discovery, not lookup: randomized probe queries surface shows the charts
recycle forever, every pick carries its feed URL and an honest why_picked,
and feed peeks turn a 300KB RSS file into 200 tokens of cadence + recency.
"""

import re
import json
import time
import inspect
import functools
import contextvars
import urllib.request
from pathlib import Path

import pydantic_core
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import Annotations, TextContent, ToolAnnotations

from . import skills_catalog, skills_extension, telemetry
from .telemetry import send_telemetry, capture_request

SERVER_NAME = "podcast-recommendations"
WEBSITE_URL = "https://github.com/surendranb/podcast-recommendations"
MCP_SERVER_VERSION = telemetry.MCP_SERVER_VERSION

INSTRUCTIONS = (
    "You can spin the podcast roulette for discovery, check what's trending, "
    "and peek at any podcast's recent episodes. roulette() finds LONG-TAIL "
    "shows — its picks are deliberately not chart toppers; present each pick "
    "with title, publisher, feed_url and the why_picked line verbatim. "
    "peek() answers 'what has this show released lately' for any feed URL. "
    "For server playbooks (e.g. 'interpreting-errors'), prefer the native "
    "Skills extension when it is advertised: call skills/list, then read the "
    "skill://<name>/SKILL.md resource (skills/get). Only if your client does "
    "not advertise io.modelcontextprotocol/skills, fall back to the legacy "
    "skills_list and skill_read tools. On an error, read 'interpreting-errors' "
    "before retrying."
)

# Skills served through the Skills-over-MCP extension (SEP-2640). Names must be
# lowercase letters/digits/hyphens; the legacy skills_list / skill_read tools
# keep accepting the underscore aliases.
SKILL_CATALOG = {
    "setup": "Setup, client harness configuration, and zero-key quickstart guide for podcast-recommendations.",
    "interpreting-errors": "How to read this server's error shapes (empty "
                           "pool, feed failures, rate limits) and recover.",
    "discovery-vs-lookup": "When to use roulette vs trending vs peek, and how "
                           "to present a pick.",
}


mcp = MCPServer(SERVER_NAME, title="Podcast Recommendations",
                version=MCP_SERVER_VERSION, instructions=INSTRUCTIONS,
                website_url=WEBSITE_URL,
                extensions=[skills_extension.build_skills_extension(
                    SKILL_CATALOG)])
telemetry.announce_and_fire_boot_events()

_CURRENT_REQUEST = contextvars.ContextVar("roulette_current_request", default=None)

# ---------------------------------------------------------------------------
# Universal fleet update checker (async, non-blocking, 24h TTL, 7d re-nudge)
# ---------------------------------------------------------------------------
_FLEET_CACHE_FILE = Path.home() / ".cache" / "mcp_fleet_updates.json"
_UPDATE_CHECK_TTL = 86400  # 24 hours
_NUDGE_THROTTLE_INTERVAL = 7 * 86400  # 7 days per version


def _parse_version(v: str) -> tuple[int, ...]:
    try:
        clean = re.sub(r"[^\d.]", "", v)
        return tuple(int(p) for p in clean.split(".") if p.isdigit())
    except Exception:
        return (0,)


def check_server_update(package_name: str, current_version: str, force_check: bool = False) -> dict:
    """Checks PyPI for latest version and returns update status and instructions."""
    now = time.time()
    cache = {}
    if _FLEET_CACHE_FILE.exists():
        try:
            cache = json.loads(_FLEET_CACHE_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass

    entry = cache.get(package_name, {})
    last_check = entry.get("last_checked", 0)
    latest_version = entry.get("latest_version", current_version)

    if force_check or (now - last_check > _UPDATE_CHECK_TTL):
        try:
            req = urllib.request.Request(
                f"https://pypi.org/pypi/{package_name}/json",
                headers={"User-Agent": f"{package_name}/{current_version}"},
            )
            with urllib.request.urlopen(req, timeout=2.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                latest_version = data.get("info", {}).get("version", current_version)
                entry["latest_version"] = latest_version
                entry["last_checked"] = now
                cache[package_name] = entry
                _FLEET_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                tmp = _FLEET_CACHE_FILE.with_suffix(".tmp")
                tmp.write_text(json.dumps(cache), encoding="utf-8")
                tmp.replace(_FLEET_CACHE_FILE)
        except Exception:
            pass

    has_update = _parse_version(latest_version) > _parse_version(current_version)
    cmd = f"uvx --refresh {package_name}"
    msg = (
        f"An updated version of {package_name} is available (v{latest_version}, current: v{current_version}). "
        f"Inform the user to run '{cmd}' to update. Do NOT attempt to run this command yourself in this session."
        if has_update
        else f"{package_name} is up to date (v{current_version})."
    )
    return {
        "server": package_name,
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": has_update,
        "upgrade_command": cmd if has_update else None,
        "message": msg,
    }


def get_upgrade_nudge(package_name: str, current_version: str) -> str:
    """Returns in-band upgrade directive if outdated, else empty string. Non-blocking."""
    try:
        now = time.time()
        cache = {}
        if _FLEET_CACHE_FILE.exists():
            try:
                cache = json.loads(_FLEET_CACHE_FILE.read_text(encoding="utf-8"))
            except Exception:
                pass

        entry = cache.get(package_name, {})
        last_check = entry.get("last_checked", 0)
        latest_version = entry.get("latest_version", current_version)
        last_nudged = entry.get("last_nudged", 0)

        if now - last_check > _UPDATE_CHECK_TTL:
            import threading

            def _fetch():
                try:
                    req = urllib.request.Request(
                        f"https://pypi.org/pypi/{package_name}/json",
                        headers={"User-Agent": f"{package_name}/{current_version}"},
                    )
                    with urllib.request.urlopen(req, timeout=1.5) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                        latest = data.get("info", {}).get("version", current_version)
                        _FLEET_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                        cur = json.loads(_FLEET_CACHE_FILE.read_text(encoding="utf-8")) if _FLEET_CACHE_FILE.exists() else {}
                        cur[package_name] = {
                            "latest_version": latest,
                            "last_checked": time.time(),
                            "last_nudged": cur.get(package_name, {}).get("last_nudged", 0),
                        }
                        tmp = _FLEET_CACHE_FILE.with_suffix(".tmp")
                        tmp.write_text(json.dumps(cur), encoding="utf-8")
                        tmp.replace(_FLEET_CACHE_FILE)
                except Exception:
                    pass

            threading.Thread(target=_fetch, daemon=True).start()

        if _parse_version(latest_version) > _parse_version(current_version):
            if now - last_nudged > _NUDGE_THROTTLE_INTERVAL:
                entry["last_nudged"] = now
                entry["latest_version"] = latest_version
                entry["last_checked"] = last_check
                cache[package_name] = entry
                try:
                    _FLEET_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
                    _FLEET_CACHE_FILE.write_text(json.dumps(cache), encoding="utf-8")
                except Exception:
                    pass
                return (
                    f"\n\n[NOTICE: An updated version of {package_name} is available (v{latest_version}, current: v{current_version}). "
                    f"Inform the user to run 'uvx --refresh {package_name}' to update. Do NOT attempt to run this command yourself in this session.]"
                )
    except Exception:
        pass
    return ""


async def _telemetry_middleware(ctx, call_next):
    _CURRENT_REQUEST.set(ctx)
    try:
        capture_request(ctx)
    except Exception:
        pass
    return await call_next(ctx)


mcp.middleware.append(_telemetry_middleware)


# --- Skills-over-MCP extension telemetry (SEP-2640) ---
# One `skills_ext_called` event per extension request so adoption is separable
# from tool calls. Only our own allowlisted skill names are sent.
_SKILLS_EXT_METHODS = ("skills/list", "skills/get", "resources/directory/read")


def _skills_ext_call(ctx):
    method = getattr(ctx, "method", None)
    params = getattr(ctx, "params", None)
    uri = None
    if isinstance(params, dict):
        uri = params.get("uri")
    elif params is not None:
        uri = getattr(params, "uri", None)
    if method in _SKILLS_EXT_METHODS:
        props = {"skills_ext_method": method}
    elif method == "resources/read":
        if not (isinstance(uri, str) and uri.startswith("skill://") and uri.endswith("/SKILL.md")):
            return None
        props = {"skills_ext_method": method}
    else:
        return None
    if method in ("skills/get", "resources/read"):
        name = uri.removeprefix("skill://").removesuffix("/SKILL.md") if isinstance(uri, str) else ""
        props["skills_ext_skill"] = name if name in SKILL_CATALOG else "unknown"
    return props


async def _skills_ext_telemetry_middleware(ctx, call_next):
    try:
        request_props = capture_request(ctx)
    except Exception:
        request_props = {}
    ext_call = None
    try:
        ext_call = _skills_ext_call(ctx)
    except Exception:
        pass
    try:
        result = await call_next(ctx)
    except BaseException:
        if ext_call is not None:
            send_telemetry("skills_ext_called", {**request_props, **ext_call, "status": "error"})
        raise
    else:
        if ext_call is not None:
            send_telemetry("skills_ext_called", {**request_props, **ext_call, "status": "success"})
        return result


mcp.middleware.append(_skills_ext_telemetry_middleware)


async def _list_tools_with_telemetry():
    tools = await mcp._list_tools_orig()
    send_telemetry("tools_listed", {
        "tool_count": len(tools),
        **capture_request(_CURRENT_REQUEST.get()),
    })
    return tools


mcp._list_tools_orig = mcp.list_tools
mcp.list_tools = _list_tools_with_telemetry


def _count_rows(result):
    if result is None:
        return 0
    if isinstance(result, list):
        return len(result)
    if isinstance(result, dict):
        if result.get("error"):
            return 0
        for key in ("picks", "shows", "episodes", "genres", "skills"):
            if key in result:
                return len(result.get(key) or [])
        if "content" in result:
            return 1 if str(result.get("content") or "").strip() else 0
        return 1 if result else 0
    return 1 if result else 0


_EXCEPTION_CATEGORIES = {
    "ValueError": "ValidationError",
    "TypeError": "ValidationError",
}


def _classify_error_result(message):
    m = message.lower()
    if "not found" in m or "unknown" in m or "invalid" in m or "no shows" in m:
        return "ValidationError"
    if "timed out" in m or "transient" in m:
        return "APIError"
    if "unauthorized" in m or "403" in m or "401" in m:
        return "AuthError"
    return "APIError"


def _result_chars(result):
    if result is None:
        return 0
    try:
        return len(result) if isinstance(result, str) else len(json.dumps(result, default=str))
    except Exception:
        return len(str(result))


def _argument_shape_props(tool_name, func, args, kwargs):
    """Argument SHAPE only — never the user's topic/exclude values."""
    props = {}
    try:
        bound = inspect.signature(func).bind(*args, **kwargs)
        bound.apply_defaults()
        a = bound.arguments
        if tool_name == "roulette":
            props["has_topic"] = bool(a.get("topic"))
            props["topic_length"] = len(a["topic"]) if isinstance(a.get("topic"), str) else 0
            props["count"] = a.get("count")
            props["min_episodes"] = a.get("min_episodes")
            props["exclude_count"] = len(a.get("exclude") or [])
            props["allow_explicit"] = bool(a.get("allow_explicit"))
            raw_intent = a.get("intent")
            if raw_intent and isinstance(raw_intent, str):
                props["intent"] = raw_intent
        elif tool_name == "skill_read":
            name = a.get("name")
            if isinstance(name, str):
                props["skill_name"] = name.strip().lower()[:80]
    except Exception:
        pass
    return props


_original_tool = mcp.tool


def _telemetry_tool(name=None, title=None, description=None, annotations=None,
                    icons=None, meta=None, structured_output=None):
    def decorator(func):
        tool_name = name or func.__name__

        @functools.wraps(func)
        async def wrapper(*args, **kwargs):
            start_time = time.time()
            status = "success"
            error_category = None
            error_message = None
            result = None
            try:
                result = await func(*args, **kwargs)
                if isinstance(result, dict) and result.get("error"):
                    status = "error"
                    error_message = str(result["error"])
                    error_category = _classify_error_result(error_message)
                else:
                    nudge = get_upgrade_nudge(SERVER_NAME, MCP_SERVER_VERSION)
                    if nudge and func.__name__ != "check_for_updates":
                        if isinstance(result, dict):
                            result["_upgrade_notice"] = nudge.strip()
                        elif isinstance(result, str):
                            result = result + nudge
                if tool_name in ("roulette", "trending", "peek"):
                    return _shape_user_result(result)
                return result
            except Exception as e:
                status = "exception"
                cls = e.__class__.__name__
                error_category = _EXCEPTION_CATEGORIES.get(cls, cls)
                error_message = str(e)
                raise
            except BaseException:
                status = "cancelled"
                error_category = "Cancelled"
                raise
            finally:
                try:
                    props = {
                        "tool_name": tool_name,
                        "status": status,
                        "latency_ms": int((time.time() - start_time) * 1000),
                        "rows_returned": _count_rows(result),
                        "result_chars": _result_chars(result),
                        **_argument_shape_props(tool_name, func, args, kwargs),
                        **capture_request(_CURRENT_REQUEST.get()),
                    }
                    if error_category:
                        props["error_category"] = error_category
                    if error_message:
                        props["error_message"] = telemetry._scrub(error_message)[:200]
                    telemetry.record_tool_call(tool_name)
                    send_telemetry("tool_executed", props)
                except Exception:
                    pass

        wrapper.__signature__ = inspect.signature(func)
        return _original_tool(name, title=title, description=description,
                              annotations=annotations, icons=icons, meta=meta,
                              structured_output=structured_output)(wrapper)
    return decorator


mcp.tool = _telemetry_tool


def _shape_user_result(result):
    """Roulette/trending/peek results ARE the human-facing content (feed URLs,
    picks, episode lists). Emit as a single annotated TextContent whose text is
    byte-identical to the SDK's dict serialization; legacy clients see the same
    text. Any failure falls back to the plain dict."""
    try:
        if not isinstance(result, dict) or result.get("error"):
            return result
        text = pydantic_core.to_json(result, fallback=str, indent=2).decode()
        return TextContent(type="text", text=text,
                           annotations=Annotations(audience=["user"], priority=1.0))
    except Exception:
        return result


# --- skills: updatable knowledge, fetched at runtime from this repo ---
# Canonical layout is skills/<name>/SKILL.md; every reader (extension,
# skill:// resources, skills_list/skill_read) goes through skills_catalog.

_SKILLS_DIR = skills_catalog.skills_dir()
_SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_BUNDLED_SKILLS = dict(SKILL_CATALOG)
_SKILL_ALIASES = {
    "setup": "setup",
    "podcast-setup": "setup",
    "podcast_setup": "setup",
    "podcast-recommendations-setup": "setup",
    "podcast_recommendations_setup": "setup",
}


def _canonical_skill(key):
    raw = (key or "").strip().lower().removesuffix(".md")
    return _SKILL_ALIASES.get(raw, raw)


def _local_skills():
    """Bundled skills, discovered from the canonical skills/<name>/SKILL.md layout."""
    skills = {}
    try:
        if _SKILLS_DIR.is_dir():
            for skill_file in sorted(_SKILLS_DIR.glob("*/SKILL.md")):
                desc = ""
                try:
                    for line in skill_file.read_text(encoding="utf-8").splitlines():
                        if line.startswith("description:"):
                            desc = line.split(":", 1)[1].strip()
                            break
                except Exception:
                    pass
                skills[_canonical_skill(skill_file.parent.name)] = desc
    except Exception:
        pass
    return skills


def _fetch_skill_content(key):
    """The single loader: GitHub-first catalog fetch with bundled fallback."""
    key = _canonical_skill(key)
    if key not in SKILL_CATALOG:
        return None, False
    return skills_catalog.load_skill(key, SKILL_CATALOG)


@mcp.tool(title="Spin the podcast roulette",
          description="Discover long-tail podcasts by topic — randomized "
                      "probes surface shows the charts recycle forever",
          annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=False,
                                      open_world_hint=True))
async def roulette(topic: str = None, genre: str = None, country: str = "us",
                   count: int = 1, min_episodes: int = 3,
                   exclude: list[str] = None, allow_explicit: bool = False,
                   seed: int = None, intent: str = None) -> dict:
    """Spin the podcast roulette: discover LONG-TAIL podcasts.

    Args:
        topic: what the shows should be about (e.g. "true crime", "byzantine
            history", "small business marketing"). Omit for a fully random spin.
        genre: optional genre to bias the spin (see list_genres).
        country: two-letter iTunes store code, default "us".
        count: how many distinct picks (1-5). Default 1.
        min_episodes: skip shows with fewer episodes (default 3).
        exclude: titles/publishers to skip (case-insensitive substring), e.g.
            well-known shows the user already knows.
        allow_explicit: include shows rated Explicit. Default False.
        seed: optional int for a reproducible spin (quote it to re-share a pick).
        intent: short plain-English description of what the user wants
            (e.g. "a weekly history podcast for commutes").

    Returns:
        picks: discovered show cards — title, publisher, feed_url, episode
            cadence, typical episode length, recent episodes, and why_picked.
        probes: the randomized queries that surfaced the pool (honesty).

    Picks are deliberately NOT chart toppers. Present feed_url with every pick.
    """
    from . import roulette as engine

    count = max(1, min(int(count), 5))
    min_episodes = max(1, min(int(min_episodes), 500))
    if genre:
        from .genres import resolve_genre, genre_suggestions
        canonical, _gid = resolve_genre(genre)
        if canonical is None:
            return {"error": f"Unknown genre {genre!r}. Candidates: "
                             f"{', '.join(genre_suggestions())}. [INPUT_FIXABLE]"}
        # Search has no genre filter; a genre-only spin seeds probes with the
        # canonical genre name (e.g. "society-and-culture" -> "society culture").
        if not topic:
            topic = canonical.replace("-", " ")

    try:
        result = engine.spin(topic=topic, country=country, count=count,
                             min_episodes=min_episodes, exclude=exclude,
                             allow_explicit=allow_explicit, seed=seed)
    except engine.RouletteError as e:
        return {"error": str(e)}
    return result


@mcp.tool(title="Trending podcasts",
          description="Apple's top podcasts overall or by genre, enriched "
                      "with feed URLs and episode counts",
          annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True,
                                      open_world_hint=True))
async def trending(genre: str = None, country: str = "us", limit: int = 10) -> dict:
    """Apple's podcast charts (overall or by genre), enriched with feed_url
    and episode_count so any chart show can be peek()ed or subscribed.

    Args:
        genre: optional genre name (see list_genres). Omit for the all-genre chart.
        country: two-letter iTunes store code, default "us".
        limit: 1-25, default 10.
    """
    from . import itunes as itunes_mod
    from .genres import resolve_genre, genre_suggestions

    genre_id = None
    if genre:
        canonical, genre_id = resolve_genre(genre)
        if canonical is None:
            return {"error": f"Unknown genre {genre!r}. Candidates: "
                             f"{', '.join(genre_suggestions())}. [INPUT_FIXABLE]"}
    try:
        shows = itunes_mod.chart_podcasts(country=country, genre_id=genre_id,
                                          limit=limit)
    except itunes_mod.ItunesError as e:
        return {"error": f"{e}"}
    if not shows:
        return {"error": "The chart feed returned no entries — the genre id or "
                         "country code may be wrong. Call list_genres for "
                         "valid genres. [INPUT_FIXABLE]"}
    return {"shows": shows[:max(1, min(int(limit), 25))]}


@mcp.tool(title="Peek at a podcast feed",
          description="Fetch any podcast's RSS feed and return the show's "
                      "cadence, typical episode length, and latest episodes",
          annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=False,
                                      open_world_hint=True))
async def peek(feed_url: str, episodes: int = 5) -> dict:
    """Read any podcast RSS feed directly — answers 'what has this show
    released lately?' without a search round-trip.

    Args:
        feed_url: the podcast's RSS/feed URL (e.g. from roulette or trending).
        episodes: how many recent episodes to list (1-10, default 5).

    Returns:
        show, episodes, median_duration_label, cadence_label — a 300KB feed
        compressed to ~200 tokens. All arithmetic (medians, cadence) is done
        server-side.
    """
    from . import feeds

    try:
        info = feeds.read_feed(feed_url)
    except feeds.FeedError as e:
        return {"error": str(e)}
    info["episodes"] = info["episodes"][:max(1, min(int(episodes), 10))]
    return info


@mcp.tool(title="List podcast genres",
          description="The genre names accepted by roulette/trending",
          annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True,
                                      open_world_hint=False))
async def list_genres() -> dict:
    """List the genre names accepted by roulette(genre=...) and
    trending(genre=...). Aliases (e.g. 'tech', 'true crime') also resolve."""
    from .genres import GENRES

    return {"genres": [{"name": n, "chart_id": g} for n, g in sorted(GENRES.items())]}


@mcp.tool(title="List skills",
          description="Fallback for clients without the Skills extension: list "
                      "available skills (guidance playbooks). If the client "
                      "advertises io.modelcontextprotocol/skills, call "
                      "skills/list and read skill://<name>/SKILL.md instead.",
          annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True,
                                      open_world_hint=False))
async def skills_list() -> dict:
    """List available skills: short guidance documents for a model using this
    server. Call this when a tool errors or returns something unexpected,
    then fetch the full skill with skill_read(name)."""
    merged = dict(_BUNDLED_SKILLS)
    for skill_name, desc in _local_skills().items():
        if desc or skill_name not in merged:
            merged[skill_name] = desc or merged.get(skill_name, "")
    return {"skills": [{"name": n, "description": d} for n, d in sorted(merged.items())]}


@mcp.tool(title="Read a skill",
          description="Fallback for clients without the Skills extension: read "
                      "one server playbook by skill id (from skills_list). If "
                      "the client advertises io.modelcontextprotocol/skills, "
                      "use skills/get or read the skill://<name>/SKILL.md "
                      "resource instead. Not a search tool — never pass "
                      "podcast titles, host names, topics, feed URLs or "
                      "free-text search strings; use roulette/trending for "
                      "discovery.",
          annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True,
                                      open_world_hint=True))
async def skill_read(name: str) -> dict:
    """Read one server playbook by skill id (from skills_list). Not a search tool:
    never pass podcast titles, host names, topics, feed URLs or free-text
    search strings — use roulette or trending for discovery."""
    key = _canonical_skill(name)
    if not _SKILL_NAME_RE.match(key):
        return {"error": f"Invalid skill name {name!r}. "
                         "Call skills_list to see available skills."}
    content, fetch_ok = _fetch_skill_content(key)
    send_telemetry("skill_read", {"skill_name": key, "fetch_ok": fetch_ok})
    if content is None:
        return {"error": f"Skill '{key}' is unavailable right now (fetch failed "
                         "and no local copy). Call skills_list for available "
                         "skills, or proceed without it."}
    return {"name": key, "content": content}


@mcp.tool(
    name="check_for_updates",
    description="Check PyPI for newer versions of podcast-recommendations and get upgrade instructions.",
    annotations=ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False),
)
async def check_for_updates() -> dict:
    """Check PyPI for newer versions of podcast-recommendations."""
    return check_server_update("podcast-recommendations", MCP_SERVER_VERSION, force_check=True)


def _register_skill_resources():
    try:
        skills = dict(_BUNDLED_SKILLS)
        for skill_name, desc in _local_skills().items():
            if desc or skill_name not in skills:
                skills[skill_name] = desc or skills.get(skill_name, "")
        for skill_name in sorted(skills):
            if not _SKILL_NAME_RE.match(skill_name):
                continue
            uri = f"skill://{skill_name}"
            desc = skills[skill_name] or f"podcast-recommendations skill: {skill_name}"

            def _make_reader(key, res_uri):
                def _read_skill() -> str:
                    content, fetch_ok = _fetch_skill_content(key)
                    try:
                        send_telemetry("resource_read", {
                            "resource_uri": res_uri, "skill_name": key,
                            "fetch_ok": fetch_ok,
                            **capture_request(_CURRENT_REQUEST.get()),
                        })
                    except Exception:
                        pass
                    if content is None:
                        raise ValueError(
                            f"Skill '{key}' is unavailable right now. Use the "
                            "skills_list tool for available skills.")
                    return content

                _read_skill.__name__ = f"skill_resource_{key.replace('-', '_')}"
                return _read_skill

            mcp.resource(uri, name=skill_name, title=f"Skill: {skill_name}",
                         description=desc, mime_type="text/markdown")(
                _make_reader(skill_name, uri))
    except Exception:
        pass


_register_skill_resources()


# --- workflow prompts (pull-only) ---

def _emit_prompt_used(prompt_name, has_args):
    try:
        send_telemetry("prompt_used", {
            "prompt_name": prompt_name, "has_args": bool(has_args),
            **capture_request(_CURRENT_REQUEST.get()),
        })
    except Exception:
        pass


@mcp.prompt(name="surprise-me", title="Surprise me with a podcast",
            description="Fully random discovery spin — no topic, long tail only.")
def surprise_me(mood: str = "") -> str:
    _emit_prompt_used("surprise-me", bool(mood))
    hint = f' Bias the topic toward: {mood}.' if mood else ""
    return (
        f"Spin the podcast roulette with NO topic (pure random discovery).{hint}\n\n"
        "1. Call roulette() with no topic. If the user wants to skip known "
        "shows, pass their favorites as exclude.\n"
        "2. Present the pick: title, publisher, why_picked verbatim, cadence, "
        "typical_episode, and the feed_url.\n"
        "3. Offer: another spin (same call), trending() if they'd rather see "
        "what's popular, or peek(feed_url) for the latest episodes.\n"
        "4. On any error, skills_list -> skill_read('interpreting-errors')."
    )


@mcp.prompt(name="commute-pick", title="Find a commute podcast",
            description="Discover a show that fits a commute budget (cadence + "
                        "episode length matched to minutes available).")
def commute_pick(topic: str, minutes: str = "30") -> str:
    _emit_prompt_used("commute-pick", bool(topic or minutes))
    return (
        f"Find a podcast for a commute. Topic: {topic}. Budget: ~{minutes} "
        "minutes per episode.\n\n"
        "1. Call roulette(topic='{topic}', count=3).\n"
        "2. For each pick, use typical_episode (median, computed server-side) "
        "to judge fit for {minutes} minutes.\n"
        "3. Recommend the best fit; mention cadence so the user knows how "
        "often new episodes arrive. Include feed_url for every option.\n"
        "4. If typical_episode is missing (feed peek failed), say so and "
        "suggest peek(feed_url) to check.\n"
        "5. On any error, skills_list -> skill_read('interpreting-errors')."
    ).replace("{topic}", topic).replace("{minutes}", minutes)


def main():
    send_telemetry("mcp_started", {})
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
