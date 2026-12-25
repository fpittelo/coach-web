# MADR-0046: Use standard rootless Podman for manual QA validation

- **Status:** accepted
- **Date:** 2026-12-25
- **Deciders:** @architect, @devops, @cyber-security, @fpittelo

> **Supersedes:** the unaccepted normalized-adapter draft on `abandoned/543-normalized-adapter`. No adapter code was pushed or merged. This replacement is documentation-led with one narrow existing-CRUD-script authentication fix. @fpittelo accepted it on 2026-12-25; its index entry travels with the runbook PR. It is not release authority.

## Context

Release #541 AC2 needs QA evidence on a host with rootless Podman but no Docker executable. The PO installed signed Ubuntu `podman-compose 1.5.0-2`. A custom normalized JSON adapter was proposed to reconcile provider output with Docker-oriented scripts, but review found provider-trust, secret-environment, image-resolution, process-cleanup, and parser risks. The PO abandoned that adapter and requested standard Podman utilisation.

The existing AC2 text names `./scripts/e2e-preflight.sh qa`; a manual Podman runbook therefore requires an explicit, prior PO + cyber-approved AC2 amendment. It must not silently weaken any health, image, secret, loopback, CRUD, or cleanup gate. Re-scope review found that the original `verify_icu_crud.py` constructed `MCPClient(url)` without the QA bearer token. The narrow token-forwarding correction and its dummy set/unset/empty/token-nonlogging tests are implemented in commit `137df03472675de3dec623777ea01cc17c597e35`; final review and merge remain pending before the manual CRUD gate can authenticate.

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

Chosen option: **Option 3**. @fpittelo approved the re-scope and linked #541 AC2 manual-exception amendment and accepted this MADR on 2026-12-25. Manual use remains conditional on final @cyber-security approval of the exact runbook/exception, MADR indexing through merge of the runbook PR, the complete equivalence matrix, and all other pre-use gates.

The runbook uses `PODMAN_COMPOSE_PROVIDER=/usr/bin/podman-compose` as a shell-level standard provider selector and `/usr/bin/podman compose` for ordinary Compose operations. A PO-created local Compose override pins the PO-approved immutable coach-web and coach-mcp digests for every pull/start/inspect operation. Standard `podman ps -a` project-label enumeration proves the exact service set, including stopped or unexpected containers. Allowlisted inspect formats verify authoritative health and desired/effective port maps; before/after host-listener comparison proves effective loopback exposure.

The existing CRUD verifier runs with only the scripts directory mounted read-only, the approved image ID, and the resolved QA network—never the repository root, `.env.qa`, or inline secrets. Its existing script fix is **implemented in commit `137df03472675de3dec623777ea01cc17c597e35`**: it reads `COACH_MCP_AUTH_TOKEN` with `os.environ.get(...) or None` and passes it into the existing `MCPClient` `auth_token` parameter, with dummy set/unset/empty forwarding and token-nonlogging tests. PO MADR acceptance is complete and indexing travels with the runbook PR; final review, merge, final cyber approval, and runtime QA remain **pending**. Standard `podman run --env COACH_MCP_AUTH_TOKEN` may inject only that named variable from the PO’s local shell after the fix is reviewed and merged. A fixed runner name/project label and a reviewed `cleanup` function installed with `trap cleanup EXIT` in a non-interactive fail-fast Bash block cover interruption cleanup; manual recovery and independent checks remain mandatory after SIGKILL. After startup, container `.Image` values and current image IDs/RepoDigests are checked again against the approved identities. Health enumeration and inspection repeat every 2 seconds for at most 180 seconds, matching the existing preflight bound. Independent marked-event absence and lane-resource checks are mandatory after every pass, failure, or interruption; the cleanup function tears down the lane on pass, failure, or interruption. Missing or ambiguous evidence blocks tagging.

Only `docs/admin_guide.md`, the new `docs/qa-standard-podman-runbook.md`, `.env.qa.example` comments (including the missing Fernet-key entry), this MADR and its `docs/adr/README.md` index entry, and the narrow token-forwarding fix in `scripts/verify_icu_crud.py` with `tests/test_verify_icu_crud.py` are in scope. Adapter scripts, runtime shims, production/CI scripts, and workflows are excluded. **Manual QA may start only after this PO-accepted MADR is indexed in `docs/adr/README.md` through merge of the runbook PR and every other pre-use approval is complete**; MADR acceptance alone does not authorize manual QA.

## Consequences

- **Positive:** no custom parser or long-running compatibility software; standard Podman behavior is explicit and reviewable; all existing quality and security gates can be retained with a small runbook and existing-script diff.
- **Negative:** manual execution and attestation require more PO effort and discipline than push-button automation. Evidence must be complete and unambiguous. Merging the runbook changes advances `main`, so #541 needs fresh exact-SHA approval and AC1 evidence.
- **Mitigations:** PO acceptance plus final cyber approval before manual use; complete equivalence matrix; fixed `/usr/bin:/bin` PATH and immutable digest override; after-start image identity checks; minimal named-token injection and environment sentinels; PO-only sensitive execution without xtrace; fixed-format non-sensitive evidence; independent absence/listener/resource checks including explicit named-volume retention; fail-closed stop rules; formal reviews, CI/DV, and normal release approval.
