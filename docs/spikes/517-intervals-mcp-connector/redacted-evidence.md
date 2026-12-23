# #517 AC2 — Redacted OAuth/SDK/transport probe evidence

**Date:** 2026-12-23 (Europe/Zurich) · **Endpoint:** `https://mcp.intervals.icu/mcp` · **Locked SDK:** `mcp 2.2.0` (`httpx2 2.13.0`, `httpx 0.28.1`, `pydantic 2.13.5`, Python 3.12)
**Scope:** unauthenticated, isolated, disposable probes only. No browser, no owner credentials, no authorization link followed, no token obtained, no production mutation.

> **C1 redaction:** this note contains only status codes, non-sensitive metadata names/values, tool/field names, timings, and redaction attestations. It excludes state, PKCE verifiers/challenges, callback query strings, cookies, authorization headers, MCP session IDs, tokens, authorization codes/links, client secrets/IDs, SDK tracebacks and tool payloads. The disposable probe scripts and their temporary client state lived only under `/tmp/opencode` (never committed) and were removed after recording these facts.

## 1. Discovery and transport

| Probe | Result |
| :--- | :--- |
| `GET https://mcp.intervals.icu/mcp` (Accept JSON+SSE, `follow_redirects=False`, 15 s timeout) | `401` in ~96–99 ms; `WWW-Authenticate: Bearer realm="OAuth", resource_metadata="https://mcp.intervals.icu/.well-known/oauth-protected-resource/mcp", scope="intervals:read"`; `server: cloudflare` |
| `GET https://mcp.intervals.icu/mcp/` | `401` (~70 ms), no redirect |
| `GET http://mcp.intervals.icu/mcp` | `301` → `https://mcp.intervals.icu/mcp` (same-host upgrade only; SDK `stream_within_origin` accepts same-host http→https default-port upgrade) |
| `POST /mcp` with a non-secret canary bearer | `401`, `content-type: application/json`, 68-byte body, `WWW-Authenticate` with `resource_metadata` present |
| `OPTIONS /mcp` preflight (Origin set to the console origin; repeated with a third-party Origin) | `204`; `Access-Control-Allow-Origin` reflects the supplied Origin; `Access-Control-Allow-Headers: Authorization, *` |
| TLS certificate | verified by `httpx` default context; CN `intervals.icu`, issuer `Google Trust Services`, validity 2026-12-04 → 2027-03-04; egress host `mcp.intervals.icu` only (no redirects followed) |

## 2. Protected-resource and authorization-server discovery (RFC 9728 / RFC 8414)

| URL | Status | Non-sensitive fields |
| :--- | :--- | :--- |
| `/.well-known/oauth-protected-resource/mcp` | `200` | `authorization_servers=["https://mcp.intervals.icu"]`, `resource="https://mcp.intervals.icu/mcp"`, `resource_name="Intervals MCP Connector"`, `bearer_methods_supported=["header"]`, `scopes_supported=["intervals:read"]` |
| `/.well-known/oauth-protected-resource` | `200` | same metadata |
| `/.well-known/oauth-authorization-server` | `200` | `issuer="https://mcp.intervals.icu"`, `authorization_endpoint="https://mcp.intervals.icu/authorize"`, `token_endpoint="https://mcp.intervals.icu/token"`, `registration_endpoint="https://mcp.intervals.icu/register"`, `revocation_endpoint="https://mcp.intervals.icu/token"`, `grant_types_supported=["authorization_code","refresh_token"]`, `response_types_supported=["code"]`, `response_modes_supported=["query"]`, `code_challenge_methods_supported=["S256"]`, `token_endpoint_auth_methods_supported=["client_secret_basic","client_secret_post","none"]`, `client_id_metadata_document_supported=true`, `authorization_response_iss_parameter_supported=true`, `protected_resources=["https://mcp.intervals.icu/mcp"]`, `scopes_supported=["intervals:read"]` |
| `/.well-known/openid-configuration` | `404` | — |
| `/.well-known/oauth-authorization-server/mcp` | `404` | — |

## 3. Dynamic client registration / redirect URI policy

