"""Tests for the Coach Web FastAPI application factory, healthcheck and static serving."""

import logging
import re
import sqlite3
import traceback
from collections.abc import AsyncIterator, Sequence
from datetime import date
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from coach_web.agent import (
    DEFAULT_SYSTEM_PROMPT,
    REASSERT_CLAUSE,
    AgentEvent,
    apply_temporal_anchor,
)
from coach_web.agent_settings import save_agent_settings
from coach_web.app import CSP_POLICY, STATIC_DIR, create_app, lifespan, resolve_version
from coach_web.auth.middleware import SESSION_COOKIE
from coach_web.auth.tokens import create_session_token
from coach_web.config import MCPAuthConfigError, Settings
from coach_web.debrief import DEFAULT_ATHLETE_ID
from coach_web.maintenance import (
    STARTUP_DURABILITY_ERROR_MESSAGE,
    StartupDurabilityError,
)
from coach_web.objectives import ObjectiveProfile, save_objective_profile

# The exact minimal policy decided in the STRIDE #87 sign-off (conditions
# C2/C5) and shipped as middleware in #84, with the single #319 img-src
# exception for the Google avatar CDN. Hardcoded here — independent of
# the application constant — so an accidental policy change fails this test.
EXPECTED_CSP_POLICY = (
    "default-src 'self'; script-src 'self' 'unsafe-eval'; style-src 'self'; "
    "img-src 'self' data: https://*.googleusercontent.com; font-src 'self'; "
    "connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; "
    "form-action 'self'"
)

GITHUB_LANDING_HREF = "https://github.com/fpittelo/coach-web"
GITHUB_LANDING_ANCHOR = f'href="{GITHUB_LANDING_HREF}"'


def _strip_github_landing_navigation(html: str) -> str:
    """Remove the one approved GitHub navigation href before external-URL checks.

    The landing page may carry exactly this user-initiated repository link
    (#534); every other external URL stays prohibited.
    """
    assert html.count(GITHUB_LANDING_ANCHOR) == 1
    return html.replace(GITHUB_LANDING_ANCHOR, "", 1)


class _CspProbeAgent:
    """Minimal agent yielding one token event, for response-header pins (#148)."""

    async def __aenter__(self) -> "_CspProbeAgent":
        """Enter the agent context."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit the agent context."""

    async def run(
        self,
        message: str,
        *,
        history: list[Any] | None = None,
        pre_emitted_outcomes: Sequence[str] = (),
    ) -> AsyncIterator[AgentEvent]:
        """Yield a single token event for the supplied message."""
        yield AgentEvent(type="token", data={"text": "hello"})


