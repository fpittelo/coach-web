"""Save→next-reply integration for the admin orientation UI (#363, AC2).

The settings modal saves through ``PUT /api/admin/agent-settings``; the NEXT
coach reply must reflect the saved orientation. Proven at the stream boundary
through ``POST /api/agent/stream`` with a stubbed agent echoing its assembled
system prompt (the #362 probe pattern): the UI-shaped payload — the FULL
representation with JSON ``null`` for the "default (unset)" segmented options
— drives the assertions. The backend routes/seam are merged (#361/#362) and
frozen; these tests pin the UI-facing contract end to end, complementing the
static markup tests in :mod:`tests.test_static_assets`.
"""

import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any

from coach_web.agent import (
    DEFAULT_SYSTEM_PROMPT,
    ENVIRONMENT_DIRECTIVES,
    REASSERT_CLAUSE,
    STANDING_PREFERENCES_BLOCK_BEGIN,
    TONE_DIRECTIVES,
    VERBOSITY_DIRECTIVES,
    apply_temporal_anchor,
    sanitize_untrusted_text,
)
from coach_web.agent_settings import STANDING_PREFERENCES_MAX_CHARS
from coach_web.conversation_context import CROSS_THREAD_BRIEF_BEGIN
from tests.test_agent_settings_api import _probe_client, _streamed_text

STATIC_DIR = Path(__file__).resolve().parents[1] / "src" / "coach_web" / "static"


def _starter_standing_preferences() -> str:
    """Return the exact starter-habit preset shipped in ``static/app.js`` (#439)."""
    script = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    match = re.search(r'const STARTER_STANDING_PREFERENCES = "([^"]*)";', script)
    assert match is not None, "STARTER_STANDING_PREFERENCES must exist in app.js"
    return match.group(1)


def _ui_payload(**overrides: Any) -> dict[str, Any]:
    """Return the exact payload the settings modal builds (full representation)."""
    payload: dict[str, Any] = {
        "orientation": "Anchor recovery weeks after races.",
        "verbosity": "detailed",
        "tone": "supportive",
        "environment_preference": "indoor_first",
        "standing_preferences": "Zwift on weekdays; long outdoor ride on Sunday.",
    }
    payload.update(overrides)
    return payload