| Probe | Result |
| :--- | :--- |
| DCR, native loopback `http://127.0.0.1:8765/callback`, `application_type=native`, `token_endpoint_auth_method=none` | `201` (~163 ms): `client_id` issued, `token_endpoint_auth_method="none"`, **no `client_secret`**, `grant_types=["authorization_code","refresh_token"]`, `response_types=["code"]`, redirect URI count 1; response fields do not echo `scope` or `application_type` |
| DCR, production-shaped `https://coach-web-afff35tqxq-oa.a.run.app/auth/intervals/callback`, `application_type=web`, `token_endpoint_auth_method=none`, `scope=intervals:read` | `201` (~131 ms): public client, no secret, same grant/response set |
| DCR, non-loopback `http://example.invalid/callback` | `400` `invalid_client_metadata`: "Redirect URI must use https, or http on a loopback host" |
| SDK `OAuthClientProvider` with `client_metadata_url` (CIMD) | SDK uses the metadata URL as `client_id` (HTTPS, non-root path); AS advertises CIMD support. No CIMD document was hosted/probed by this spike |
| SDK DCR path (no `client_metadata_url`) | registers a public client, stores issuer `https://mcp.intervals.icu`, rejects unusable registrations fail-closed (`check_registration_usable`) |

Disposable DCR clients created during the probe: four (no secret, no tokens); the AS exposes no client-deletion endpoint observed. Their local identifiers were deleted with the temporary probe state.

## 4. Authorization endpoint policy

| Probe (no browser interaction; `follow_redirects=False`) | Result |
| :--- | :--- |
| Baseline: `response_type=code`, valid client, exact registered redirect URI, state, PKCE S256, `resource=https://mcp.intervals.icu/mcp`, `scope=intervals:read` | `200` (~183 ms), login/consent HTML page served, `Set-Cookie` present (not logged/stored) |
| Missing PKCE | `302` to exact registered redirect URI with `error=invalid_request`, "Public clients must use PKCE with the authorization code flow.", `state` and RFC 9207 `iss` present |
| `code_challenge_method=plain` | `302` with `error=invalid_request`, "The plain PKCE method is not allowed. Use S256 instead." |
| Wrong redirect URI (same origin, different path) | `400`, no redirect |
| Wrong `resource` | `302` with `error=invalid_target`, "The resource parameter must name exactly one configured protected resource" |
| Unknown `client_id` | `400`, no redirect |
| `scope=intervals:write` | `200` login/consent page (not rejected) — see scope discrepancy below |
| `scope=intervals:read intervals:write` | `200` login/consent page (not rejected) |

## 5. Token and revocation endpoint policy

| Probe (no real code/token exists) | Result |
| :--- | :--- |
| `grant_type=authorization_code`, bogus code, valid PKCE verifier, valid client, resource | `400` `invalid_grant` ("Invalid authorization code format") |
| same, without `code_verifier` | `400` `invalid_grant` (format rejected before PKCE check — server-side PKCE is enforced at authorize for public clients, observed above) |
| `grant_type=refresh_token`, bogus refresh token | `400` `invalid_grant` ("Invalid token format") |
| `POST /token` with `token`, `token_type_hint`, valid `client_id` (RFC 7009-shaped) | `200` empty body (`text/plain`), also `200` with an unknown `token_type_hint`; with unknown/missing `client_id`: `401` |
| `POST /revoke` | `404` (revocation uses the advertised `/token` endpoint) |

## 6. Locked-SDK flow observations (`mcp 2.2.0`)

