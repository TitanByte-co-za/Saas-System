# Upstream source candidates (read-only review)

These are candidate mappings against the available 709-name TXT list only. They are not verified against the inaccessible export ZIP or the missing source-audit JSON, and they are not installed.

| Repository | Pinned commit | Name/path evidence | License and compatibility notes |
| --- | --- | --- | --- |
| affaan-m/ECC | 2cf567c031dc11b42375b90924b6bbeed6bed43e | 329 top-level skill dirs match; a separate `.agents/skills` tree contains 49. | Root MIT. Codex plugin v2.2.3 also declares MCP and hooks; do not install the whole plugin without auditing those surfaces. |
| openai/skills | 49f948faa9258a0c61caceaf225e179651397431 | 39 curated dirs with 12 matches; 5 system dirs with 4 matches (15 unique names across 16 candidate paths). | Upstream README says deprecated and license is per skill. Four matching skills lack the expected `LICENSE.txt`: figma-create-new-file, figma-generate-design, figma-generate-library, figma-use. |
| openai/plugins | 84267b5457bcc380c35113b68caf6599099c31b5 | 65 plugin dirs; 3 directory-name matches. Individual plugin paths/skill files still need confirmation. | No root license found. Audit each plugin license, MCP declarations, hooks, scripts and assets before copying. |
| cloudflare/skills | 632f781b4a1f889050af7dbf70e83375135ba1ad | 25 skill dirs with 24 exact name matches; candidate map confirms SKILL.md in each mapped path. | Apache-2.0. README documents both standalone skills and Codex marketplace installation; plugin v1.0.4 contains MCP configuration requiring separate review. |
| DietrichGebert/ponytail | c01848810e995f356b91dfcf5d1d24fa8c5dda67 | 7 distinct names and 14 paths: `skills/` plus `.openclaw/skills/`; each pair has a different SKILL.md hash. | MIT. Preserve both variants until export hashes and behavior are compared. |
| resend/resend-skills | b4409c4884fcfd2591a796d5d4e23ec1fb9473be | 4 names/paths: agent-email-inbox, email-best-practices, react-email, resend-cli. | MIT; Agent Skills format. Live Resend operations need a key, which must not be provisioned here. |
| resend/email-best-practices | cf5438cf10970d715dd204de721ffc89869d8f6d | Root SKILL.md hash matches the copy bundled in resend/resend-skills. | No root LICENSE file/metadata. Prefer the byte-identical copy under the MIT repository if redistribution is approved. |
| sreedhargs89/context-keeper | 38db1739521df8d11d15af0d7c937f2fa87b818b | Registry handle `ck` maps to root SKILL.md. | MIT but strongly Claude-specific (`/ck:*`, `~/.claude/...` state/commands); requires a deliberate Codex port and full repository file review. |
| VoltAgent/claude-code-skills | ce4763dc3ae92b1b6d1afb95ac8fc3d3fcdabdad | Pinned tree has zero SKILL.md files. | MIT index/collection list, not a direct bundle source. |

The two metadata-only JSON maps record 389 SKILL.md paths across the repositories that had matched bundles, covering 379 unique names in the 709-name list. Counts overlap across repositories and are not additive. The openai/plugins matches are plugin directories and are not included in that SKILL.md path count.
