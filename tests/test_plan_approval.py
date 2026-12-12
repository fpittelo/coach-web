"""Tests for coach_web.plan_approval — approval orchestration and HTTP endpoint.

Approving a plan proposal performs ONE side effect: it schedules the structured
workout on Intervals.icu through ``coach-mcp`` (MADR-0033 — the GitHub plan
storage coupling and its ``github-mcp`` commit step are retired). Every test is
hermetic: the MCP hub is replaced by an in-memory fake, so no network call is
ever made. The C1 structured approval log line (metadata only) is pinned here
together with a prose-absence regression.
"""

import json
import logging
import re
from typing import Any, get_args

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from coach_web.app import create_app
from coach_web.config import Settings
from coach_web.mcp_hub import MCPHubError
from coach_web.models import (
    ApprovalStepResult,
    PlanApprovalRequest,
    PlanApprovalResponse,
    PlanProposal,
)
from coach_web.plan_approval import (
    COACH_CREATE_EVENT_TOOL,
    approve_plan,
    build_event_arguments,
    build_workout_doc,
    resolve_plan_date,
)

APPROVAL_LOGGER = "coach_web.plan_approval"
"""The dedicated approval-log logger (C1)."""

# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class FakeHub:
    """In-memory stand-in for MCPClientHub recording every tool call."""

    def __init__(self, results: dict[str, str] | None = None) -> None:
        self._results = results or {}
        self.calls: list[tuple[str, dict[str, Any] | None]] = []
        self.entered = False
        self.exited = False

    async def execute_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        """Record the call and return the configured JSON payload."""
        self.calls.append((name, arguments))
        return self._results.get(name, "{}")

    async def __aenter__(self) -> "FakeHub":
        """Mark the hub as entered."""
        self.entered = True
        return self

    async def __aexit__(self, *args: Any) -> None:
        """Mark the hub as exited."""
        self.exited = True


class FailingHub(FakeHub):
    """Hub whose connection always fails."""

    async def __aenter__(self) -> "FailingHub":
        """Raise a hub error to exercise the endpoint failure path."""
        raise MCPHubError("no MCP server reachable")


def _plan(**overrides: Any) -> PlanProposal:
    """Build a valid plan proposal with optional overrides."""
    return PlanProposal.model_validate(_raw_plan(**overrides))


