# Compatibility and evidence report

## Verified

- The current Cloud skills catalog returned 23 provider-qualified skill identifiers. 22 of the 709 supplied base names match exactly. They are available in this task, but this package did not migrate or enable them.
- Official Codex Build Skills documentation verifies repository-scoped skill discovery under the repository .agents/skills path. CLI version is codex-cli 0.172.0-alpha.2; it exposes plugin marketplace and MCP commands, but no skill subcommand. The corrected setup script targets /workspace/Saas-System/.agents/skills and copies only explicitly approved, pinned, hash-verified standalone bundles.
- codex mcp list --json reported 0 configured servers.
- codex plugin list --json --available reported zero entries and marketplace discovery failed with HTTP 451 (no_biscuit_no_service); codex plugin marketplace list reported no configured marketplaces.
- No skill source bundles or local skill files accompanied the two uploaded text files. The later supplied migration ZIP still exceeds the 32 MiB executor transfer limit, and TitanByte-skill-source-audit.json is not present in the workspace.

## Classification

“Unsupported in the current cloud environment” means the name was not exposed by the observed catalog and no source was supplied to test. It does not claim the skill is intrinsically unportable. Source, provider, dependencies, authentication, platform compatibility and variants remain unknown for those names.

## Evidence gaps

The available 709-line text file is not the claimed JSON registry. It contains 709 distinct names, while the latest archive claim is 685 names (a 24-name discrepancy) and the actual ZIP cannot be inspected yet. It has no original repositories, providers, versions, 1,419 variants, 2,095 installation records, enabled/disabled flags, 17 plugin identities, 8 MCP declarations, scripts, assets or dependencies. Variants cannot be reconciled and disabled status cannot be preserved. Claude-specific adaptation cannot be assessed without provider/source metadata.

## Platform and OS limitations

Local repo skills and managed Cloud skill packages are separate. Plugin installation requires a marketplace; none is configured and remote discovery failed. MCP CLI can manage declarations, but none were supplied; guessing would be unsafe.

The name windows-desktop-e2e suggests Windows-specific behavior, but its source was not provided. Linux Playwright can cover browser flows; Windows-native UI automation needs a Windows runner. This is a name-based warning only, not a reviewed compatibility result. Other platform/auth requirements cannot be reliably inferred from names.

## Upstream candidate recovery (read-only)

The named candidate repositories yielded 389 SKILL.md paths matching 379 distinct names in the available 709-name TXT file; overlaps are retained as candidate versions, not added together as unique skills. This does not reconcile the claimed 685 names or archive hashes. Four metadata-only maps are included: upstream-candidate-map-openai-ecc-cloudflare.json, upstream-candidate-map-community.json, upstream-candidate-mapping.json, and openai-plugin-directory-matches.json. The nine requested source candidates included openai/plugins, where three plugin directory names matched but individual bundles need license/MCP/hooks/assets review; VoltAgent's index contains no SKILL.md bundle.

ECC is MIT and has 329 matching top-level skill dirs, but the Codex plugin also declares MCP/hooks. OpenAI Skills is deprecated and has per-skill licenses; four matched entries lack expected LICENSE.txt. Cloudflare Skills is Apache-2.0 and has 24 matching skill dirs. Ponytail has seven names with two distinct SKILL.md variants each (do not deduplicate by name). Resend's four matches include an email-best-practices copy identical to the copy in its MIT repository; standalone email-best-practices has no root license. Context Keeper is strongly Claude-specific. Candidate mapping records pinned commits and hashes where available.

## Safety and next step

The scripts pass shell syntax and JSON checks. A synthetic single-skill fixture passed installation, repeat/idempotence, on-disk hash verification, and path-traversal rejection in a temporary Git checkout; this verifies installer mechanics only, not any TitanByte bundle. The installer stages outside .agents/skills and uses atomic no-replace rename on Linux. Running against the real manifest correctly stopped with zero installs because none are approved/pinned. No unverified upstream scripts were run, credentials copied, or paid services provisioned. setup.sh uses the verified repo-local .agents/skills discovery mechanism but stops before installation unless immutable source metadata, hashes, security/license approvals and standalone classification are present. dependencies.sh is a preflight only.

To finish the requested migration, supply the full JSON registry, all distinct skill bundles and support files, installation/enabled-state records, plugin IDs and marketplace sources, and sanitized MCP declarations. Then review every source bundle, pin versions/hashes, adapt Linux/Claude-specific behavior, and verify the chosen supported Cloud deployment path.
