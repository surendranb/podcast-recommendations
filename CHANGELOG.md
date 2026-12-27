# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.2.1] - 2026-12-27

### Fixed — Skills-over-MCP extension

- **Skills are now loaded in parallel and cached.** `skills/list`, `skills/get`,
  `skill://<name>/SKILL.md` and the legacy `skills_list` / `skill_read` tools all
  read through one catalog loader: GitHub fetches for a skill list run
  concurrently, results are cached for 5 minutes, and bundled `skills/` copies
  are used only as a fallback when GitHub is unreachable or slow (previously
  `skills/list` did one sequential GitHub fetch per skill on every call).
- **One canonical skill layout and one loader.** Skill content lives only at
  `skills/<name>/SKILL.md`; the duplicate `skills/<name>.md` files and the
  second loader were removed.
- **Server instructions and tool descriptions now point at the Skills
  extension first.** Clients that advertise `io.modelcontextprotocol/skills`
  are directed to `skills/list` → `skills/get` / `skill://<name>/SKILL.md`;
  `skills_list` and `skill_read` are described as the fallback for clients
  without the extension.
- **Claude plugin manifest pin corrected.** The bundled server pin in
  `.claude-plugin/plugin.json` was stale (`0.1.3`); all manifests (npm,
  `server.json`, Claude plugin, Antigravity plugin, `mcp_config.json`) now pin
  `0.2.1`.

## [0.2.0] - 2026-12-26

### Added

- Skills-over-MCP extension (`io.modelcontextprotocol/skills`, SEP-2640):
  `skills/list`, `skills/get`, `resources/directory/read` and
  `skill://<name>/SKILL.md` resources, plus `skills_ext_supported` /
  `skills_ext_called` telemetry. Legacy `skills_list` / `skill_read` tools and
  aliases remain available.

[0.2.1]: https://github.com/surendranb/podcast-recommendations/compare/v0.2.0...v0.2.1
[0.2.0]: https://github.com/surendranb/podcast-recommendations/releases/tag/v0.2.0
