# MADR-0047: Browser voice dictation

- **Status:** accepted
- **Date:** 2027-01-01
- **Deciders:** @architect (author), @fpittelo (PO), @developer (technical consensus), @cyber-security (binding conditions)

> **Acceptance record:** @fpittelo explicitly accepted the actual MADR as written on 2027-01-01 at commit `81961d24f2973c552614d1f859aecc44877064de` ([PR #570 comment 8283346519](https://github.com/fpittelo/coach-web/pull/570#issuecomment-8283346519)). This records the acceptance referenced by the draft's pending-acceptance note; it is not release/deploy authority or a waiver of #563's implementation and evidence gates.

## Context

Coach Web has a disabled microphone placeholder in the existing chat composer. Issue #206 previously abandoned voice input because Chrome's Web Speech API can send audio to Google. On 2027-01-01, after being reminded of that decision and the possible audio egress, @fpittelo explicitly selected **Browser dictation** and accepted possible browser/OS-vendor audio processing for this single-owner application. That option selection was the informed risk choice required to reopen the subject; the actual MADR was separately reviewed and explicitly accepted as recorded above.

Phase 1 proposes dictation into the existing composer while Coach continues to answer in chat. Dictated text must remain reviewable and editable, and nothing may be sent until explicit Send/Enter. Phase-2 spoken Coach replies are a separate, unscheduled story (#564). The delivery constraints are KIS/YAGNI, Swiss nLPD transparency, explicit consent, preservation of the existing single-send path, and no new backend audio surface.

## Decision Drivers

- **Minimal architecture:** avoid a backend, new dependencies, new secrets, and a new audio-retention surface for phase 1.
- **Informed privacy choice:** make browser/OS-vendor audio processing explicit rather than implying local-only recognition.
- **User control:** require fresh opt-in for every recognition session and human review before any Coach request.
- **Existing contracts:** preserve the current composer, single form-submit dispatch, `POST /api/agent/stream`, OpenRouter/routed-LLM flow, and encrypted transcript/retention behavior.
- **Honest availability and evidence:** feature detection proves API presence only; browser support and vendor behavior require manual evidence.
- **Audit honesty:** recognition mistakes and vendor-side copies must remain visible as residual limitations.

## Considered Options

### Option 1: Browser default `SpeechRecognition`

- Pros: smallest frontend-only change; no backend audio upload, provider secret, or new dependency; dictated text stays in the existing reviewable composer; unavailable browsers can receive an honest fallback.
- Cons: microphone audio may be processed on-device or by a browser/OS vendor; locality, retention, logging, training, subprocessors, and region can vary and are not verified by Coach Web; browser/language support and recognition quality vary.

### Option 2: On-device-only browser recognition

- Pros: stronger locality expectation where a verified on-device implementation and language pack exist; no intended vendor audio egress in that configuration.
- Cons: narrower browser, OS, language-pack, and settings support; API feature detection alone cannot prove on-device behavior; unsupported configurations would need an honest unavailable state rather than silent fallback to a vendor.

### Option 3: Backend provider speech-to-text

- Pros: potential regional control and independence from browser recognition behavior; a Swiss-region provider could make the processing location more explicit.
- Cons: introduces raw-audio upload, backend routes, IAM/secrets, network and retention controls, cost, and a new processor; a Google GCP choice would not remove Google as processor; disproportionate for phase 1.

### Option 4: Self-hosted speech-to-text

- Pros: greatest direct control over infrastructure, audio handling, and retention.
- Cons: substantial model, language, infrastructure, security, operations, and cost complexity; disproportionate for a single-owner phase-1 composer feature.

## Decision Outcome

Chosen option: **Option 1 — Browser default `SpeechRecognition`**, because it is the smallest reversible phase-1 architecture that preserves review-before-send and avoids a new backend audio surface, under the PO's explicit acceptance of possible browser/OS-vendor processing.

**Scope and supersession:** this reverses **only** the voice-input abandonment disposition in #206 (comments [6108755779](https://github.com/fpittelo/coach-web/issues/206#issuecomment-6108755779) and [6108790133](https://github.com/fpittelo/coach-web/issues/206#issuecomment-6108790133)). Every other #206 decision remains unchanged, and no prior MADR is superseded. Backend audio upload/transcription, raw-audio persistence, spoken replies/TTS, auto-send, always-on/background listening, automatic recognition restart, new dependencies, and CSP changes are excluded.

**Data flow:** browser microphone → browser/OS recognition (on-device or vendor-hosted; locality **not determined**) → recognition text only in the existing composer → user review/edit → explicit Send/Enter → the existing single dispatch to `POST /api/agent/stream` → existing OpenRouter/routed-LLM processing → existing encrypted transcript and retention flow. Recognition callbacks never send a message.

**Consent:** the first microphone click after each page load opens an inline privacy notice and starts no capture. An explicit Start action acknowledges the notice and starts recognition; Cancel starts nothing. Acknowledgement is volatile page state, not a persisted preference. Every later recognition session requires a fresh explicit microphone action. There is no background listening, wake word, automatic restart, or auto-send.

## Consequences

- **Positive:** no backend STT provider, audio database, new secret, or frontend dependency is introduced; users can review and correct text before the existing single-send path; unsupported environments can retain typed input with an honest explanation.
- **Negative:** dictated audio may leave the device and become subject to vendor retention/logging/subprocessors outside Coach Web's control; browser support and recognition accuracy vary; vendor copies are outside Coach Web's Clear memory/purge boundary.
- **Audit limitation:** speech-to-text mistakes create a repudiation/audit limitation because the stored turn is the reviewed text, not the original spoken audio. Review before Send is therefore a required control, not an optional convenience.
- **Mitigations:** acknowledged notice before first capture after each page load; fresh opt-in per session; no auto-send/restart; text-only composer flow; static accessible errors; recognition invalidation before abort on submit/reset/stream/pagehide/helper cancellation; late callbacks ignored; interim-only submit discards interim text and sends zero POST; typed fallback preserved; manual evidence required before any support claim.

## Compliance and Verification Contract

### Permitted and prohibited claims

Coach Web may claim only that **Coach Web itself adds no raw-audio receipt, upload, storage, or dictation-specific audio/transcript logging**, and that only recognition text enters the composer before explicit Send/Enter. It must not claim local-only/on-device processing, zero vendor retention/logging/training, Swiss-only processing, CSP as a recognition-privacy control, or Clear memory deleting vendor copies. Vendor locality, retention, logging, training, subprocessors, and region vary by browser/OS/version/language/settings and are not verified by Coach Web.

### Browser/vendor terms gate

**No browser support matrix is claimed by this decision.** Before #563 claims support for any browser, its manual evidence must identify the exact browser/version/OS, the actual browser/OS recognition provider, and that provider's current official privacy terms. The following official references are evaluation starting points, **not** support claims or proof of recognition behavior:

| Evaluation family | Official privacy references to verify before any support claim |
| :--- | :--- |
| Chrome / Chromium | [Google Privacy Policy](https://policies.google.com/privacy) and [Chrome Browser Privacy Policy](https://www.google.com/chrome/privacy/) |
| Edge / Windows | [Microsoft Privacy Statement](https://privacy.microsoft.com/privacystatement) |
| Safari / Apple OS | [Apple Privacy Policy](https://www.apple.com/legal/privacy/) |
| Firefox / Gecko | [Firefox Privacy Notice](https://www.mozilla.org/privacy/firefox/) |

The actual browser/OS/vendor terms govern. If the recognition provider or audio routing cannot be observed, the evidence must say **not determined**; the team must not infer locality or privacy from feature detection, DevTools, or CSP.

### Required #563 manual evidence matrix

| Evidence area | Required record |
| :--- | :--- |
| Environment | Browser/version/OS, secure context, language and relevant settings; exact vendor terms for every browser claimed as supported |
| Notice and consent | Notice visible before first capture after each page load; Start/Cancel behavior; fresh opt-in for every later session; no persisted acknowledgement |
| Permission | Microphone grant, denial, and revocation behavior with static owner-safe messaging |
| Availability | Unsupported/insecure-context state; no recognition attempt or permission prompt; typed fallback |
| Transcript behavior | Interim/final composition, preservation of existing text, clean spacing, empty-result no-op, Stop/edit/Cancel behavior |
| Send boundary | No auto-send; exactly one existing same-origin POST after explicit Send and after Enter; recognition callbacks never submit |
| Empty submit | Interim-only submit invalidates/discards recognition text, re-checks `input.trim()`, and sends zero POST |
| Lifecycle invalidation | Submit, stream start, reset/new chat, pagehide, and helper cancellation invalidate before `abort()`; late result/error/end callbacks are ignored and planned aborts are silent |
| Errors and restart | Static mappings for permission/service/no-speech/network/audio-capture/language/generic failures; no automatic restart or permission-prompt loop |
| Stop residual | Watch for a browser that does not fire `onend` after Stop; record any persistent stopping lock as residual evidence rather than adding a timeout framework in phase 1 |
| Network timing | No Coach Web request during recognition; only the existing same-origin POST after explicit Send/Enter |
| Vendor routing | Observed provider/routing and applicable terms, or **not determined** when unobservable; never inferred from DevTools or CSP |

Manual evidence must use synthetic, non-sensitive dictation and redacted screenshots/logs. Sensitive audio, personal/health dictation, credentials, vendor tokens, and unredacted snapshots must not be attached.

### References

- [MDN: `SpeechRecognition`](https://developer.mozilla.org/en-US/docs/Web/API/SpeechRecognition)
- [MDN: Using the Web Speech API, including on-device recognition](https://developer.mozilla.org/en-US/docs/Web/API/Web_Speech_API/Using_the_Web_Speech_API#on-device_speech_recognition)
- [#561 grooming consensus](https://github.com/fpittelo/coach-web/issues/561#issuecomment-8279924926), including @developer CONSENSUS and @cyber-security APPROVE WITH BINDING CONDITIONS
- [#562 acceptance and documentation contract](https://github.com/fpittelo/coach-web/issues/562)