class TestCreateApp:
    """Application factory behaviour."""

    def test_returns_fastapi_instance(self) -> None:
        """create_app() returns a configured FastAPI application."""
        app = create_app()

        assert isinstance(app, FastAPI)

    def test_fails_closed_when_mcp_auth_is_required_without_a_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#467 C3: an enabled-but-empty MCP token refuses to boot (Cloud Run)."""
        monkeypatch.delenv("COACH_MCP_AUTH_TOKEN", raising=False)
        monkeypatch.setenv("COACH_MCP_AUTH_REQUIRED", "true")

        with pytest.raises(MCPAuthConfigError, match="COACH_MCP_AUTH_TOKEN"):
            create_app()

    def test_sets_application_metadata(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The application exposes the Coach Web title and the resolved version (#198)."""
        monkeypatch.setenv("COACH_WEB_VERSION", "1.2.3-test")
        app = create_app()

        assert app.title == "Coach Web"
        assert app.version == "1.2.3-test"

    def test_mounts_static_directory(self) -> None:
        """Static assets are mounted under /static."""
        app = create_app()

        mounted_paths = {getattr(route, "path", None) for route in app.routes}

        assert "/static" in mounted_paths

    def test_registers_health_routes(self) -> None:
        """Both /health and the /healthz alias are registered."""
        app = create_app()

        registered_paths = {getattr(route, "path", None) for route in app.routes}

        assert "/health" in registered_paths
        assert "/healthz" in registered_paths

    def test_index_html_is_present_in_static_dir(self) -> None:
        """The Swiss minimalist placeholder index.html ships with the package."""
        index = STATIC_DIR / "index.html"

        assert index.is_file()
        assert "Coach Web" in index.read_text(encoding="utf-8")

    def test_cors_middleware_allows_configured_origin(self, migrated_db: Path) -> None:
        """CORS middleware echoes the configured origin."""
        with TestClient(create_app()) as client:
            response = client.get("/health", headers={"Origin": "http://localhost:8000"})

        assert response.headers.get("access-control-allow-origin") == "http://localhost:8000"


class TestResolveVersion:
    """Version resolution contract (#198): env override > metadata > fallback.

    The reported version must never be a stale hardcoded value: release
    images get the git tag via the build-time ``COACH_WEB_VERSION`` override,
    local installs report the installed distribution metadata, and bare
    source checkouts degrade to the honest ``0.0.0`` sentinel.
    """

    def test_env_override_wins_over_installed_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC1 (#198): a build-time override beats installed metadata."""
        monkeypatch.setenv("COACH_WEB_VERSION", "0.9.4")

        assert resolve_version() == "0.9.4"

    def test_env_override_reaches_the_health_payload(
        self, monkeypatch: pytest.MonkeyPatch, migrated_db: Path
    ) -> None:
        """The override flows through create_app into /healthz (the bug surface)."""
        monkeypatch.setenv("COACH_WEB_VERSION", "0.9.4")

        with TestClient(create_app()) as client:
            payload = client.get("/healthz").json()

        assert payload["version"] == "0.9.4"

    def test_empty_override_falls_through_to_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """An empty override (image built without the build-arg) is ignored."""
        monkeypatch.setenv("COACH_WEB_VERSION", "")

        assert resolve_version() == version("coach-web")

    def test_unset_override_reports_installed_metadata(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """AC3 (#198): with no override, the reported version IS the metadata."""
        monkeypatch.delenv("COACH_WEB_VERSION", raising=False)

        assert resolve_version() == version("coach-web")

    def test_bare_checkout_falls_back_to_the_honest_sentinel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """PackageNotFoundError (bare checkout) resolves to 0.0.0 — never 0.1.0."""
        monkeypatch.delenv("COACH_WEB_VERSION", raising=False)

        with patch("coach_web.app.version", side_effect=PackageNotFoundError):
            assert resolve_version() == "0.0.0"


class TestHealthEndpoint:
    """Healthcheck contract."""

    def test_health_returns_healthy_payload(self, migrated_db: Path) -> None:
        """GET /health returns the canonical status payload."""
        with TestClient(create_app()) as client:
            response = client.get("/health")

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "healthy"
        assert payload["service"] == "coach-web"
        assert payload["version"]
        assert payload["uptime_seconds"] >= 0

    def test_healthz_alias_matches_health(self, migrated_db: Path) -> None:
        """GET /healthz is an alias of GET /health."""
        with TestClient(create_app()) as client:
            health = client.get("/health")
            healthz = client.get("/healthz")

        assert healthz.status_code == 200
        health_payload = health.json()
        healthz_payload = healthz.json()
        assert healthz_payload["status"] == health_payload["status"]
        assert healthz_payload["service"] == health_payload["service"]
        assert healthz_payload["version"] == health_payload["version"]


class TestStaticServing:
    """Static asset serving."""

    def test_root_serves_index_html(self, migrated_db: Path) -> None:
        """GET / serves the single-page interface."""
        with TestClient(create_app()) as client:
            response = client.get("/")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "Coach Web" in response.text

    def test_static_mount_serves_index_html(self, migrated_db: Path) -> None:
        """GET /static/index.html serves the same placeholder."""
        with TestClient(create_app()) as client:
            response = client.get("/static/index.html")

        assert response.status_code == 200
        assert "Coach Web" in response.text


class TestLandingPage:
    """Landing page for unauthenticated visitors on the public route (#398).

    ``/`` is public by design (AC4 #65). The index handler now branches on the
    verified session cookie: a valid ``cw_session`` keeps today's chat console
    (avatar + rehydrate opt-in, #319/#351), while an absent, invalid or expired
    session gets the static landing page (:file:`static/landing.html`) — hero
    pitch, one Sign in CTA to ``/auth/login``, privacy footer, zero JavaScript
    and zero external requests. AUTH_ENABLED=false lanes (dev/qa) keep the
    byte-parity ``FileResponse`` of ``index.html``. Fail-safe by contract: any
    cookie/validation error resolves to the landing variant — ``/`` can never
    500.
    """

    OWNER_EMAIL = "frederic.pitteloud@gmail.com"
    SESSION_SECRET = "unit-test-session-signing-key-0123456789abcdef"  # noqa: S105

    SIGNIN_CTA = 'href="/auth/login"'
    SIGNIN_SLOT_PREFIX = "<!-- #180 signin-slot:"

    def _session_cookie(self, ttl_seconds: int = 600) -> str:
        """Craft a session token as if issued by a successful login."""
        return create_session_token(self.OWNER_EMAIL, self.SESSION_SECRET, ttl_seconds=ttl_seconds)

    def test_unauthenticated_root_serves_the_landing_page(self, auth_client: TestClient) -> None:
        """AC1: no session → the landing page, never the chat console."""
        response = auth_client.get("/")
        html = response.text

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert self.SIGNIN_CTA in html
        # The console markup never leaks to a visitor without a session.
        assert '<form class="composer"' not in html
        assert 'class="identity-bar"' not in html
        assert "data-conversation-restore=" not in html
        assert "/static/app.js" not in html
        assert self.SIGNIN_SLOT_PREFIX not in html

    def test_landing_cta_is_the_only_auth_navigation(self, auth_client: TestClient) -> None:
        """AC2: exactly one same-origin Sign in link; no logout surface."""
        html = auth_client.get("/").text

        assert html.count(self.SIGNIN_CTA) == 1
        assert "/auth/logout" not in html
        assert "http://" not in html
        assert "https://" not in _strip_github_landing_navigation(html)

    def test_landing_page_loads_only_local_assets(self) -> None:
        """AC1/security: landing assets reference nothing but same-origin files.

        Grep-level contract (no CDN, no third-party fonts, no trackers — the
        Swiss nLPD no-tracking posture) and no script at all: the page is
        inert HTML + one local stylesheet.
        """
        html = (STATIC_DIR / "landing.html").read_text(encoding="utf-8")
        css = (STATIC_DIR / "landing.css").read_text(encoding="utf-8")

        assert "http://" not in html
        assert "https://" not in _strip_github_landing_navigation(html)
        assert "http://" not in css
        assert "https://" not in css
        assert "<script" not in html.lower()
        assert "@import" not in css.lower()
        assert 'href="/static/landing.css"' in html

    def test_landing_stylesheet_is_served_publicly(self, auth_client: TestClient) -> None:
        """The stylesheet rides the existing public /static mount."""
        response = auth_client.get("/static/landing.css")

        assert response.status_code == 200
        assert "text/css" in response.headers["content-type"]

    def test_authenticated_root_renders_the_fallback_avatar(self, auth_client: TestClient) -> None:
        """#319 supersedes byte-for-byte: a signed-in session renders the avatar.

        The pre-#319 contract served the static file byte-for-byte to
        authenticated sessions; #319 AC2 replaces that with the profile
        avatar injection. A session issued before #319 (no name/picture
        claims) degrades to the initial-letter fallback with the email as
        the native tooltip — no broken image, no template error.
        """
        auth_client.cookies.set(SESSION_COOKIE, self._session_cookie())

        response = auth_client.get("/")

        assert response.status_code == 200
        assert 'href="/static/landing.css"' not in response.text
        assert self.SIGNIN_SLOT_PREFIX in response.text
        assert '<span class="avatar avatar--fallback"' in response.text
        assert 'title="frederic.pitteloud@gmail.com"' in response.text
        assert ">F</span>" in response.text

    def test_authenticated_root_serves_the_console(self, auth_client: TestClient) -> None:
        """AC3: a valid session gets today's console, not the landing page."""
        auth_client.cookies.set(SESSION_COOKIE, self._session_cookie())

        response = auth_client.get("/")
        html = response.text

        assert response.status_code == 200
        assert 'class="identity-bar"' in html
        assert '<form class="composer"' in html
        assert 'data-conversation-restore="true"' in html
        assert 'href="/static/landing.css"' not in html

    def test_auth_disabled_root_is_unchanged(self, migrated_db: Path) -> None:
        """AC3: AUTH_ENABLED=false lanes (dev/qa) render exactly as today."""
        with TestClient(create_app()) as client:
            response = client.get("/")

        assert response.status_code == 200
        assert 'href="/static/landing.css"' not in response.text
        assert self.SIGNIN_SLOT_PREFIX in response.text
        assert response.text == (STATIC_DIR / "index.html").read_text(encoding="utf-8")

    def test_invalid_session_cookie_fails_safe(self, auth_client: TestClient) -> None:
        """AC4: a malformed cookie renders the landing page — never a 500."""
        auth_client.cookies.set(SESSION_COOKIE, "not-a-jwt")

        response = auth_client.get("/")

        assert response.status_code == 200
        assert self.SIGNIN_CTA in response.text

    def test_expired_session_cookie_fails_safe(self, auth_client: TestClient) -> None:
        """AC4: an expired session renders the landing page."""
        auth_client.cookies.set(SESSION_COOKIE, self._session_cookie(ttl_seconds=-10))

        response = auth_client.get("/")

        assert response.status_code == 200
        assert self.SIGNIN_CTA in response.text

    def test_landing_page_carries_the_exact_policy(self, auth_client: TestClient) -> None:
        """CSP untouched: the ASGI wrapper stamps the exact policy on it too."""
        response = auth_client.get("/")

        assert response.headers["content-security-policy"] == CSP_POLICY


class TestLandingAssets:
    """Content and presentation contract of the landing assets (#398 AC5)."""

    def _html(self) -> str:
        return (STATIC_DIR / "landing.html").read_text(encoding="utf-8")

    def _css(self) -> str:
        return (STATIC_DIR / "landing.css").read_text(encoding="utf-8")

    def test_landing_page_is_semantic_html5(self) -> None:
        """Semantic landmarks, one h1 and a mobile viewport declaration."""
        html = self._html()

        for landmark in ("<header", "<main", "<footer", "<h1"):
            assert landmark in html
        assert '<meta name="viewport" content="width=device-width, initial-scale=1"' in html
        assert html.count("<h1") == 1
        assert 'lang="en"' in html

    def test_landing_page_presents_the_product(self) -> None:
        """Hero pitch, three feature cards (plans, approval, debrief)."""
        html = self._html()

        assert "AI endurance coach" in html
        assert html.lower().count("<article") == 3
        assert "approval" in html.lower()
        assert "debrief" in html.lower()

    def test_landing_footer_links_the_legal_pages(self) -> None:
        """#457 AC1: the GCP-era footer drops hosting claims, links the legal pages.

        The europe-west6/encryption-at-rest copy and the "no trackers" fine
        print described the retired local-only hosting; the footer keeps the
        nLPD anchor and navigates to the two public legal documents.
        """
        html = self._html()
        footer = html[html.index("<footer") :]

        assert "nLPD" in footer
        assert '<a href="/disclaimer">Disclaimer</a>' in footer
        assert '<a href="/privacy">Privacy Policy</a>' in footer
        for retired in ("encrypted at rest", "europe-west6", "No trackers"):
            assert retired not in footer, retired

    def test_landing_styles_are_system_font_only_and_tokenized(self) -> None:
        """System font stack, CSS custom properties, no webfont fetch."""
        css = self._css().lower()

        assert "system-ui" in css
        assert ":root" in css
        assert "--" in css
        assert "@font-face" not in css
        assert "url(" not in css

    def test_landing_styles_are_mobile_first(self) -> None:
        """Base rules target small screens; a min-width query scales up."""
        css = self._css().lower()

        assert "@media (min-width:" in css
        assert "@media (max-width:" not in css


class TestLandingGitHubLink:
    """Issue #534: singular, accessible, privacy-preserving GitHub header link."""

    def _html(self) -> str:
        return (STATIC_DIR / "landing.html").read_text(encoding="utf-8")

    def _css(self) -> str:
        return (STATIC_DIR / "landing.css").read_text(encoding="utf-8")

    def _anchor(self) -> str:
        html = self._html()
        assert html.count(GITHUB_LANDING_ANCHOR) == 1
        assert html.count("https://github.com") == 1
        match = re.search(
            rf'<a\b[^>]*href="{re.escape(GITHUB_LANDING_HREF)}"[^>]*>.*?</a>',
            html,
            re.DOTALL,
        )
        assert match is not None
        return match.group(0)

    def test_header_has_exactly_one_same_tab_github_link(self) -> None:
        """AC1: one exact repository href in the shared header, no new tab."""
        html = self._html()
        header = html[html.index('<header class="site-header">') : html.index("</header>")]

        assert header.count(GITHUB_LANDING_ANCHOR) == 1
        assert len(re.findall(r"<a\b", html)) == 4  # GitHub + Sign in + 2 legal links
        anchor = self._anchor()
        assert 'target="' not in anchor
        assert 'role="button"' not in anchor

    def test_link_is_named_and_its_inline_svg_is_hidden(self) -> None:
        """AC2: accessible name on the anchor; inline SVG hidden from AT."""
        anchor = self._anchor()

        assert 'aria-label="Coach Web on GitHub"' in anchor
        assert 'referrerpolicy="no-referrer"' in anchor
        assert "<svg" in anchor
        assert 'aria-hidden="true"' in anchor
        assert 'focusable="false"' in anchor
        assert "<img" not in anchor
        assert "src=" not in anchor

    def test_focus_ring_and_responsive_header_use_existing_tokens(self) -> None:
        """AC2: visible :focus-visible ring; header splits brand and link."""
        css = self._css()

        focus = re.search(r"\.github-link:focus-visible\s*\{([^}]*)\}", css)
        assert focus is not None
        focus_block = focus.group(1)
        assert "outline:" in focus_block
        assert "var(--ink)" in focus_block

        header = re.search(r"\.site-header\s*\{([^}]*)\}", css)
        assert header is not None
        header_block = header.group(1)
        assert "display: flex" in header_block
        assert "justify-content: space-between" in header_block
        assert "gap:" in header_block


class TestPublicLegalPages:
    """Public Disclaimer & Privacy Policy pages (#457 AC3/AC4).

    Both documents are pure static HTML served by the console app (and by the
    public landing container) with short public caching: value-free content
    keyed to no session. The source assets stay inside MADR-0031's static
    boundary — no script, no inline style (CSP ``style-src 'self'``), no
    external URL, no console path space.
    """

    PAGES = (("disclaimer", "Disclaimer"), ("privacy", "Privacy Policy"))

    @pytest.mark.parametrize(("slug", "heading"), PAGES)
    def test_page_is_public_and_cacheable(
        self, auth_client: TestClient, slug: str, heading: str
    ) -> None:
        """Unauthenticated 200 + public max-age=300 + the shipped CSP."""
        response = auth_client.get(f"/{slug}")

        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert heading in response.text
        assert response.headers["cache-control"] == "public, max-age=300"
        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY
        assert "set-cookie" not in response.headers

    @pytest.mark.parametrize(("slug", "_heading"), PAGES)
    def test_page_is_semantic_and_self_contained(self, slug: str, _heading: str) -> None:
        """Semantic HTML5, one h1, same-origin stylesheet, zero script/style/URL."""
        html = (STATIC_DIR / f"{slug}.html").read_text(encoding="utf-8")
        lowered = html.lower()

        assert html.startswith("<!doctype html>")
        assert '<html lang="en">' in html
        assert '<meta charset="utf-8" />' in html
        assert '<meta name="viewport" content="width=device-width, initial-scale=1" />' in html
        assert '<link rel="stylesheet" href="/static/landing.css" />' in html
        assert '<header class="site-header">' in html
        assert '<main class="legal">' in html
        assert '<footer class="site-footer">' in html
        assert html.count("<h1") == 1
        assert "<script" not in lowered
        assert "<style" not in lowered
        assert "style=" not in lowered
        assert "http://" not in lowered
        assert "https://" not in lowered
        assert 'href="/auth/login"' not in html
        footer = html[html.index('<footer class="site-footer">') :]
        for target in ('href="/"', 'href="/disclaimer"', 'href="/privacy"'):
            assert target in footer, target

    def test_disclaimer_states_the_medical_ai_and_as_is_boundaries(self) -> None:
        """Medical disclaimer, human oversight gate and the as-is license."""
        lowered = (STATIC_DIR / "disclaimer.html").read_text(encoding="utf-8").lower()

        for phrase in (
            "not medical",
            "physician",
            "human oversight",
            "approval",
            "gpl-3.0-or-later",
            "as is",
        ):
            assert phrase in lowered, phrase

    def test_privacy_policy_covers_gcp_data_and_retention(self) -> None:
        """nLPD controller, GCP hosting, sub-processors and retention rights."""
        lowered = (STATIC_DIR / "privacy.html").read_text(encoding="utf-8").lower()

        for phrase in (
            "nlpd",
            "fadp",
            "google cloud platform",
            "cloud run",
            "cloud storage",
            "fernet",
            "intervals.icu",
            "openrouter",
            "90-day",
            "365-day",
            "clear memory",
            "httponly",
            "samesite=lax",
            "github.com/fpittelo/coach-web",
        ):
            assert phrase in lowered, phrase

    def test_privacy_policy_covers_optional_browser_voice_dictation(self) -> None:
        """#562 AC5: optional browser dictation, vendor audio and opt-in limits."""
        lowered = (STATIC_DIR / "privacy.html").read_text(encoding="utf-8").lower()

        for phrase in (
            "speechrecognition",
            "on-device",
            "speech-recognition service",
            "chrome may send audio to google",
            "non-exhaustive",
            "processor or sub-processor",
            "does not receive, upload, store or log raw audio",
            "only the recognized text in the composer",
            "select send or press enter",
            "explicit opt-in",
            "first capture after each page load requires an",
            "acknowledged inline notice",
            "no background listening or auto-send",
            "openrouter",
            "encrypted chat-retention policy",
            "clear memory",
            "does not delete",
            "vendor-side copies",
        ):
            assert phrase in lowered, phrase


class TestProfileAvatarContract:
    """Google profile avatar in the identity bar (#319).

    A signed-in session renders the owner's Google profile picture
    rightmost in ``identity-actions`` with the profile name as the native
    ``title`` tooltip (AC2). Degradation is deterministic (AC3): no
    ``picture`` claim → initial-letter avatar from the email local-part;
    no ``name`` claim → the email address as tooltip; a pre-#319 session
    token (neither claim) exercises both fallbacks. Unauthenticated and
    auth-disabled lanes render no avatar (unchanged rendering). Interpolated
    claims are HTML-escaped — no user data is ever rendered as raw HTML.
    """

    OWNER_EMAIL = "frederic.pitteloud@gmail.com"
    SESSION_SECRET = "unit-test-session-signing-key-0123456789abcdef"  # noqa: S105
    PROFILE_NAME = "Frederic Pitteloud"
    PICTURE_URL = "https://lh3.googleusercontent.com/a/photo-id"

    def _session_cookie(
        self, name: str | None = None, picture: str | None = None, ttl_seconds: int = 600
    ) -> str:
        """Craft a session token as if issued by a successful login."""
        return create_session_token(
            self.OWNER_EMAIL,
            self.SESSION_SECRET,
            ttl_seconds=ttl_seconds,
            name=name,
            picture=picture,
        )

    def _identity_actions(self, html: str) -> str:
        """Return the identity-actions block of the rendered page."""
        actions_at = html.index('<div class="identity-actions">')
        return html[actions_at : html.index("</div>", actions_at)]

    def test_authenticated_root_renders_the_profile_avatar(self, auth_client: TestClient) -> None:
        """AC2: a signed-in session renders the Google picture as the avatar."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )

        response = auth_client.get("/")

        assert response.status_code == 200
        avatar = '<img class="avatar"'
        assert avatar in response.text
        assert f'src="{self.PICTURE_URL}"' in response.text
        assert 'referrerpolicy="no-referrer"' in response.text
        assert f'alt="{self.PROFILE_NAME}"' in response.text
        assert f'title="{self.PROFILE_NAME}"' in response.text

    def test_avatar_sits_rightmost_in_identity_actions(self, auth_client: TestClient) -> None:
        """AC2: the avatar follows the New chat button inside identity-actions."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )
        html = auth_client.get("/").text

        block = self._identity_actions(html)
        assert '<button\n              class="button button--ghost new-chat"' in block
        assert '<img class="avatar"' in block
        assert block.index("New chat") < block.index('<img class="avatar"')

    def test_avatar_falls_back_to_the_initial_without_picture(
        self, auth_client: TestClient
    ) -> None:
        """AC3: no picture claim → initial-letter avatar from the email local-part."""
        auth_client.cookies.set(SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME))

        response = auth_client.get("/")

        assert response.status_code == 200
        assert '<img class="avatar"' not in response.text
        assert '<span class="avatar avatar--fallback" title="Frederic Pitteloud">F</span>' in (
            response.text
        )

    def test_avatar_tooltip_falls_back_to_the_email_without_name(
        self, auth_client: TestClient
    ) -> None:
        """AC3: no name claim → the email address is the native tooltip."""
        auth_client.cookies.set(SESSION_COOKIE, self._session_cookie(picture=self.PICTURE_URL))

        response = auth_client.get("/")

        assert response.status_code == 200
        assert '<img class="avatar"' in response.text
        assert f'src="{self.PICTURE_URL}"' in response.text
        assert f'alt="{self.OWNER_EMAIL}"' in response.text
        assert f'title="{self.OWNER_EMAIL}"' in response.text

    def test_avatar_claims_are_html_escaped(self, auth_client: TestClient) -> None:
        """nLPD: interpolated claims never render as raw HTML (no injection)."""
        hostile_name = 'Eve"><script>alert(1)</script>'
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=hostile_name, picture=self.PICTURE_URL)
        )

        response = auth_client.get("/")

        assert response.status_code == 200
        assert "<script>" not in response.text
        assert 'title="Eve&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"' in response.text

    def test_unauthenticated_root_renders_no_avatar(self, auth_client: TestClient) -> None:
        """AC3: the unauth landing page carries no avatar markup (#398)."""
        response = auth_client.get("/")

        assert response.status_code == 200
        assert 'href="/auth/login"' in response.text
        assert 'class="avatar' not in response.text


class TestAvatarSignOutMenu:
    """Sign-out dropdown on the profile avatar (#323).

    The #319 avatar becomes the toggle of a minimal Alpine dropdown whose
    single item submits ``POST /auth/logout`` through a native form —
    POST-only is binding (logout-CSRF, ``auth/router.py``): never a GET
    link, never a fetch bypass. The dropdown shell is part of the
    authenticated avatar-slot substitution; the unauthenticated and
    auth-disabled lanes stay avatar-free (byte-identical — the raw static
    file keeps the inert #319 marker). The #319 avatar contract (tooltip,
    no-referrer, fallback) is preserved verbatim inside the toggle.
    """

    OWNER_EMAIL = "frederic.pitteloud@gmail.com"
    SESSION_SECRET = "unit-test-session-signing-key-0123456789abcdef"  # noqa: S105
    PROFILE_NAME = "Frederic Pitteloud"
    PICTURE_URL = "https://lh3.googleusercontent.com/a/photo-id"
    # The exact server-injected toggle markup (multiline, house attribute
    # style) — pinned through aria-haspopup so the ARIA state is bound to
    # the avatar toggle, not to any element on the page.
    TOGGLE_OPEN = (
        "<button\n"
        '                class="avatar-menu__toggle"\n'
        '                type="button"\n'
        '                aria-haspopup="menu"'
    )
    LOGOUT_FORM = '<form method="post" action="/auth/logout">'

    def _session_cookie(
        self, name: str | None = None, picture: str | None = None, ttl_seconds: int = 600
    ) -> str:
        """Craft a session token as if issued by a successful login."""
        return create_session_token(
            self.OWNER_EMAIL,
            self.SESSION_SECRET,
            ttl_seconds=ttl_seconds,
            name=name,
            picture=picture,
        )

    def _identity_actions(self, html: str) -> str:
        """Return the identity-actions block of the rendered page."""
        actions_at = html.index('<div class="identity-actions">')
        return html[actions_at : html.index("</div>", actions_at)]

    def _toggle_bounds(self, html: str) -> tuple[int, int]:
        """Return the (open, close) character offsets of the menu toggle."""
        open_at = html.index(self.TOGGLE_OPEN)
        return open_at, html.index("</button>", open_at)

    def test_avatar_renders_as_a_menu_toggle(self, auth_client: TestClient) -> None:
        """AC1: the signed-in avatar is the toggle of a menu (ARIA wired)."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )

        response = auth_client.get("/")

        assert response.status_code == 200
        assert self.TOGGLE_OPEN in response.text
        assert ":aria-expanded=\"open ? 'true' : 'false'\"" in response.text
        open_at, close_at = self._toggle_bounds(response.text)
        img_at = response.text.index('<img class="avatar"')
        assert open_at < img_at < close_at

    def test_sign_out_item_submits_the_logout_form(self, auth_client: TestClient) -> None:
        """AC2: the menu's single item POSTs /auth/logout via a native form."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )

        response = auth_client.get("/")

        assert response.status_code == 200
        assert self.LOGOUT_FORM in response.text
        assert ">Sign out</button>" in response.text
        # POST-only (logout-CSRF): no GET affordance may exist for logout.
        assert 'href="/auth/logout"' not in response.text

    def test_sign_out_form_sits_in_identity_actions(self, auth_client: TestClient) -> None:
        """The menu lives in the identity bar's actions group, after New chat."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )
        html = auth_client.get("/").text

        block = self._identity_actions(html)
        assert self.LOGOUT_FORM in block
        assert block.index("New chat") < block.index(self.TOGGLE_OPEN)

    def test_menu_is_hidden_until_opened(self, auth_client: TestClient) -> None:
        """AC1: the panel is closed by default — x-show + x-cloak (no flash)."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )

        response = auth_client.get("/")

        assert response.status_code == 200
        assert 'x-data="{ open: false }"' in response.text
        panel_at = response.text.index('class="avatar-menu__panel"')
        panel = response.text[panel_at : response.text.index(">", panel_at)]
        assert 'x-show="open"' in panel
        assert "x-cloak" in panel
        assert 'role="menu"' in panel

    def test_click_outside_and_escape_dismiss_the_menu(self, auth_client: TestClient) -> None:
        """AC1: click-outside and Escape both close the menu."""
        auth_client.cookies.set(
            SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME, picture=self.PICTURE_URL)
        )

        response = auth_client.get("/")

        assert response.status_code == 200
        assert '@click.outside="open = false"' in response.text
        assert '@keydown.escape="open = false"' in response.text

    def test_fallback_avatar_renders_inside_the_toggle(self, auth_client: TestClient) -> None:
        """AC3: the initial-letter fallback keeps the #319 contract in the toggle."""
        auth_client.cookies.set(SESSION_COOKIE, self._session_cookie(name=self.PROFILE_NAME))

        response = auth_client.get("/")

        assert response.status_code == 200
        assert self.TOGGLE_OPEN in response.text
        open_at, close_at = self._toggle_bounds(response.text)
        span_at = response.text.index('<span class="avatar avatar--fallback"')
        assert open_at < span_at < close_at
        assert 'title="Frederic Pitteloud">F</span>' in response.text

    def test_unauthenticated_root_has_no_sign_out_menu(self, auth_client: TestClient) -> None:
        """AC3: the unauthenticated variant stays avatar-free and menu-free."""
        response = auth_client.get("/")

        assert response.status_code == 200
        assert "avatar-menu" not in response.text
        assert "/auth/logout" not in response.text
        assert 'class="avatar' not in response.text

    def test_static_file_keeps_the_inert_avatar_slot(self) -> None:
        """AC3: the raw static file is untouched — the menu is server-injected.

        /static/index.html and the auth-disabled lanes serve the file
        byte-for-byte; the dropdown exists only in the authenticated
        substitution, so those lanes render exactly today's page.
        """
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")

        assert "<!-- #319 avatar-slot:" in html
        assert "avatar-menu" not in html
        assert "/auth/logout" not in html