| Observation | Evidence |
| :--- | :--- |
| PRM → AS discovery, issuer validation, scope selection | SDK completed discovery and validated `issuer == https://mcp.intervals.icu`; authorization URL carried `response_type=code`, `code_challenge_method=S256`, 43-char challenge, 43-char state, `resource` equal to the MCP endpoint, `scope=intervals:read` (selected from `WWW-Authenticate`), exact registered `redirect_uri` |
| DCR vs CIMD | DCR produced a 16-char public `client_id`; CIMD produced a 68-char HTTPS metadata URL used as `client_id`; both stored `issuer` and `token_endpoint_auth_method="none"` |
| State mismatch | SDK raised `OAuthFlowError`; exception message **contains both state values** (confirmed with a disposable canary) |
| Wrong `iss` / empty code | SDK raised `OAuthFlowError` fail-closed |
| Token exchange failure | SDK raised `OAuthTokenError`; exception message includes the server response body text (contains `invalid_grant`) |
| SDK error logging | `mcp.client.auth.oauth2` logs `"OAuth flow error"` with `logger.exception` (traceback); with default logging the canary state value appeared in captured log output; suppressed/redacted logger config produced zero log lines and zero canary occurrences |
| `httpx2` logging | INFO request-line records contain no state/code/token; `httpcore2` DEBUG records can contain request-header material (`Authorization` substring observed) — never enable DEBUG |
| Restart/expiry handling | `OAuthClientProvider._initialize()` loads stored tokens but does **not** restore `token_expiry_time`; a stored token is treated as valid regardless of `expires_in`; an expired stored token yields a 401 then a full interactive re-auth, **not** a refresh |
| Refresh failure handling | when expiry is known and refresh returns non-200 (including 5xx/429 in code), the SDK clears in-memory tokens; it does not clear persistent storage (`TokenStorage` has no delete API); a `WARNING "Token refresh failed: 400"` was observed |
| `httpx2` compatibility | `mcp 2.2.0` transports require `httpx2.AsyncClient` (`streamable_http_client(http_client=...)`), not the app's `httpx 0.28.1`; both packages ship `py.typed` |
| Strict typing probe | `mypy --strict --python-version 3.12` passed for the OAuth/httpx2/streamable client snippet except `OAuthClientMetadata(redirect_uris=[str])` → `list-item` error (Pydantic expects `AnyUrl`) |
| Redirects/timeouts | SDK default client: 30 s connect/write/pool, 300 s SSE read; `follow_redirects` off; MCP requests follow only same-origin redirects (plus same-host http→https default-port upgrade) and keep the method; OAuth auth-flow requests follow ≤5 same-origin redirects; cross-origin redirects are refused |

## 7. Scope / authority discrepancy (observed)

- Discovery (PRM + AS metadata) and `WWW-Authenticate` advertise only `intervals:read`. The SDK therefore requests `scope=intervals:read`.
- The authorization endpoint accepted `scope=intervals:write` and `scope=intervals:read intervals:write` without an error response (login/consent page).
- Portfolio MADR-0043 (accepted 2026-12-23) observed live 44 tools on the athlete connection including write/delete tools, 2 MCP resources (`conventions`, `orientation`), 0 templates, 0 skills, and server instructions; granted scope names and the consent-page witness remained UNVERIFIED there and remain UNVERIFIED here (no consent).
- Conclusion carried into the matrix/MADR: assume **account-wide grant with no observable read-only scope variant**; client-side default-deny + deterministic write guards are the only write control; client-side denies do not reduce token authority.

## 8. C1 canary-secret redaction attestation (disposable)

| Run | Log canary occurrences | State canary in SDK exception text |
| :--- | :--- | :--- |
| Default logging (mcp/httpx2/httpcore2 at DEBUG) | `0` for code/access/refresh; state mismatch run leaked the state canary via the SDK error traceback | `true` |
| Proposed policy (suppress `mcp.client.auth.oauth2`; `httpx2`/`httpcore2` ≥ WARNING; wrap exceptions to fixed structural codes) | `0` for all canaries; `0` log lines emitted by the SDK probe | `true` in raw exception object → **must be mapped to a static error code, never logged/copied** |

**Required dependent-child regression tests:** canary tokens/code/state/verifier/secret never appear in captured logs, HTTP access logs (callback query string excluded), browser URLs/cookies (except the encrypted HttpOnly state cookie), SQLite, GCS/local files, or GitHub evidence; SDK auth logger suppressed/redacted; exception mapping asserted.

## 9. Probe limitations and owner-consent gate

Not observable without the owner's interactive browser consent (Intervals.icu Supporter plan confirmed in MADR-0043; agent must not use browser on authenticated personal apps or invent credentials):

- successful authorization-code exchange with a real consent code;
- granted scope names / consent-page witness and location-sharing box state;
- live authenticated `initialize` / `tools/list` / tool schemas/results/confirmation mechanics;
- live token refresh, access/refresh token lifetimes/rotation, and real-token revocation;
- authenticated Streamable HTTP session behavior (session ID, SSE stream, server instructions/resources).

Portfolio MADR-0043 provides prior live evidence for 44 tool names, 2 resources, 0 templates/skills and instructions present after the PO's sign-in on 2026-12-23. Coach-web must record this as a portfolio-evidence cross-reference, not an independent observation; a one-time owner connect/disconnect probe (or explicit PO acceptance of portfolio evidence + deferred authenticated smoke in a child) is required before AC2/AC5 live findings can be marked observed.