class TestSaveThenNextReply:
    """AC2: a saved orientation reaches the next reply through the UI path."""

    def test_saved_ui_payload_reaches_the_next_reply(self, migrated_db: Path) -> None:
        """Save → the next streamed reply carries orientation + pref directives."""
        with _probe_client() as client:
            put_response = client.put("/api/admin/agent-settings", json=_ui_payload())
            reply = _streamed_text(client)

        assert put_response.status_code == 200
        assert "| Anchor recovery weeks after races." in reply
        assert VERBOSITY_DIRECTIVES["detailed"] in reply
        assert TONE_DIRECTIVES["supportive"] in reply
        assert ENVIRONMENT_DIRECTIVES["indoor_first"] in reply
        assert STANDING_PREFERENCES_BLOCK_BEGIN in reply
        assert "| Zwift on weekdays; long outdoor ride on Sunday." in reply
        assert REASSERT_CLAUSE in reply

    def test_unset_standing_preferences_emit_no_block(self, migrated_db: Path) -> None:
        """The "no preference" selector + empty textarea ride as JSON null."""
        with _probe_client() as client:
            put_response = client.put(
                "/api/admin/agent-settings",
                json=_ui_payload(environment_preference=None, standing_preferences=None),
            )
            reply = _streamed_text(client)

        assert put_response.status_code == 200
        assert put_response.json()["environment_preference"] is None
        assert put_response.json()["standing_preferences"] is None
        assert STANDING_PREFERENCES_BLOCK_BEGIN not in reply
        for directive in ENVIRONMENT_DIRECTIVES.values():
            assert directive not in reply
        assert REASSERT_CLAUSE in reply

    def test_unset_preferences_emit_no_directives(self, migrated_db: Path) -> None:
        """The "default (unset)" segmented options ride as JSON null.

        A null verbosity/tone emits NO directive lines while the orientation
        block (and the re-assert clause) still applies — the API's null
        semantics that the UI affordance mirrors (MADR-0026).
        """
        with _probe_client() as client:
            put_response = client.put(
                "/api/admin/agent-settings",
                json=_ui_payload(verbosity=None, tone=None),
            )
            reply = _streamed_text(client)

        assert put_response.status_code == 200
        assert put_response.json()["verbosity"] is None
        assert put_response.json()["tone"] is None
        assert "| Anchor recovery weeks after races." in reply
        for directive in (*VERBOSITY_DIRECTIVES.values(), *TONE_DIRECTIVES.values()):
            assert directive not in reply
        assert REASSERT_CLAUSE in reply

    def test_reset_after_save_returns_the_reply_to_the_core_prompt(self, migrated_db: Path) -> None:
        """Reset (the confirm-gated DELETE) clears the orientation from the reply.

        The probe exchange between the two streams persists into a thread
        whose memory block (#350) would enter the second prompt — the
        conversation reset clears it so the second stream exercises the
        settings-free core assembly. Since #418 (MADR-0032 §2) the reset ALSO
        archives + summarizes that thread, so the new thread legitimately
        carries the fenced cross-session brief: the settings content is what
        the reset removes.
        """
        with _probe_client() as client:
            client.put("/api/admin/agent-settings", json=_ui_payload())
            with_save = _streamed_text(client)
            delete_response = client.delete("/api/admin/agent-settings")
            client.post("/api/conversation/reset")
            after_reset = _streamed_text(client)

        assert delete_response.status_code == 200
        assert "| Anchor recovery weeks after races." in with_save
        assert STANDING_PREFERENCES_BLOCK_BEGIN in with_save
        assert after_reset.startswith(apply_temporal_anchor(DEFAULT_SYSTEM_PROMPT, date.today()))
        assert "Anchor recovery weeks after races." not in after_reset
        assert "OWNER ORIENTATION" not in after_reset
        assert STANDING_PREFERENCES_BLOCK_BEGIN not in after_reset
        for directive in ENVIRONMENT_DIRECTIVES.values():
            assert directive not in after_reset
        assert CROSS_THREAD_BRIEF_BEGIN in after_reset
        assert after_reset.endswith(REASSERT_CLAUSE)


class TestStarterHabitPreset:
    """AC2: the starter-habit preset round-trips through the real save seam."""

    def test_preset_round_trips_unchanged_through_the_save_seam(self, migrated_db: Path) -> None:
        """PUT stores + echoes the exact preset; sanitize mutates nothing."""
        preset = _starter_standing_preferences()

        assert len(preset) < STANDING_PREFERENCES_MAX_CHARS
        assert sanitize_untrusted_text(preset, max_chars=STANDING_PREFERENCES_MAX_CHARS) == preset
        assert not any(unicodedata.category(ch) == "Cc" for ch in preset)

        with _probe_client() as client:
            put_response = client.put(
                "/api/admin/agent-settings",
                json=_ui_payload(standing_preferences=preset),
            )
            reply = _streamed_text(client)

        assert put_response.status_code == 200
        body = put_response.json()
        assert body["standing_preferences"] == preset
        assert body["environment_preference"] == "indoor_first"
        assert STANDING_PREFERENCES_BLOCK_BEGIN in reply
        assert f"| {preset}" in reply
        assert ENVIRONMENT_DIRECTIVES["indoor_first"] in reply

    def test_preset_delete_returns_the_core_prompt(self, migrated_db: Path) -> None:
        """DELETE (reset) leaves the reply byte-identical to the core defaults."""
        preset = _starter_standing_preferences()

        with _probe_client() as client:
            put_response = client.put(
                "/api/admin/agent-settings",
                json=_ui_payload(standing_preferences=preset),
            )
            delete_response = client.delete("/api/admin/agent-settings")
            client.post("/api/conversation/reset")
            reply = _streamed_text(client)

        assert put_response.status_code == 200
        assert delete_response.status_code == 200
        assert delete_response.json()["standing_preferences"] is None
        assert delete_response.json()["environment_preference"] is None
        assert reply.startswith(apply_temporal_anchor(DEFAULT_SYSTEM_PROMPT, date.today()))
        assert preset not in reply
        assert STANDING_PREFERENCES_BLOCK_BEGIN not in reply
        for directive in ENVIRONMENT_DIRECTIVES.values():
            assert directive not in reply
