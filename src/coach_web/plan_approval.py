"""Plan approval orchestration for Coach Web.

Approving a plan proposal performs exactly ONE side effect (MADR-0033): it
schedules the structured workout on Intervals.icu through ``coach-mcp``
(``intervals_create_event``). The former Markdown commit to a training
repository is retired with the second tool server.

Every attempt emits one dedicated structured approval log line (MADR-0033
Appendix B, condition C1) — metadata only, never plan prose.
"""

import json
import logging
import re
import time
from datetime import UTC, date, datetime
from typing import Any, Literal, Protocol

from coach_web.models import (
    ApprovalStepResult,
    PlanApprovalResponse,
    PlanProposal,
    WorkoutStep,
)

logger = logging.getLogger(__name__)

COACH_CREATE_EVENT_TOOL = "coach-mcp__intervals_create_event"
"""Namespaced coach-mcp tool that schedules an Intervals.icu event."""

EVENT_START_TIME = "08:00:00"
"""Local start time assigned to a scheduled workout."""

ApprovalStep = Literal["intervals_event"]
"""Identifier of an approval side effect."""

ApprovalOutcome = Literal["approved", "failed", "refused"]
"""Emitted approval outcomes (``partial`` is reserved, never emitted)."""

PLAN_APPROVAL_EVENT = "plan_approval"
"""Value of the ``event=`` field on the structured approval log line (C1)."""

_EVENT_ID_LOG_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
"""Structural event-id shape safe to log (mirrors ``agent._safe_event_id_for_log``)."""


class ToolExecutor(Protocol):
    """Structural contract for the MCP hub used during approval."""

    async def execute_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        """Execute a tool and return its JSON string payload."""
        ...


def resolve_plan_date(plan: PlanProposal) -> str:
    """Return the scheduled date, defaulting to the ISO week's Monday."""
    if plan.date:
        return plan.date
    year, week = plan.week_id.split("-W")
    return date.fromisocalendar(int(year), int(week), 1).isoformat()


def build_workout_doc(plan: PlanProposal) -> str:
    """Render the plan steps as an Intervals.icu workout DSL document."""
    lines: list[str] = []
    for step in plan.steps:
        segments = [f"- {step.label} {_format_duration(step.duration_minutes)}"]
        target = _format_dsl_target(step)
        if target:
            segments.append(target)
        if step.cadence_rpm is not None:
            segments.append(f"{step.cadence_rpm}rpm")
        lines.append(" ".join(segments))
    return "\n".join(lines)


def build_event_arguments(plan: PlanProposal, target_date: str) -> dict[str, Any]:
    """Build the ``intervals_create_event`` argument payload for a plan."""
    arguments: dict[str, Any] = {
        "name": plan.title,
        "type": "Ride",
        "category": "WORKOUT",
        "start_date_local": f"{target_date}T{EVENT_START_TIME}",
        "description": plan.summary,
        "moving_time_seconds": int(round(_total_minutes(plan) * 60)),
    }
    workout_doc = build_workout_doc(plan)
    if workout_doc:
        arguments["workout_doc"] = workout_doc
    return arguments


def _approval_correlation_id(plan: PlanProposal, target_date: str) -> str:
    """Return the C1 correlation id when the flow persists no draft row.

    The single-plan approval flow writes no ``plan_drafts`` row (that store
    belongs to ``POST /api/week/approve``), so the stable correlation id is
    the ISO week identifier plus the resolved target date.
    """
    return f"{plan.week_id}:{target_date}"


def _safe_event_id_for_log(event_id: str | None) -> str | None:
    """Return *event_id* only when it matches the structural safe shape."""
    if event_id is None or _EVENT_ID_LOG_PATTERN.fullmatch(event_id) is None:
        return None
    return event_id


def log_plan_approval(
    plan: PlanProposal,
    target_date: str,
    *,
    intervals_event_id: str | None,
    outcome: ApprovalOutcome,
    duration_ms: float,
) -> None:
    """Emit the C1 metadata-only structured approval log line.

    One line per approval attempt (approved, failed or refused) carrying the
    correlation id, the sanitized Intervals.icu event id, the outcome, a UTC
    ISO-8601 timestamp and the duration. Plan prose, summaries, rationales,
    workout text, raw arguments and secrets are never logged (MADR-0034 C6).
    """
    logger.info(
        "plan approval event=%s plan_draft_id=%s intervals_event_id=%s outcome=%s "
        "timestamp=%s duration_ms=%.1f",
        PLAN_APPROVAL_EVENT,
        _approval_correlation_id(plan, target_date),
        _safe_event_id_for_log(intervals_event_id) or "-",
        outcome,
        datetime.now(UTC).isoformat(),
        duration_ms,
    )


async def approve_plan(
    hub: ToolExecutor,
    plan: PlanProposal,
) -> PlanApprovalResponse:
    """Execute the scheduling side effect and report its outcome."""
    started = time.monotonic()
    target_date = resolve_plan_date(plan)

    event_raw = await hub.execute_tool(
        COACH_CREATE_EVENT_TOOL,
        build_event_arguments(plan, target_date),
    )
    step = _step_result("intervals_event", event_raw)
    steps = [step]
    # ``partial`` stays reserved in the response Literal (MADR-0033) but the
    # single-step flow can only emit these two outcomes.
    outcome: Literal["approved", "failed"] = "approved" if step.success else "failed"

    event_id = step.detail.get("id") if step.success else None
    log_plan_approval(
        plan,
        target_date,
        intervals_event_id=event_id if isinstance(event_id, str) else None,
        outcome=outcome,
        duration_ms=(time.monotonic() - started) * 1000,
    )

    return PlanApprovalResponse(
        status=outcome,
        plan_title=plan.title,
        week_id=plan.week_id,
        date=target_date,
        steps=steps,
    )


def _step_result(step: ApprovalStep, raw: str) -> ApprovalStepResult:
    """Convert a raw tool response into a structured step outcome."""
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return ApprovalStepResult(step=step, success=False, error="Malformed tool response")
    if not isinstance(parsed, dict):
        return ApprovalStepResult(step=step, success=False, error="Malformed tool response")

    error = parsed.get("error")
    if error:
        return ApprovalStepResult(step=step, success=False, error=str(error))
    return ApprovalStepResult(step=step, success=True, detail=parsed)


def _total_minutes(plan: PlanProposal) -> float:
    """Return the summed duration of every plan step in minutes."""
    return sum(step.duration_minutes for step in plan.steps)


def _format_duration(minutes: float) -> str:
    """Format a duration in minutes using the compact ``15m`` notation."""
    return f"{minutes:g}m"


def _format_dsl_target(step: WorkoutStep) -> str:
    """Format a step's power target for the Intervals.icu workout DSL."""
    if step.target_power_watts is not None:
        return f"{step.target_power_watts}w"
    if step.target_power_pct is not None:
        return f"{step.target_power_pct:g}%"
    return ""
