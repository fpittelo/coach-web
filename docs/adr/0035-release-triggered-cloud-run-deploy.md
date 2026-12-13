# MADR-0035: Release-Triggered Cloud Run Deploy — Publish Release + One Approval Click

- **Status:** accepted (2026-12-13 — PO sign-off @fpittelo; implementation #488 merged & shipped in v0.27.0, release-triggered deploy verified live)
- **Date:** 2026-12-12
- **Deciders:** @fpittelo (PO request 2026-12-12, after deploy run #28 failed on a hand-typed input and run #29 required manually-resolved digests), @architect (design, issue #488 grooming), @devops (implementation consensus 2026-12-12, folded into the regroomed issue)
- **Related:** Sprint 42 marker #487 · issue #488 · MADR-0027 (Cloud Run operating model — single gated job) · MADR-0017 (trunk+tag) · MADR-0020 (release publishing) · MADR-0031 (public landing surface) · #411 (exact-digest deploy invariant)

## Context

The Cloud Run production lane (`.github/workflows/cloud-run-deploy.yaml`, MADR-0027) deploys from GitHub Actions in a single `gcp-cloud-run` environment-gated job: image inputs are resolved to exact `@sha256:…` digests (first step, BEFORE any GCP auth), then the console pod and the landing service are deployed and fail-closed gates assert the result. Since #411, release-class tags (`prod`, `latest`, `v*`) are REFUSED as dispatch inputs — they resolve to the LAST RELEASE build in GHCR, not the current trunk artifact, and that stale-release digest caused three live prod incidents.

Releases follow trunk+tag (MADR-0017): `vX.Y.Z` is tagged on `main`, the GitHub Release is published (MADR-0020), and `deploy.yaml` ("Deploy Coach Web Image") builds and pushes BOTH `:vX.Y.Z` images (console + landing) and verifies them in GHCR (`Verify pushed images`) before it can succeed. The release → prod gap was closed by hand: the PO resolved two sha256 digests and dispatched the lane with both inputs (PO request 2026-12-12 after v0.26.0 deploy friction — run #28 failed on a hand-typed input, run #29 required manually-resolved digests).

The goal: **publish release → one `gcp-cloud-run` approval click → deployed**, with no manual digests and no weakening of any deploy-lane invariant.

## Decision Drivers

- **Owner ergonomics:** the deploy trigger rides the release the PO already approves; zero inputs to hand-resolve.
- **Exact-digest invariant (#411):** only an exact `@sha256:…` ref may reach Cloud Run; the #411 refusal of release-class tags as INPUTS stays verbatim.
- **Single approval gate (MADR-0027 Am. 0001):** the whole GCP pipeline stays in the one `gcp-cloud-run` environment-gated job — a new trigger cannot bypass per-JOB approvals.
- **Fail-fast ordering:** digest resolution remains the first step inside the gated job, BEFORE any GCP auth; a resolution failure is a failed run with zero GCP mutation.
- **No coupling / no duplication:** the shared build pipeline stays decoupled from the gated deploy lane; no second copy of ~1,500 lines of gates.
- **Zero new permissions/secrets:** keyless WIF only; digest resolution is anonymous (packages are public); `contents: read` + `id-token: write` unchanged.

## Considered Options

1. **`release: published` trigger + poll for image availability (rejected).** Fires before the images exist (the Release object is notes-first), couples the lane to a notes-only object, and needs polling — a KIS violation.
2. **`workflow_call` chaining / deploy job inside `deploy.yaml` (rejected).** Couples the shared build pipeline to the gated deploy lane; two gated jobs would prompt twice (or one ungated job would split MADR-0027 Am. 0001).
3. **Separate auto-deploy workflow file (rejected).** Duplicates ~1,500 lines of gated gates; drift hazard.
4. **`workflow_run` on "Deploy Coach Web Image" + job-level `if:` (CHOSEN).** `deploy.yaml` is a single job that builds the console image, builds the landing image, then `Verify pushed images` (imagetools over every pushed tag, both surfaces) before it can succeed — `workflow_run` with `types: [completed]` + `conclusion == 'success'` therefore fires only after BOTH `:vX.Y.Z` tags are verified present in GHCR. The release-published-vs-images-available race is eliminated **by construction**, not by polling. Because `workflow_run` supports no ref filter at the trigger level, the **job-level `if:` is the filter**: `github.event_name == 'workflow_dispatch' || (github.event_name == 'workflow_run' && github.event.workflow_run.conclusion == 'success' && startsWith(github.event.workflow_run.head_branch, 'v'))` — the `workflow_dispatch ||` arm is mandatory (the manual path dies without it).

## Decision

Extend `.github/workflows/cloud-run-deploy.yaml` (issue #488, and nothing else):

1. Add trigger `workflow_run: {workflows: ["Deploy Coach Web Image"], types: [completed]}` (exact workflow NAME, not filename).
2. Job-level `if:` as above — successful release builds only (`head_branch` = the pushed `v*` tag); failed builds and dev/qa lane builds (`head_branch: main`) are skipped as 0-job runs (no approval prompt, no GCP auth).
3. Both dispatch inputs become optional (`required: false`) with an explicit **three-state input guard** in the resolve steps:
   - both empty + `workflow_run` → **auto path**: derive `RELEASE_TAG` from `github.event.workflow_run.head_branch` (in-step `^v[0-9]` guard — defense in depth behind the job-level `if:`), resolve both digests from `ghcr.io/fpittelo/coach-web:${RELEASE_TAG}` and `ghcr.io/fpittelo/coach-web-landing:${RELEASE_TAG}` with the identical `imagetools inspect` → `^sha256:[0-9a-f]{64}$` logic, and add a `| Release tag | <tag> (auto) |` row to the job summary;
   - both empty + `workflow_dispatch` → fail fast: "pass both digests (manual) or push a v* release tag (auto)" — no ambiguous `repo:` ref may reach imagetools;
   - exactly one empty → fail fast: "console and landing inputs are required together" (every deploy ships both surfaces — MADR-0031);
   - both non-empty → the existing manual path **byte-identical**, including the #411 refusal (verbatim).
4. The auto path never passes a tag as an input: the tag is derived from the event payload and only the resolved digest is dereferenced at mutation time (AC3).

**Tag-pinning argument (per the @cyber-security pre-merge review, condition C1):** the GHCR `:vX.Y.Z` tag is written by the release build of that ref — `deploy.yaml`'s `v*` tag-push lane is the only lane that publishes a `:vX.Y.Z` tag (its `main` push and `workflow_dispatch` lanes publish only `:dev`/`:qa`/`:prod`/`:latest`/`:sha-…`) — and `deploy.yaml` verifies the pushed tags in GHCR before its success feeds the `workflow_run` trigger. That write is a **process invariant, not an enforced one**: re-running the release build, or force-pushing the same tag, re-points `:vX.Y.Z`; and because digest resolution happens **after** the `gcp-cloud-run` approval click (trade-off (a)), the approval binds the **release tag**, not a pre-committed digest — what ships is whatever `:vX.Y.Z` resolves to at resolve time. The invariant that protects the deploy is therefore the next one, not the immutability of the tag: only the **digest** — never the mutable tag — is dereferenced at mutation time. The lane resolves `:vX.Y.Z` to an exact `@sha256:…` via imagetools, ships that digest in the rendered service YAML, and re-resolves from scratch on every run (no digest caching). A tag re-point after resolution cannot change what a completed run deployed.

**Recorded trade-offs (accepted — do not "fix"):**
- (a) resolution happens AFTER the approval click — an ungated pre-resolve job is rejected (it would split the single gated job, MADR-0027 Am. 0001);
- (b) every dev-lane `main` push produces a skipped 0-job run entry — irreducible `workflow_run` cost;
- (c) the auto path executes the main-HEAD version of the deploy workflow (trunk+tag makes main-HEAD and the tag identical at release time);
- (d) **no retry** — a resolution failure means a real anomaly (the images were imagetools-verified moments earlier); the correct retry is a UI re-run, which replays the original event payload — the same `GITHUB_SHA`/`GITHUB_REF` and the same upstream `workflow_run` payload — so the derived release tag and therefore the resolved digests are identical to the first attempt. Whether a re-run inherits the original environment approval is **not documented by GitHub**; treat the re-run as requiring a fresh `gcp-cloud-run` approval until that behaviour is observed, and do not rely on approval carry-over (condition C2, @cyber-security verdict 2026-12-12).

**Invariants (non-negotiable, verified in review):** exact-digest deploys only (#411); the `gcp-cloud-run` environment gate remains the single per-run PO approval — a `workflow_run` trigger cannot bypass it (approvals are per-JOB); resolution stays the first step inside the gated job, BEFORE any GCP auth; keyless WIF only; zero new permissions/secrets; no concurrency-group rename or `cancel-in-progress` change.

## Out of Scope

No changes to `deploy.yaml` (the auto path is a pure consumer of its verified outputs); no `release: published` coupling, polling or existence checks; no digest caching, retry loops or cross-workflow output passing; no reusable-workflow refactor; no qa/dev auto-deploy (qa stays manual dispatch, dev stays build-only); no IAP/IAM/WIF/Secret Manager changes; no local MADR-0024 compose-lane changes; no Cloud Run topology changes (3-container pod stays; the 2-container reduction is #441). Test tags (`v*-rc*`) are BANNED as release evidence — they would repoint the mutable GHCR tags and deploy a non-release artifact to prod.

## Consequences

The PO flow for a production deploy becomes: approve the release (one `@fpittelo` approval, Rule 5) → tag + `gh release create` → one `gcp-cloud-run` approval click on the auto-triggered run. Evidence plan (#488): E2 — the skipped 0-job run on the next main push; E3 — one manual `latest` dispatch refused with the #411 error; E1 — at the next real release, `event=workflow_run` + waiting state + digest equality (imagetools vs run summary vs both `gcloud run services describe` outputs). The manual dispatch runbook stays as the fallback (docs/admin_guide.md → Production deploy lane).
