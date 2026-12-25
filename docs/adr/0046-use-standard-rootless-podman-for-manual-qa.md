# MADR-0046: Use standard rootless Podman for manual QA validation

- **Status:** accepted
- **Date:** 2026-12-25
- **Deciders:** @architect, @devops, @cyber-security, @fpittelo

> **Supersedes:** the unaccepted normalized-adapter draft on `abandoned/543-normalized-adapter`. No adapter code was pushed or merged. This replacement is documentation-led with one narrow existing-CRUD-script authentication fix. @fpittelo accepted it on 2026-12-25 and PR #544 merged its index entry. Amendment 0001 below travels with the reset-amendment PR. It is not release authority.

## Amendment 0001 — Disposable QA reset (2026-12-25)

@fpittelo explicitly approved a scoped reset amendment (#541 comment 8070657741) after the standard runbook proved disproportionate for the PO. For this reset run only, `coach-web-qa_coach-data` is disposable; no dev/prod volume is affected. Before key generation/startup and after every cleanup path, delete only that exact volume if present and prove `/usr/bin/podman volume exists coach-web-qa_coach-data` exits `1`. Exit `0` or inconclusive/error results fail closed and bar retaining/restarting the volume until standard MADR-0008 escrow is in place.

The escrow waiver applies only with proven pre-start/final absence, no application C2 data write, and no database backup, snapshot, export, or other copy created or retained. `AUTH_SESSION_SECRET` is required only for `AUTH_ENABLED=true` and is omitted for this compose-pinned `AUTH_ENABLED=false` run. A reviewed transient PO-local helper generates `COACH_MCP_AUTH_TOKEN` and `DATA_ENCRYPTION_KEY` non-echoingly into verified regular, non-symlink, mode-0600 `.env.qa`; values never enter argv, logs, evidence, or sharing. Internal MCP authentication, immutable images, CRUD/independent event absence, all non-volume resource checks, and redaction remain mandatory. Execution requires final @cyber-security approval of the exact amendment/helper, merge of the amendment PR, and every other PO pre-use gate; no tag, release, or production deployment is authorized by this amendment.

## Context

Release #541 AC2 needs QA evidence on a host with rootless Podman but no Docker executable. The PO installed signed Ubuntu `podman-compose 1.5.0-2`. A custom normalized JSON adapter was proposed to reconcile provider output with Docker-oriented scripts, but review found provider-trust, secret-environment, image-resolution, process-cleanup, and parser risks. The PO abandoned that adapter and requested standard Podman utilisation.

The existing AC2 text names `./scripts/e2e-preflight.sh qa`; a manual Podman runbook therefore requires an explicit, prior PO + cyber-approved AC2 amendment. It must not silently weaken any health, image, secret, loopback, CRUD, or cleanup gate. Re-scope review found that the original `verify_icu_crud.py` constructed `MCPClient(url)` without the QA bearer token. The narrow token-forwarding correction and its dummy set/unset/empty/token-nonlogging tests are implemented in commit `137df03472675de3dec623777ea01cc17c597e35` and merged through PR #544 at `9d5e849acd9d896fa098df1c5fae0e8c95dacb64`.

## Decision Drivers

- Use standard rootless `podman compose`, `podman ps`, `podman inspect`, `podman image inspect`, `podman port`, and `podman run` commands rather than a custom compatibility layer.
- Preserve every existing QA assertion through a complete equivalence matrix and redacted evidence.
- Keep credentials and CRUD execution PO-only; agents review fixed pass/fail evidence only.
- Pin immutable approved image digests and enumerate all project containers, including stopped and unexpected ones.
- Fail closed on missing/ambiguous evidence, ineffective loopback checks, incomplete cleanup, or unproven test-event absence.
- Keep the diff limited to the runbook, template/MADR, and the existing CRUD script’s token forwarding; avoid any new runtime compatibility software supply-chain surface.

## Considered Options

### Option 1: Custom normalized adapter

- Pros: automates translation between provider and Docker JSON schemas.
- Cons: custom parser/supervisor attack surface, secret-environment and cleanup risks, substantial review cost. Rejected and abandoned by the PO.

### Option 2: Automated direct-command rewrite

- Pros: retains push-button preflight automation.
- Cons: still requires a new runtime compatibility implementation and another security review cycle. Deferred; not part of #543.

### Option 3: PO-executed standard-Podman manual runbook

- Pros: uses standard commands and direct allowlisted inspect formats; no new parser, resolver, wrapper, or supervisor; smallest standards-based diff.
- Cons: requires careful PO execution, attestation, redaction, and an explicit AC2 manual-exception amendment.

### Option 4: Remove local QA validation entirely

- Pros: fastest tag path.
- Cons: removes substantive release evidence and is not authorized by this record.

## Decision Outcome

Chosen option: **Option 3**. @fpittelo approved the re-scope and linked #541 AC2 manual-exception amendment and accepted this MADR on 2026-12-25; PR #544 merged the accepted/indexed record and narrow fix. Manual use remains conditional on final @cyber-security approval of the exact runbook/exception and reset amendment/helper, merge of the amendment PR, the complete equivalence matrix, and all other pre-use gates.

The runbook uses `PODMAN_COMPOSE_PROVIDER=/usr/bin/podman-compose` as a shell-level standard provider selector and `/usr/bin/podman compose` for ordinary Compose operations. A PO-created local Compose override pins the PO-approved immutable coach-web and coach-mcp digests for every pull/start/inspect operation. Standard `podman ps -a` project-label enumeration proves the exact service set, including stopped or unexpected containers. Allowlisted inspect formats verify authoritative health and desired/effective port maps; before/after host-listener comparison proves effective loopback exposure.

The existing CRUD verifier runs with only the scripts directory mounted read-only, the approved image ID, and the resolved QA network—never the repository root, `.env.qa`, or inline secrets. Its existing script fix is **implemented in commit `137df03472675de3dec623777ea01cc17c597e35`**: it reads `COACH_MCP_AUTH_TOKEN` with `os.environ.get(...) or None` and passes it into the existing `MCPClient` `auth_token` parameter, with dummy set/unset/empty forwarding and token-nonlogging tests. PO MADR acceptance/indexing and the narrow fix merge are complete through PR #544. Manual use requires final @cyber-security approval of the exact reset amendment/helper and merge of the amendment PR; runtime QA evidence remains mandatory before tagging. Standard `podman run --env COACH_MCP_AUTH_TOKEN` may inject only that named variable from the PO’s local shell after the fix is reviewed and merged. A fixed runner name/project label and a reviewed `cleanup` function installed with `trap cleanup EXIT` in a non-interactive fail-fast Bash block cover interruption cleanup; manual recovery and independent checks remain mandatory after SIGKILL. After startup, container `.Image` values and current image IDs/RepoDigests are checked again against the approved identities. Health enumeration and inspection repeat every 2 seconds for at most 180 seconds, matching the existing preflight bound. Independent marked-event absence and lane-resource checks are mandatory after every pass, failure, or interruption; the cleanup function tears down the lane on pass, failure, or interruption. Missing or ambiguous evidence blocks tagging.

The original delivery scope was `docs/admin_guide.md`, `docs/qa-standard-podman-runbook.md`, `.env.qa.example`, this MADR/index, and the narrow token-forwarding fix with tests. Amendment 0001 additionally changes only this MADR/index, the runbook, admin guide, and `.env.qa.example` comments; its transient preparation helper remains PO-local and uncommitted. Adapter scripts, runtime shims, production/CI scripts, and workflows are excluded. **Manual QA may start only after the accepted MADR and reset amendment are indexed through their PR merges, final @cyber-security approval of the exact runbook/helper is recorded, and every other pre-use approval is complete**; MADR acceptance alone does not authorize manual QA.

## Consequences

- **Positive:** no custom parser or long-running compatibility software; standard Podman behavior is explicit and reviewable; all existing quality and security gates can be retained with a small runbook and existing-script diff.
- **Negative:** manual execution and attestation require more PO effort and discipline than push-button automation. Evidence must be complete and unambiguous. Merging the runbook changes advances `main`, so #541 needs fresh exact-SHA approval and AC1 evidence.
- **Mitigations:** PO acceptance plus final cyber approval before manual use; complete equivalence matrix; fixed `/usr/bin:/bin` PATH and immutable digest override; after-start image identity checks; minimal named-token injection and environment sentinels; PO-only sensitive execution without xtrace; fixed-format non-sensitive evidence; independent absence/listener/resource checks including reset-run pre-start/final named-volume absence (standard retention outside the reset run); fail-closed stop rules; formal reviews, CI/DV, and normal release approval.
