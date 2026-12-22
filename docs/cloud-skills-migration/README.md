# TitanByte Codex Cloud skill migration package

This package is a fail-closed migration audit and installer scaffold. It records the supplied name list and pinned upstream candidate metadata, but it does not claim that the full exported skill archive was inspected or installed.

The archive supplied in chat exceeds the current 32 MiB transfer limit, and the referenced `TitanByte-skill-source-audit.json` is not present in this workspace. The latest archive claim of 685 distinct names also conflicts with the available 709-name TXT list. Do not install candidate upstream bundles until the actual archive and audit are available for identity, variant, hash, license, security, and enabled-state reconciliation.

The supported standalone-skill deployment path is repository-local `.agents/skills/`, documented by Codex. `setup.sh` copies only explicitly approved, pinned, hash-verified bundles. At this checkpoint there are zero approved bundle payloads, so setup stops without changing the application or installing anything.

See `COMPATIBILITY_REPORT.md`, `skills-manifest.json`, the upstream candidate maps, and the plugin/MCP manifests for evidence and exact blockers.
