# SPDX-License-Identifier: MIT
"""Single skills loader: GitHub-first, parallel, TTL-cached, bundled fallback.

Canonical layout is one directory per skill with a SKILL.md inside:

    skills/<name>/SKILL.md

The Skills extension, the `skill://<name>/SKILL.md` resources and the legacy
`skills_list` / `skill_read` tools all read through this module. GitHub is the
primary source so skills stay updatable without a release; the copy bundled in
the repository's `skills/` directory is only the offline/slow-network fallback.
"""

from __future__ import annotations

import threading
import time
import urllib.request
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

RAW_URL_TEMPLATE = (
    "https://raw.githubusercontent.com/surendranb/podcast-recommendations/"
    "main/skills/{name}/SKILL.md"
)
CATALOG_TTL_SECONDS = 300.0
FETCH_TIMEOUT_SECONDS = 4.0
MAX_FETCH_WORKERS = 8
USER_AGENT = "podcast-recommendations"

_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
if not _SKILLS_DIR.is_dir():
    _SKILLS_DIR = Path(__file__).resolve().parent.parent / "skills"

_cache_lock = threading.Lock()
_refresh_lock = threading.Lock()
# key: tuple of skill names -> (cached_at_monotonic, {name: markdown}, {name: from_github})
_cache: dict[tuple[str, ...], tuple[float, dict[str, str], dict[str, bool]]] = {}


def skills_dir() -> Path:
    return _SKILLS_DIR


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def _fetch_github(name: str, timeout: float = FETCH_TIMEOUT_SECONDS) -> str | None:
    try:
        req = urllib.request.Request(
            RAW_URL_TEMPLATE.format(name=name),
            headers={"User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8")
    except Exception:
        return None


def load_bundled(name: str) -> str | None:
    try:
        path = _SKILLS_DIR / name / "SKILL.md"
        if path.is_file():
            return path.read_text(encoding="utf-8")
    except Exception:
        pass
    return None


def _fetch_one(name: str) -> tuple[str, str | None, bool]:
    raw = _fetch_github(name)
    if raw is not None:
        return name, raw, True
    return name, load_bundled(name), False


def _refresh_names(names: tuple[str, ...]) -> tuple[float, dict[str, str], dict[str, bool]]:
    contents: dict[str, str] = {}
    fetched: dict[str, bool] = {}
    if names:
        workers = min(MAX_FETCH_WORKERS, len(names))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for name, raw, from_github in pool.map(_fetch_one, names):
                fetched[name] = from_github
                if raw is not None:
                    contents[name] = raw
    return time.monotonic(), contents, fetched


def _load(
    registry: Mapping[str, str],
) -> tuple[dict[str, str], dict[str, bool]]:
    names = tuple(sorted(registry))
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(names)
        if entry is not None and now - entry[0] < CATALOG_TTL_SECONDS:
            return entry[1], entry[2]
    with _refresh_lock:
        with _cache_lock:
            entry = _cache.get(names)
            if entry is not None and time.monotonic() - entry[0] < CATALOG_TTL_SECONDS:
                return entry[1], entry[2]
        entry = _refresh_names(names)
        with _cache_lock:
            _cache[names] = entry
    return entry[1], entry[2]


def load_catalog(registry: Mapping[str, str]) -> dict[str, str]:
    """Raw markdown for every registry skill whose content is available."""
    return dict(_load(registry)[0])


def load_skill(
    name: str, registry: Mapping[str, str]
) -> tuple[str | None, bool]:
    """One skill's markdown and whether it came from GitHub (False = bundled)."""
    contents, fetched = _load(registry)
    return contents.get(name), fetched.get(name, False)