def _raw_plan(**overrides: Any) -> dict[str, Any]:
    """Build a raw plan payload, bypassing validation for negative tests."""
    payload: dict[str, Any] = {
        "title": "Threshold Builder",
        "week_id": "2026-W38",
        "summary": "Three by twelve minutes at threshold.",
        "rationale": "Raise FTP ahead of the build block.",
        "date": "2026-09-21",
        "steps": [
            {
                "label": "Warm-up",
                "duration_minutes": 15,
                "target_power_pct": 60,
                "target_power_watts": 150,
                "cadence_rpm": 90,
            },
            {
                "label": "Threshold",
                "duration_minutes": 36,
                "target_power_pct": 98,
                "target_power_watts": 245,
                "cadence_rpm": 88,
            },
        ],
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# Date resolution
# ---------------------------------------------------------------------------


class TestResolvePlanDate:
    """Workout date resolution from the proposal."""

    def test_explicit_date_wins(self) -> None:
        """An explicit date on the proposal is returned verbatim."""
        assert resolve_plan_date(_plan(date="2026-09-23")) == "2026-09-23"

    def test_derives_monday_from_iso_week(self) -> None:
        """Without an explicit date the Monday of the ISO week is used."""
        assert resolve_plan_date(_plan(date=None)) == "2026-09-14"


# ---------------------------------------------------------------------------
# Workout DSL
# ---------------------------------------------------------------------------


class TestBuildWorkoutDoc:
    """Intervals.icu workout DSL generation."""

    def test_renders_watts_cadence_and_duration(self) -> None:
        """Each step becomes a DSL line with duration, watts and cadence."""
        doc = build_workout_doc(_plan())

        assert doc.splitlines() == [
            "- Warm-up 15m 150w 90rpm",
            "- Threshold 36m 245w 88rpm",
        ]

    def test_falls_back_to_percentage_when_watts_absent(self) -> None:
        """A step without explicit watts uses its percentage target."""
        plan = _plan(steps=[{"label": "Endurance", "duration_minutes": 45, "target_power_pct": 70}])

        assert build_workout_doc(plan) == "- Endurance 45m 70%"

    def test_empty_steps_yield_empty_doc(self) -> None:
        """A plan without steps produces an empty DSL document."""
        assert build_workout_doc(_plan(steps=[])) == ""

    def test_step_without_target_omits_target_segment(self) -> None:
        """A step without any power target renders only its label and duration."""
        plan = _plan(steps=[{"label": "Free ride", "duration_minutes": 30}])

        assert build_workout_doc(plan) == "- Free ride 30m"


# ---------------------------------------------------------------------------
# Event arguments
# ---------------------------------------------------------------------------


class TestBuildEventArguments:
    """Intervals.icu event payload construction."""

    def test_maps_plan_to_event_arguments(self) -> None:
        """The plan maps to a structured Intervals.icu event payload."""
        args = build_event_arguments(_plan(), "2026-09-21")

        assert args["name"] == "Threshold Builder"
        assert args["type"] == "Ride"
        assert args["category"] == "WORKOUT"
        assert args["start_date_local"] == "2026-09-21T08:00:00"
        assert args["moving_time_seconds"] == 51 * 60
        assert args["description"] == "Three by twelve minutes at threshold."
        assert args["workout_doc"] == "- Warm-up 15m 150w 90rpm\n- Threshold 36m 245w 88rpm"

    def test_omits_workout_doc_when_no_steps(self) -> None:
        """A stepless plan omits the workout_doc key."""
        args = build_event_arguments(_plan(steps=[]), "2026-09-21")

        assert "workout_doc" not in args


# ---------------------------------------------------------------------------
# approve_plan orchestration
# ---------------------------------------------------------------------------


class TestApprovePlan:
    """Single-step approval orchestration (MADR-0033)."""

    async def test_successful_approval_schedules_the_event(self) -> None:
        """A healthy approval executes exactly one Intervals.icu scheduling call."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"id": "e1", "status": "created"})})

        response = await approve_plan(hub, _plan())

        assert response.status == "approved"
        assert response.plan_title == "Threshold Builder"
        assert response.week_id == "2026-W38"
        assert response.date == "2026-09-21"
        assert [step.step for step in response.steps] == ["intervals_event"]
        assert response.steps[0].success is True
        assert response.steps[0].detail == {"id": "e1", "status": "created"}

        assert len(hub.calls) == 1
        event_name, event_args = hub.calls[0]
        assert event_name == COACH_CREATE_EVENT_TOOL
        assert event_args is not None
        assert event_args["start_date_local"] == "2026-09-21T08:00:00"

    async def test_failed_event_write_reports_failed_status(self) -> None:
        """An upstream error degrades the single step and the overall status."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"error": "intervals down"})})

        response = await approve_plan(hub, _plan())

        assert response.status == "failed"
        assert response.steps[0].success is False
        assert response.steps[0].error == "intervals down"

    async def test_malformed_tool_response_is_a_failure(self) -> None:
        """A non-JSON tool response is reported as a failure, never a crash."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: "not-json"})

        response = await approve_plan(hub, _plan())

        assert response.status == "failed"
        assert response.steps[0].success is False
        assert response.steps[0].error is not None

    async def test_non_object_tool_response_is_a_failure(self) -> None:
        """A JSON array tool response is reported as a failure, never a crash."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: "[1, 2]"})

        response = await approve_plan(hub, _plan())

        assert response.status == "failed"
        assert response.steps[0].success is False
        assert response.steps[0].error == "Malformed tool response"


# ---------------------------------------------------------------------------
# C1 structured approval log line (MADR-0033 Appendix B)
# ---------------------------------------------------------------------------


class TestPlanApprovalLogLine:
    """C1: metadata-only structured log on every approval attempt.

    The line replaces the retired GitHub-commit attestation leg of B6: it
    carries the plan correlation id, the sanitized Intervals.icu event id, the
    outcome, a UTC ISO-8601 timestamp and a duration — and no plan prose
    (MADR-0034 C6 metadata-only posture).
    """

    @staticmethod
    def _messages(caplog: pytest.LogCaptureFixture) -> list[str]:
        """Return the messages emitted by the approval logger."""
        return [r.getMessage() for r in caplog.records if r.name == APPROVAL_LOGGER]

    async def test_approved_attempt_emits_the_metadata_fields(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Every C1 field is present on a successful attempt."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"id": "e1"})})

        with caplog.at_level(logging.INFO, logger=APPROVAL_LOGGER):
            await approve_plan(hub, _plan())

        messages = self._messages(caplog)
        assert len(messages) == 1
        line = messages[0]
        assert "event=plan_approval" in line
        # The flow persists no draft id → ISO week + resolved target date.
        assert "plan_draft_id=2026-W38:2026-09-21" in line
        assert "intervals_event_id=e1" in line
        assert "outcome=approved" in line
        assert re.search(r"timestamp=\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}", line)
        assert re.search(r"duration_ms=\d+\.\d+", line)

    async def test_failed_attempt_logs_without_an_event_id(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A failed attempt still emits the line, with a placeholder event id."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"error": "intervals down"})})

        with caplog.at_level(logging.INFO, logger=APPROVAL_LOGGER):
            await approve_plan(hub, _plan())

        messages = self._messages(caplog)
        assert len(messages) == 1
        assert "outcome=failed" in messages[0]
        assert "intervals_event_id=-" in messages[0]

    async def test_unsafe_event_id_is_never_logged(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An event id outside the structural safe shape is never logged."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"id": "e1 drop tables"})})

        with caplog.at_level(logging.INFO, logger=APPROVAL_LOGGER):
            await approve_plan(hub, _plan())

        line = self._messages(caplog)[0]
        assert "intervals_event_id=-" in line
        assert "drop tables" not in line

    async def test_log_line_carries_no_plan_prose(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Title, summary, rationale and step labels never reach the log."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"id": "e1"})})

        with caplog.at_level(logging.INFO, logger=APPROVAL_LOGGER):
            await approve_plan(hub, _plan())

        line = self._messages(caplog)[0]
        for prose in (
            "Threshold Builder",
            "Three by twelve minutes at threshold.",
            "Raise FTP ahead of the build block.",
            "Warm-up",
            "150w",
        ):
            assert prose not in line


# ---------------------------------------------------------------------------
# HTTP endpoint
# ---------------------------------------------------------------------------


class TestPlanApproveEndpoint:
    """POST /api/plan/approve contract."""

    def _client_with(self, settings: Settings, hub: FakeHub) -> TestClient:
        """Build a TestClient whose hub factory returns the supplied hub."""
        app = create_app(settings)
        app.state.hub_factory = lambda _settings: hub
        return TestClient(app)

    def test_approve_returns_structured_response(self, settings: Settings) -> None:
        """A valid approval returns the aggregated single-step outcome."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"id": "e1"})})
        client = self._client_with(settings, hub)

        response = client.post(
            "/api/plan/approve",
            json={"plan": _plan().model_dump()},
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "approved"
        assert payload["week_id"] == "2026-W38"
        assert len(payload["steps"]) == 1
        assert payload["steps"][0]["step"] == "intervals_event"
        assert hub.entered is True
        assert hub.exited is True

    def test_approve_executes_exactly_one_intervals_call(self, settings: Settings) -> None:
        """#442 AC2: one execute_tool call, zero GitHub calls."""
        hub = FakeHub({COACH_CREATE_EVENT_TOOL: json.dumps({"id": "e1"})})
        client = self._client_with(settings, hub)

        response = client.post(
            "/api/plan/approve",
            json={"plan": _plan().model_dump()},
        )

        assert response.status_code == 200
        assert [name for name, _ in hub.calls] == [COACH_CREATE_EVENT_TOOL]

    def test_refused_attempt_is_logged_as_refused(
        self,
        settings: Settings,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A hub-unreachable attempt answers 503 AND emits the C1 refusal line."""
        client = self._client_with(settings, FailingHub())

        with caplog.at_level(logging.INFO, logger=APPROVAL_LOGGER):
            response = client.post(
                "/api/plan/approve",
                json={"plan": _plan().model_dump()},
            )

        assert response.status_code == 503
        messages = [r.getMessage() for r in caplog.records if r.name == APPROVAL_LOGGER]
        assert len(messages) == 1
        assert "event=plan_approval" in messages[0]
        assert "outcome=refused" in messages[0]
        assert "intervals_event_id=-" in messages[0]

    def test_missing_plan_is_rejected(self, settings: Settings) -> None:
        """A payload without a plan is rejected with 422."""
        client = self._client_with(settings, FakeHub())

        response = client.post("/api/plan/approve", json={})

        assert response.status_code == 422

    def test_invalid_week_id_is_rejected(self, settings: Settings) -> None:
        """An invalid ISO week identifier is rejected with 422."""
        client = self._client_with(settings, FakeHub())

        response = client.post(
            "/api/plan/approve",
            json={"plan": _raw_plan(week_id="week-38")},
        )

        assert response.status_code == 422

    def test_invalid_date_is_rejected(self, settings: Settings) -> None:
        """A malformed explicit date is rejected with 422."""
        client = self._client_with(settings, FakeHub())

        response = client.post(
            "/api/plan/approve",
            json={"plan": _raw_plan(date="21-09-2026")},
        )

        assert response.status_code == 422

    def test_hub_connection_failure_returns_503(self, settings: Settings) -> None:
        """An unreachable MCP hub is surfaced as a 503."""
        client = self._client_with(settings, FailingHub())

        response = client.post(
            "/api/plan/approve",
            json={"plan": _plan().model_dump()},
        )

        assert response.status_code == 503
        assert "no MCP server reachable" in response.json()["detail"]

    def test_app_exposes_default_hub_factory(self, settings: Settings) -> None:
        """The application exposes the default hub factory on state."""
        app = create_app(settings)

        assert callable(app.state.hub_factory)


# ---------------------------------------------------------------------------
# Contract models
# ---------------------------------------------------------------------------


class TestPlanApprovalContract:
    """#442 contract pins (MADR-0033 decisions 2-3)."""

    def test_partial_stays_reserved_in_the_status_literal(self) -> None:
        """``partial`` remains in the Literal but the flow only emits two values."""
        statuses = set(get_args(PlanApprovalResponse.model_fields["status"].annotation))
        assert statuses == {"approved", "partial", "failed"}

    def test_approval_step_is_a_single_intervals_effect(self) -> None:
        """The retired github_commit step is gone from the step literal."""
        steps = set(get_args(ApprovalStepResult.model_fields["step"].annotation))
        assert steps == {"intervals_event"}


class TestPlanApprovalRequest:
    """PlanApprovalRequest schema validation."""

    def test_accepts_plan_payload(self) -> None:
        """A well-formed request wraps a validated plan proposal."""
        request = PlanApprovalRequest.model_validate({"plan": _plan().model_dump()})

        assert request.plan.title == "Threshold Builder"

    def test_rejects_missing_plan(self) -> None:
        """A request without a plan is rejected."""
        with pytest.raises(ValidationError):
            PlanApprovalRequest.model_validate({})
