# Claude Code handover — TitanByte skill migration

## Current state

The safe preparation package is under `docs/cloud-skills-migration/`. The last verified pushed commit is `c05e11d9ba602d76e2cba99495e2eaa4e446bc9a` on remote `main`.

No exported skill bundles were installed. The migration ZIP is larger than the Cloud workspace's 32 MiB transfer limit, and `TitanByte-skill-source-audit.json` is not present in this checkout. The migration package currently has 709 name records only; the later archive claim says 685 distinct names, 2,071 registered directories, and 2,070 `SKILL.md` hashes. Resolve that discrepancy using the actual archive/audit, not by editing counts to fit.

## Important files

- `plan.md` — ordered migration procedure and completion rules.
- `skills-manifest.json` — 709 requested names, currently no approved/installable source entries.
- `setup.sh` — safe installer for explicitly approved, pinned standalone bundles; targets repository `.agents/skills/`.
- `verify-installation.sh` — checks installed files and recorded hashes.
- `upstream-candidate-map-openai-ecc-cloudflare.json`, `upstream-candidate-map-community.json`, `openai-plugin-directory-matches.json` — read-only candidate metadata. They are not proof of archive identity or redistribution rights.
- `UPSTREAM_SOURCE_CANDIDATES.md` — readable source/licensing summary.
- `plugins-manifest.json` and `mcp-manifest.json` — unresolved inventories; current task observed zero CLI marketplaces and zero configured MCP servers.
- `COMPATIBILITY_REPORT.md` — evidence, limitations, and test status.

## First actions

1. Check `git status --short --branch` before changing files. Preserve all existing work.
2. Ask for or locate the missing JSON audit and valid split archive parts, each below the workspace transfer limit. Do not ask for or accept secret values.
3. Safely list archive entries and inspect all files before executing any script. Review source bundles for path traversal, symlinks, scripts, dependencies, network calls, credentials, license, and Claude-specific assumptions.
4. Reconcile archive counts and `SKILL.md` hashes with the source audit and pinned upstream trees.
5. Classify standalone skills, managed plugins, and MCP declarations separately. Do not enable disabled variants or provision providers.
6. Install only bundles that are portable, licensed for redistribution, security-reviewed, explicitly approved, enabled in the source, and pinned with complete file hashes.
7. Run the installer and verifier; then confirm Codex sees the skills from the SaaS repo root. Update the handover with exact counts and test evidence.

## Installer contract

`setup.sh` requires each installable entry to have:

- standalone install kind;
- source repository and full immutable commit hash;
- source bundle path below `approved-bundles/`;
- explicit `enabled_in_source: true`;
- security review `pass` and license status `approved`;
- provider-appropriate unique install directory and skill name;
- exact per-file SHA-256 inventory.

It refuses symlinks, special files, unsafe paths, hash mismatches, and existing name/content conflicts. It stages outside `.agents/skills/`, verifies copied hashes, uses Linux no-replace atomic rename, and does not execute skill scripts. The current real manifest has zero approved bundles, so the installer must stop without writes. A synthetic fixture only verified installer mechanics; it did not validate any TitanByte bundle.

## Upstream leads

Pinned candidates and findings are in the candidate maps. Notable warnings:

- ECC is MIT but its top-level plugin also declares MCP and hooks.
- OpenAI Skills is deprecated and licensing is per skill; four matched entries lack the expected per-skill license file.
- OpenAI Plugins has no root license evidence; its Cloudflare, Google Drive, and Supabase plugin directories contain skills plus plugin configuration.
- Cloudflare Skills is Apache-2.0 and has a plugin/MCP surface in addition to standalone skills.
- Ponytail has distinct `skills/` and `.openclaw/skills/` variants for seven names; do not deduplicate them by name.
- The standalone Resend email-best-practices repo has no root license; its copy inside the MIT `resend-skills` repo is byte-identical, but the license scope still needs review.
- Context Keeper is Claude-specific and needs a deliberate port; do not just copy its Claude commands.
- VoltAgent's repository is an index, not a direct SKILL.md source.

## Safety and authority

The user authorized skill migration and preservation of approved redistributable files in the TitanByte repository. This does not authorize paid services, live provider operations, credential transfer, or redistribution where rights are unclear. Never commit credentials or proprietary plugin content. If a skill cannot be installed, document its exact reason and proceed with other verified skills.

## Validation checkpoint

Previously verified: manifest JSON parses; shell scripts pass `bash -n`; the fail-closed real setup path reports zero approved bundles; a synthetic fixture passed installation, repeat-run, hash verification, and path-traversal rejection. Re-run relevant checks after changes. Do not report installation success until actual skill discovery and representative behavior are verified.
