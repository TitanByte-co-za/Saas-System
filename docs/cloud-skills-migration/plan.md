# TitanByte Codex Cloud skill migration plan

## Goal

Recover, audit, and install the portable skills from TitanByte's exported skill registry into the SaaS repository. Keep managed plugins and MCP server configuration separate. Preserve disabled variants without enabling them. Never copy credentials or redistribute bundles without license approval.

## Verified checkpoint

- The code and migration handover package are in `TitanByte-co-za/Saas-System` at commit `c05e11d9ba602d76e2cba99495e2eaa4e446bc9a` (local branch `work`; the commit was pushed to remote `main`).
- Codex's documented repository-local skill path is `.agents/skills/`.
- The current package contains the name-only list of 709 skills and read-only upstream candidate maps. It does not contain the exported skill bundles or the claimed source-audit JSON.
- The previously uploaded migration ZIP exceeded this workspace's 32 MiB file-transfer limit. It could not be inspected.
- The name-only list has 709 unique names. The later archive claim is 685 names, 2,071 directories, and 2,070 `SKILL.md` hashes. Reconcile this 24-name discrepancy using the actual audit data.
- No TitanByte skill bundles have been installed. No `.agents/skills/` directory was created in the SaaS repository.
- The installer fixture passed copy, repeat-run, hash verification, and path-traversal rejection tests. Running `setup.sh` against the real manifest correctly stops because zero entries are approved and pinned.
- The current managed Cloud skills catalog exposes 23 provider-qualified entries; 22 names match the supplied list. These are already available in this task, but have not been compared to archive hashes.
- Current CLI evidence: `codex mcp list --json` reported zero configured servers; no plugin marketplace is configured; remote marketplace discovery returned HTTP 451 `no_biscuit_no_service`.

## Execution steps

1. **Get source artifacts into the workspace.** Obtain the full `TitanByte-skill-source-audit.json` and split the migration archive into valid, self-contained ZIP files below 32 MiB each. Preserve relative directories and an index of the original archive parts. Do not use a partial archive.
2. **Inventory safely.** List ZIP entries before extraction. Reject absolute paths, `..` traversal, symlinks, special files, duplicate paths, and unreasonable expanded sizes. Extract only into a quarantine directory outside skill discovery paths. Do not run archive scripts.
3. **Reconcile counts and hashes.** Verify the audit records against all archive entries: registered directory count, unique names, exact `SKILL.md` hashes, variants, installation records, and enabled/disabled state. Explain or resolve the 709-vs-685 discrepancy from evidence, not guesses.
4. **Resolve provenance.** Match every skill variant to upstream repository, immutable commit/tag, path, and license. Use the candidate maps as leads only. Name matches alone do not prove that an archive copy is identical to an upstream skill.
5. **Review bundles.** Inspect complete file trees, including hidden files, scripts, references, assets, hooks, and MCP declarations. Run the `check-skills` review before any source is activated. Record OS/runtime/auth requirements, license status, and adaptation required.
6. **Separate product types.** Install only reviewed standalone skills under `Saas-System/.agents/skills/`. Treat managed plugins as plugin marketplace packages, not as ordinary skill folders. Keep each of the claimed 17 plugin entries disabled unless source, license, marketplace access, and required configuration have been verified. Create only sanitized MCP config from the eight actual declarations; never copy values.
7. **Install approved bundles.** Populate `approved-bundles/` and the manifest with immutable source commits, complete per-file SHA-256 inventories, explicit license/security approvals, and source enabled state. Use `setup.sh`; do not bypass its checks. Leave unsupported or disabled variants separately recorded.
8. **Verify discovery and behavior.** Run `verify-installation.sh`, inspect Codex discovery from the repository root, and exercise each installed skill with a minimal representative task. Report managed catalog availability separately from local repository installation.
9. **Persist the result.** Update the manifests and this handover with actual counts and test evidence. Review staged diffs for secrets and redistribution issues, then commit and push only approved skill files and installation configuration to the authorized repository.

## Stop conditions and reporting

Do not mark migration complete while source counts, variants, enabled state, or licenses remain unresolved. If one skill is blocked, record the exact path, reason, and alternative and continue with the others. If the archive or audit cannot be transferred, continue only with read-only source research; do not install upstream candidates as substitutes for unverified exported variants.

At each checkpoint report counts for: source variants inspected, variants approved, variants installed, managed packages reused, variants disabled, and variants blocked. Include file hashes and test results where applicable.

## Files to maintain

- `skills-manifest.json`: canonical per-variant source, state, compatibility, approval, and install record.
- `plugins-manifest.json`: plugin identity/version/marketplace/license/configuration and enabled state.
- `mcp-manifest.json`: sanitized declarations only; no credentials.
- `upstream-candidate-*.json`: candidate evidence; never treat as export reconciliation.
- `COMPATIBILITY_REPORT.md`: limitations and verified evidence.
- `setup.sh` / `verify-installation.sh`: fail-closed installation and actual on-disk verification.