class TestLifespan:
    """Lifespan startup/shutdown handling."""

    def test_lifespan_populates_application_state(self, migrated_db: Path) -> None:
        """Startup exposes resolved settings and a monotonic start timestamp."""
        app = create_app()

        with TestClient(app):
            assert app.state.settings is not None
            assert app.state.settings.service_name == "coach-web"
            assert app.state.started_at > 0

    def test_lifespan_shutdown_is_clean(self, migrated_db: Path) -> None:
        """The context manager exits without raising."""
        app = create_app()

        with TestClient(app) as client:
            assert client.get("/health").status_code == 200


class TestRun:
    """CLI entrypoint."""

    @patch("coach_web.app.uvicorn")
    def test_run_invokes_uvicorn_factory(self, mock_uvicorn: MagicMock) -> None:
        """run() boots uvicorn against the application factory."""
        from coach_web.app import run
        from coach_web.config import get_settings

        get_settings.cache_clear()
        run()

        mock_uvicorn.run.assert_called_once()
        args, kwargs = mock_uvicorn.run.call_args
        assert args[0] == "coach_web.app:create_app"
        assert kwargs["factory"] is True
        assert kwargs["host"] == "0.0.0.0"  # noqa: S104
        assert kwargs["port"] == 8000


class TestTrustedHostMiddleware:
    """AC6 (#112): the Host allowlist rejects DNS-rebinding attempts."""

    def test_default_allowed_hosts_are_loopback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """TRUSTED_HOSTS defaults to loopback names only."""
        monkeypatch.delenv("TRUSTED_HOSTS", raising=False)

        assert Settings().TRUSTED_HOSTS == ["localhost", "127.0.0.1"]

    def test_evil_host_is_rejected(self, migrated_db: Path) -> None:
        """A non-allowlisted Host is rejected with 400 (#316: / stays fail-closed)."""
        app = create_app(Settings(TRUSTED_HOSTS=["localhost", "127.0.0.1"]))

        with TestClient(app, base_url="http://evil.com") as client:
            response = client.get("/")

        assert response.status_code == 400

    def test_localhost_host_is_allowed(self, migrated_db: Path) -> None:
        """A request with Host: localhost passes the allowlist."""
        app = create_app(Settings(TRUSTED_HOSTS=["localhost", "127.0.0.1"]))

        with TestClient(app, base_url="http://localhost") as client:
            response = client.get("/health")

        assert response.status_code == 200

    def test_loopback_ip_host_is_allowed(self, migrated_db: Path) -> None:
        """A request with Host: 127.0.0.1 passes the allowlist."""
        app = create_app(Settings(TRUSTED_HOSTS=["localhost", "127.0.0.1"]))

        with TestClient(app, base_url="http://127.0.0.1") as client:
            response = client.get("/health")

        assert response.status_code == 200

    def test_allowed_hosts_are_configurable(self, migrated_db: Path) -> None:
        """A custom TRUSTED_HOSTS entry is honored (testability)."""
        app = create_app(Settings(TRUSTED_HOSTS=["coach.example.ch"]))

        with TestClient(app, base_url="http://coach.example.ch") as client:
            response = client.get("/health")

        assert response.status_code == 200

    # ------------------------------------------------------------------
    # #316: the Cloud Run startup HTTP probe sends a non-*.run.app Host
    # (platform-internal probe, e.g. 169.254.169.126). The exact health
    # paths are exempt from host validation; every other route stays
    # fail-closed (MADR-0008 scoped delta).
    # ------------------------------------------------------------------

    def test_cloud_run_probe_host_reaches_healthz(self, migrated_db: Path) -> None:
        """A probe Host outside the allowlist still gets the /healthz response."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://169.254.169.126") as client:
            response = client.get("/healthz")

        assert response.status_code == 200
        assert response.json()["service"] == "coach-web"

    def test_cloud_run_probe_host_reaches_health(self, migrated_db: Path) -> None:
        """A probe Host outside the allowlist still gets the /health response."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://169.254.169.126") as client:
            response = client.get("/health")

        assert response.status_code == 200
        assert response.json()["service"] == "coach-web"

    def test_cloud_run_probe_missing_host_reaches_healthz(self, migrated_db: Path) -> None:
        """A request with an empty Host header still reaches /healthz."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://169.254.169.126") as client:
            response = client.get("/healthz", headers={"host": ""})

        assert response.status_code == 200

    def test_index_still_fails_closed_on_probe_host(self, migrated_db: Path) -> None:
        """Fail-closed: GET / with a probe Host is still rejected with 400."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://169.254.169.126") as client:
            response = client.get("/")

        assert response.status_code == 400
        assert response.text == "Invalid host header"

    def test_api_still_fails_closed_on_probe_host(self, migrated_db: Path) -> None:
        """Fail-closed: /api/* with a probe Host is still rejected with 400."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://169.254.169.126") as client:
            response = client.get("/api/conversation")

        assert response.status_code == 400
        assert response.text == "Invalid host header"

    @pytest.mark.parametrize(
        "traversal_path",
        [
            "/health/",
            "//healthz",
            "/HEALTHZ",
            "/healthz/../api/conversation",
            "/healthz/..%2fapi/x",
        ],
    )
    def test_traversal_variants_fail_closed_on_probe_host(
        self, traversal_path: str, migrated_db: Path
    ) -> None:
        """Fail-closed: traversal variants of the exempt paths stay 400 (#316)."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://169.254.169.126") as client:
            response = client.get(traversal_path)

        assert response.status_code == 400
        assert response.text == "Invalid host header"

    def test_run_app_host_behavior_unchanged(self, migrated_db: Path) -> None:
        """A genuine *.run.app Host passes on / and /healthz alike (#316)."""
        app = create_app(Settings(TRUSTED_HOSTS=["*.run.app"]))

        with TestClient(app, base_url="http://coach-web-00003-xqj.run.app") as client:
            index_response = client.get("/")
            healthz_response = client.get("/healthz")

        assert index_response.status_code == 200
        assert healthz_response.status_code == 200


class TestCspMiddleware:
    """AC (#84, STRIDE #87 conditions C2/C5): the minimal v0.7 CSP everywhere.

    The vendored Alpine standard build compiles ``x-`` expressions at runtime,
    so ``script-src`` must carry ``'unsafe-eval'``; it is contained because
    ``script-src`` has no ``'unsafe-inline'`` (injected inline scripts are
    blocked) and DOMPurify strips every Alpine directive (#81). The
    middleware is registered outermost, so even middleware-generated error
    responses (TrustedHost 400, auth 401/403) carry the header.
    """

    def test_shipped_policy_matches_the_87_signoff(self) -> None:
        """The shipped constant equals the policy decided in #87 verbatim."""
        assert CSP_POLICY == EXPECTED_CSP_POLICY

    def test_index_response_carries_the_exact_policy(self, migrated_db: Path) -> None:
        """GET / is stamped with the exact CSP directive string."""
        with TestClient(create_app()) as client:
            response = client.get("/")

        assert response.status_code == 200
        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY

    def test_health_response_carries_the_exact_policy(self, migrated_db: Path) -> None:
        """GET /health is stamped with the exact CSP directive string."""
        with TestClient(create_app()) as client:
            response = client.get("/health")

        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY

    def test_static_assets_carry_the_exact_policy(self, migrated_db: Path) -> None:
        """Static assets are stamped too (single-origin delivery)."""
        with TestClient(create_app()) as client:
            for path in ("/static/styles.css", "/static/app.js"):
                response = client.get(path)
                assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY, path

    def test_middleware_generated_error_responses_carry_the_policy(self, migrated_db: Path) -> None:
        """Even the TrustedHost 400 rejection path is stamped (outermost)."""
        app = create_app(Settings(TRUSTED_HOSTS=["localhost", "127.0.0.1"]))

        with TestClient(app, base_url="http://evil.com") as client:
            response = client.get("/")

        assert response.status_code == 400
        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY

    def test_unhandled_exception_500_carries_the_exact_policy(self, migrated_db: Path) -> None:
        """Even the ServerErrorMiddleware-rendered 500 carries the header (#148 AC1).

        Starlette builds ``ServerErrorMiddleware`` as the true outermost layer
        of its middleware stack, so a middleware registered via
        ``add_middleware`` runs inside it and cannot stamp the 500 it renders
        for an unhandled exception (the #127 review advisory). The CSP stamp
        must wrap the whole ASGI app so EVERY response — including 500s —
        carries the exact #87 policy.
        """
        app = create_app()

        @app.get("/boom", include_in_schema=False)
        async def boom() -> None:
            raise RuntimeError("boom")

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.get("/boom")

        assert response.status_code == 500
        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY

    def test_sse_stream_response_carries_the_exact_policy(
        self, settings: Settings, migrated_db: Path
    ) -> None:
        """AC2 (#148): the SSE streaming response carries the exact #87 policy.

        Regression pin for the #127 review advisory: the header must survive
        any middleware reordering on the streaming path (no buffering).
        """
        app = create_app(settings)
        app.state.agent_factory = MagicMock(return_value=_CspProbeAgent())

        with TestClient(app) as client:
            with client.stream(
                "POST", "/api/agent/stream", json={"message": "hi", "history": []}
            ) as response:
                response.read()

        assert "text/event-stream" in response.headers["content-type"]
        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY

    def test_auth_401_response_carries_the_exact_policy(self, auth_client: TestClient) -> None:
        """AC2 (#148): the auth 401 rejection carries the exact #87 policy.

        Regression pin for the #127 review advisory: the whitelist boundary's
        own JSON error response must stay stamped after any reordering.
        """
        response = auth_client.post("/api/agent/stream", json={"message": "hi"})

        assert response.status_code == 401
        assert response.headers["content-security-policy"] == EXPECTED_CSP_POLICY


# ---------------------------------------------------------------------------
# Agent-settings prompt assembly at the stream endpoint (MADR-0026, #361)
# ---------------------------------------------------------------------------


class _PromptProbeAgent:
    """Minimal agent carrying the real default prompt, for assembly pins."""

    system_prompt: str = DEFAULT_SYSTEM_PROMPT

    async def __aenter__(self) -> "_PromptProbeAgent":
        """Enter the agent context."""
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Exit the agent context."""

    async def run(
        self,
        message: str,
        *,
        history: list[Any] | None = None,
        pre_emitted_outcomes: Sequence[str] = (),
    ) -> AsyncIterator[AgentEvent]:
        """Yield a single done event for the supplied message."""
        yield AgentEvent(type="done", data={"message": "ok"})


class TestAgentSettingsPromptAssembly:
    """POST /api/agent/stream routes through the assembly seam (#361).

    Failure posture (MADR-0026, cyber C6): a settings read failure joins the
    existing digest-degrade boundary — the prompt falls back to the anchored
    immutable core and the turn never blocks on the settings store.
    """

    def _client_with(self, settings: Settings, agent: Any, session_factory: Any) -> TestClient:
        """Build a TestClient with a stub agent and a real session factory."""
        app = create_app(settings)
        app.state.agent_factory = MagicMock(return_value=agent)
        app.state.db_session_factory = session_factory
        return TestClient(app)

    async def _stream_once(self, client: TestClient) -> None:
        """Drive one stream request to completion (prompt side effects only)."""
        with client.stream(
            "POST", "/api/agent/stream", json={"message": "hi", "history": []}
        ) as response:
            response.read()

    async def test_no_settings_row_is_byte_equivalent_to_the_legacy_prompt(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, db_session_factory: Any
    ) -> None:
        """AC4 regression: no settings row → today's prompt, byte-for-byte."""

        class _FrozenDate(date):
            @classmethod
            def today(cls) -> "_FrozenDate":
                return _FrozenDate(2026, 10, 25)  # Sunday of 2026-W43

        monkeypatch.setattr("coach_web.app.date", _FrozenDate)
        agent = _PromptProbeAgent()
        client = self._client_with(settings, agent, db_session_factory)

        await self._stream_once(client)

        expected = apply_temporal_anchor(DEFAULT_SYSTEM_PROMPT, _FrozenDate(2026, 10, 25))
        assert agent.system_prompt == expected
        assert REASSERT_CLAUSE not in agent.system_prompt

    async def test_settings_row_reaches_the_prompt_in_precedence_order(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, db_session_factory: Any
    ) -> None:
        """A persisted row injects the fenced block below the anchor, above digests."""

        class _FrozenDate(date):
            @classmethod
            def today(cls) -> "_FrozenDate":
                return _FrozenDate(2026, 10, 25)

        monkeypatch.setattr("coach_web.app.date", _FrozenDate)
        async with db_session_factory() as session:
            await save_objective_profile(
                session,
                ObjectiveProfile.model_validate(
                    {
                        "primary_goal": {
                            "objective_type": "outcome",
                            "title": "Podium at the national crit",
                            "target_date": "2027-07-10",
                        }
                    }
                ),
            )
            await save_agent_settings(
                session,
                athlete_id=DEFAULT_ATHLETE_ID,
                orientation="Be pragmatic; prioritise recovery on tired weeks.",
                verbosity="concise",
                tone="supportive",
                environment_preference=None,
                standing_preferences=None,
            )
        agent = _PromptProbeAgent()
        client = self._client_with(settings, agent, db_session_factory)

        await self._stream_once(client)

        prompt = agent.system_prompt
        assert "Today is 2026-10-25 (Sunday)." in prompt
        assert "non-authoritative" in prompt.lower()
        assert "| Be pragmatic; prioritise recovery on tired weeks." in prompt
        assert "Verbosity: concise" in prompt
        assert "Tone: supportive" in prompt
        # Precedence: anchor (core) → orientation block → prefs → digest → re-assert.
        assert prompt.index("Today is ") < prompt.index("OWNER ORIENTATION")
        assert prompt.index("(END)") < prompt.index("Primary outcome goal")
        assert prompt.index("Primary outcome goal") < prompt.index(REASSERT_CLAUSE)
        assert prompt.endswith(REASSERT_CLAUSE)

    async def test_settings_read_failure_fails_open_to_the_anchored_core(
        self, settings: Settings, monkeypatch: pytest.MonkeyPatch, db_session_factory: Any
    ) -> None:
        """A settings-store outage degrades like any unreadable store (cyber C6)."""

        class _FrozenDate(date):
            @classmethod
            def today(cls) -> "_FrozenDate":
                return _FrozenDate(2026, 10, 25)

        monkeypatch.setattr("coach_web.app.date", _FrozenDate)

        async def _failing_read(*args: Any, **kwargs: Any) -> None:
            raise SQLAlchemyError("settings store unavailable")

        monkeypatch.setattr("coach_web.app.get_agent_settings", _failing_read)
        agent = _PromptProbeAgent()
        client = self._client_with(settings, agent, db_session_factory)

        await self._stream_once(client)

        expected = apply_temporal_anchor(DEFAULT_SYSTEM_PROMPT, _FrozenDate(2026, 10, 25))
        assert agent.system_prompt == expected
        assert "OWNER ORIENTATION" not in agent.system_prompt
        assert REASSERT_CLAUSE not in agent.system_prompt

    async def test_corrupted_settings_row_fails_open_to_the_anchored_core(
        self,
        settings: Settings,
        monkeypatch: pytest.MonkeyPatch,
        migrated_db: Any,
        db_session_factory: Any,
    ) -> None:
        """A raw-SQL-corrupted enum row degrades to the anchored core."""

        class _FrozenDate(date):
            @classmethod
            def today(cls) -> "_FrozenDate":
                return _FrozenDate(2026, 10, 25)

        monkeypatch.setattr("coach_web.app.date", _FrozenDate)
        conn = sqlite3.connect(migrated_db)
        try:
            # CHECK-defeating schema tampering (the CHECKs block an honest
            # raw-SQL enum violation) — the degraded read path must hold.
            conn.execute("DROP TABLE agent_settings")
            conn.execute(
                "CREATE TABLE agent_settings ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "athlete_id INTEGER NOT NULL, "
                "orientation TEXT, "
                "verbosity TEXT, "
                "tone TEXT, "
                "updated_at TEXT NOT NULL)"
            )
            conn.execute(
                "INSERT INTO agent_settings (athlete_id, verbosity, updated_at) "
                "VALUES (1, 'shouty', 'u')"
            )
            conn.commit()
        finally:
            conn.close()
        agent = _PromptProbeAgent()
        client = self._client_with(settings, agent, db_session_factory)

        await self._stream_once(client)

        expected = apply_temporal_anchor(DEFAULT_SYSTEM_PROMPT, _FrozenDate(2026, 10, 25))
        assert agent.system_prompt == expected
        assert "OWNER ORIENTATION" not in agent.system_prompt


# ---------------------------------------------------------------------------
# Strict lifespan startup & cleanup boundary (#571 AC1–AC4)
# ---------------------------------------------------------------------------


class _StubStopResource:
    """Test stub recording a cleanup attempt, optionally raising a marker error."""

    def __init__(
        self,
        name: str,
        calls: list[str],
        *,
        start_failure: BaseException | None = None,
        stop_failure: BaseException | None = None,
    ) -> None:
        self._name = name
        self._calls = calls
        self._start_failure = start_failure
        self._stop_failure = stop_failure

    async def start(self) -> None:
        self._calls.append(f"{self._name}.start")
        if self._start_failure is not None:
            raise self._start_failure

    async def stop(self) -> None:
        self._calls.append(f"{self._name}.stop")
        if self._stop_failure is not None:
            raise self._stop_failure


class _StubEngine:
    """Test stub recording engine.dispose attempts."""

    def __init__(self, calls: list[str], *, failure: BaseException | None = None) -> None:
        self._calls = calls
        self._failure = failure

    async def dispose(self) -> None:
        self._calls.append("engine.dispose")
        if self._failure is not None:
            raise self._failure


class TestLifespanStartupAndCleanup:
    """Fail-closed initial startup, fixed redaction and cleanup boundary (#571)."""

    async def test_coordinator_start_failure_aborts_fixed_error_and_redacts_marker(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC2: snapshot startup failure is sanitized log/error-wise and cleaned."""
        marker = "SENSITIVE-SNAPSHOT-MARKER-571"
        calls: list[str] = []
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource(
            "snapshot", calls, start_failure=RuntimeError(f"BOOM {marker}")
        )
        app.state.retention_coordinator = _StubStopResource("retention", calls)
        app.state.db_engine = _StubEngine(calls)

        with caplog.at_level(logging.ERROR, logger="coach_web"):
            with pytest.raises(StartupDurabilityError) as excinfo:
                async with lifespan(app):
                    pass  # pragma: no cover - startup aborts before yield

        error = excinfo.value
        assert str(error) == STARTUP_DURABILITY_ERROR_MESSAGE
        assert error.__cause__ is None
        assert error.__context__ is None
        assert marker not in str(error)
        assert marker not in repr(error)
        formatted = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        assert marker not in formatted
        assert calls == ["snapshot.start", "retention.stop", "snapshot.stop", "engine.dispose"]
        blob = caplog.text
        assert "RuntimeError" in blob
        assert "startup_failed" in blob
        assert marker not in blob

    async def test_retention_start_failure_aborts_fixed_error_and_cleans_everything(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC3: a retention startup failure still runs every cleanup step."""
        calls: list[str] = []
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource("snapshot", calls)
        app.state.retention_coordinator = _StubStopResource(
            "retention", calls, start_failure=StartupDurabilityError()
        )
        app.state.db_engine = _StubEngine(calls)

        with caplog.at_level(logging.ERROR, logger="coach_web"):
            with pytest.raises(StartupDurabilityError) as excinfo:
                async with lifespan(app):
                    pass  # pragma: no cover - startup aborts before yield

        assert str(excinfo.value) == STARTUP_DURABILITY_ERROR_MESSAGE
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None
        assert calls == [
            "snapshot.start",
            "retention.start",
            "retention.stop",
            "snapshot.stop",
            "engine.dispose",
        ]

    async def test_retention_start_failure_unexpected_error_logs_class_only(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC2: an unexpected retention-start exception is class-only logged."""
        marker = "SENSITIVE-RETENTION-START-MARKER"
        calls: list[str] = []
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource("snapshot", calls)
        app.state.retention_coordinator = _StubStopResource(
            "retention", calls, start_failure=RuntimeError(f"BOOM {marker}")
        )
        app.state.db_engine = _StubEngine(calls)

        with caplog.at_level(logging.ERROR, logger="coach_web"):
            with pytest.raises(StartupDurabilityError):
                async with lifespan(app):
                    pass  # pragma: no cover - startup aborts before yield

        blob = caplog.text
        assert "RuntimeError" in blob
        assert "startup_failed" in blob
        assert marker not in blob

    async def test_yield_failure_cleans_everything_and_preserves_primary_error(self) -> None:
        """AC3: a body/yield error never displaces the cleanup boundary."""
        marker = "BODY-FAILURE-MARKER"
        calls: list[str] = []
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource("snapshot", calls)
        app.state.retention_coordinator = _StubStopResource("retention", calls)
        app.state.db_engine = _StubEngine(calls)

        with pytest.raises(RuntimeError, match=marker):
            async with lifespan(app):
                raise RuntimeError(marker)

        assert calls == [
            "snapshot.start",
            "retention.start",
            "retention.stop",
            "snapshot.stop",
            "engine.dispose",
        ]

    @pytest.mark.parametrize("failing", ["retention", "snapshot", "engine"])
    async def test_single_cleanup_failure_attempts_all_and_surfaces_afterwards(
        self, failing: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC3: every cleanup step runs; with no primary error the first surfaces."""
        marker = "CLEANUP-MARKER-571"
        calls: list[str] = []
        failure = RuntimeError(marker)
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource(
            "snapshot", calls, stop_failure=failure if failing == "snapshot" else None
        )
        app.state.retention_coordinator = _StubStopResource(
            "retention", calls, stop_failure=failure if failing == "retention" else None
        )
        app.state.db_engine = _StubEngine(calls, failure=failure if failing == "engine" else None)

        with caplog.at_level(logging.ERROR, logger="coach_web"):
            with pytest.raises(RuntimeError) as excinfo:
                async with lifespan(app):
                    pass

        assert excinfo.value is failure
        assert calls == [
            "snapshot.start",
            "retention.start",
            "retention.stop",
            "snapshot.stop",
            "engine.dispose",
        ]
        blob = caplog.text
        assert "cleanup_failed" in blob
        assert "RuntimeError" in blob
        assert marker not in blob

    async def test_simultaneous_cleanup_failures_attempt_all_and_surface_first(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC3: multiple cleanup failures still attempt every resource."""
        marker = "CLEANUP-MARKER-571"
        calls: list[str] = []
        first = RuntimeError(f"first {marker}")
        second = RuntimeError(f"second {marker}")
        third = RuntimeError(f"third {marker}")
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource("snapshot", calls, stop_failure=second)
        app.state.retention_coordinator = _StubStopResource("retention", calls, stop_failure=first)
        app.state.db_engine = _StubEngine(calls, failure=third)

        with caplog.at_level(logging.ERROR, logger="coach_web"):
            with pytest.raises(RuntimeError) as excinfo:
                async with lifespan(app):
                    pass

        assert excinfo.value is first
        assert calls == [
            "snapshot.start",
            "retention.start",
            "retention.stop",
            "snapshot.stop",
            "engine.dispose",
        ]
        blob = caplog.text
        assert blob.count("cleanup_failed") == 3
        assert marker not in blob

    async def test_primary_startup_error_wins_over_cleanup_failures(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """AC3: cleanup failures never replace a primary startup error."""
        marker = "PRIMARY-STARTUP-MARKER-571"
        cleanup_marker = "CLEANUP-MARKER-571"
        calls: list[str] = []
        app = create_app()
        app.state.snapshot_coordinator = _StubStopResource(
            "snapshot", calls, start_failure=RuntimeError(f"BOOM {marker}")
        )
        app.state.retention_coordinator = _StubStopResource(
            "retention", calls, stop_failure=RuntimeError(cleanup_marker)
        )
        app.state.db_engine = _StubEngine(calls, failure=RuntimeError(cleanup_marker))

        with caplog.at_level(logging.ERROR, logger="coach_web"):
            with pytest.raises(StartupDurabilityError) as excinfo:
                async with lifespan(app):
                    pass  # pragma: no cover - startup aborts before yield

        error = excinfo.value
        assert str(error) == STARTUP_DURABILITY_ERROR_MESSAGE
        assert error.__cause__ is None
        assert error.__context__ is None
        assert marker not in str(error)
        assert marker not in repr(error)
        assert cleanup_marker not in repr(error)
        formatted = "".join(traceback.format_exception(type(error), error, error.__traceback__))
        assert marker not in formatted
        assert cleanup_marker not in formatted
        assert calls == ["snapshot.start", "retention.stop", "snapshot.stop", "engine.dispose"]
        blob = caplog.text
        assert marker not in blob
        assert cleanup_marker not in blob
        assert "RuntimeError" in blob
