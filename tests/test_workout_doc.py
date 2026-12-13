"""Tests for coach_web.workout_doc — Intervals.icu workout DSL formatting.

The formatter survived the #468 retirement of the single-workout approval
path so the weekly batch (#469) can reuse the exact explicit-watt rendering.
"""

from typing import Any

from coach_web.models import PlanProposal
from coach_web.workout_doc import build_workout_doc


def _plan(**overrides: Any) -> PlanProposal:
    """Build a valid plan proposal with optional overrides."""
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
    return PlanProposal.model_validate(payload)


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
