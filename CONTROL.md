# Control repository operating contract

**Authority:** Control Protocol v1 is accepted. The v2 research and this standardized repository harness are additive review-stage improvements; they do not silently amend, freeze, or supersede v1 or any project-specific accepted specification. This file is an operating aid, not a grant of permissions.

## Roles and authority
- Owner: objectives, risk acceptance, protected/default-branch merges, production deployment, financial and irreversible decisions, frozen specification changes.
- Control: bounded task planning, source/evidence inspection, independent evaluation, review-branch coordination, actionable escalation.
- Codex/implementer: implement narrowly scoped branch changes, tests, and reproducible handoff. It cannot self-certify VERIFIED or USER ACCEPTED.
- Deterministic verifier: actual CI/test/security/schema/browser evidence. A passed check proves only the criteria it covers.

## Evidence ladder
UNKNOWN -> ASSUMED -> OBSERVED -> TESTED -> VERIFIED -> USER ACCEPTED.

OBSERVED = inspected source or artifact. TESTED = named test executed against an identifiable revision. VERIFIED = independent evidence satisfies the stated acceptance gates and scope/security review. USER ACCEPTED = an explicit owner decision where required. A builder's claims or a green CI badge alone cannot promote a gate to VERIFIED.

## Risk boundaries
- R0: inspect and research, read-only.
- R1: isolated disposable experiments.
- R2: authorized scoped development, commits, pushes and draft PRs.
- R3: default/protected-branch merges; obtain fresh explicit owner approval.
- R4: production, VM, infrastructure, database, credentials, secrets or deployment; obtain separate fresh explicit approval.
- R5: destructive/irreversible operations, financial actions, or frozen contract/spec changes; obtain specific approval.
A merge never implies permission to deploy. Do not use production systems or real-money operations for fixture tests.

## Task and verification lifecycle
Intent -> bounded contract -> implement -> builder self-check -> independent verify -> owner gate (if needed) -> integrate -> separately approved release -> observe -> learn.

Each task specifies baseline SHA, scope/exclusions, expected outcomes, adversarial/negative tests, risk tier, estimated effort (nonbinding), measurable acceptance gates, stop conditions and handoff. Prefer a single primary repo per task. Stop after repeated identical failures without new evidence; escalate risk or scope changes rather than silently changing the task.

Independently verify the exact HEAD SHA, changed files, applicable checks, failed/skipped/unrun tests, attack/failure paths, dependency/security impacts and weakened/deleted tests. Commit changes invalidate exact-head CI evidence; rerun relevant checks. Count progress only from explicitly verified gates; if weighting is not approved, use equal weights and report the numerator/denominator.

## Source of truth and project boundaries
- docs/control/project-context.md identifies project-specific sources and test/release cautions.
- docs/control/project-state.json is a **baseline-scoped snapshot**, not an automatically updated live dashboard. Verify changing facts from GitHub or the actual runtime.
- docs/control/task-contract.md, verification-handoff.md, decision-template.md, and incident-template.md are templates, not approvals.
- Existing more restrictive project contracts, frozen specifications and security boundaries remain in force. Reconcile branch-local instructions; do not overwrite them blindly.

## Release and learning
Before production automation, independently establish release artifact identity, verified backup and restore, staging, health checks, rollback and monitoring. GitHub green is not deployment-ready. Turn important incidents into permanent regressions or enforcement mechanisms. Monitor meaningful state changes rather than sending routine no-change notifications. Track verified outcomes, first-pass quality, rework, escaped defects, owner-attention minutes, and cost.
