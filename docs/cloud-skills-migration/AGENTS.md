# Skill migration guardrails

- Manifests are an inventory, not proof of installation.
- Never infer source, provider, version, variant, install count, enabled state, or invocation from a skill name alone.
- Inventory all regular files, including hidden files; inspect instructions, scripts, references, assets and dependencies. Run the read-only check-skills review before installation. Never execute unreviewed source.
- Require immutable source revisions and SHA-256 digests. Deduplicate only if complete file trees and hashes match.
- Keep disabled variants separately and do not enable them without authorization.
- Use provider-qualified identifiers only when exposed by the real Cloud catalog.
- Never copy credentials into manifests, scripts, logs, MCP declarations, or chat.
- Classify OS/runtime/auth requirements from source evidence, not names.
- For MCP, preserve sanitized non-secret requirements only.
- Do not assume shell scripts can install skills into Codex Cloud; verify a supported deployment path first.
- Verify exact catalog entries or runtime behavior after any installation; distinguish blocked, disabled, failed, and installed.
