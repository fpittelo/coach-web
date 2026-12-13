"""Intervals.icu workout DSL rendering.

Surviving formatter extracted from the retired single-workout approval path
(#468). The weekly plan batch (#469) reuses the exact formatting without
retaining the legacy approval flow.
"""

from coach_web.models import PlanProposal, WorkoutStep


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
