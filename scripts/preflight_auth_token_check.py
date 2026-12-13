#!/usr/bin/env python3
"""Lane bearer-token strength assertion for scripts/e2e-preflight.sh (#467 C3).

MADR-0034 F1 condition C3 requires the qa, local-prod and Cloud Run prod lanes
to carry a **non-empty, high-entropy, lane-distinct** ``COACH_MCP_AUTH_TOKEN``;
the dev lane alone may stay empty (documented unauthenticated dev mode). An
empty token leaves the ``coach-mcp`` endpoint — which serves the three direct
calendar writes — open to every pod-local process, i.e. exactly the exposure
F1 closes.

This check reads the token from the lane env file directly (never from argv)
and prints only the FILE plus the reason: no token material ever reaches the
terminal, a log or a CI annotation (condition C5).

Usage:
    preflight_auth_token_check.py <lane> <env-file> [peer-env-file ...]

``<env-file>`` is the lane under validation. Peer files are consulted only for
the lane-distinctness rule (a token reused across lanes would let one leaked
file replay on another lane). Non-existent paths are skipped: the caller
(``scripts/e2e-preflight.sh``) already fails fast on a missing lane env file.

Exit codes: 0 clean, 1 violation(s), 2 usage error.
"""

import sys
from collections.abc import Sequence
from pathlib import Path

TOKEN_VARIABLE = "COACH_MCP_AUTH_TOKEN"  # noqa: S105 - variable NAME, not a secret value

REQUIRED_LANES = frozenset({"qa", "prod"})
"""Lanes that must carry a strong token; ``dev`` may stay empty (C3)."""

MIN_LENGTH = 32
"""Character floor for a high-entropy token (an ``openssl rand -hex 32`` value is 64)."""

MIN_DISTINCT_CHARS = 8
"""Distinct-character floor — rejects long-but-degenerate values such as ``aaaa…``."""

PLACEHOLDER_MARKERS = (
    "generate_with_",
    "your_",
    "paste_",
    "replace_",
    "changeme",
    "change_me",
    "placeholder",
)
"""Known placeholder prefixes/substrings shipped in the tracked templates (C5)."""

USAGE = f"usage: {Path(__file__).name} <lane> <env-file> [peer-env-file ...]"


def read_token(env_file: Path) -> str:
    """Return the ``COACH_MCP_AUTH_TOKEN`` value from *env_file* (``""`` when absent).

    The parser is intentionally minimal (first matching ``KEY=value`` line,
    optional surrounding quotes stripped): the lane files are written by hand
    from the tracked templates, and a full dotenv implementation would add a
    dependency for no security gain.
    """
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return ""
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, _, value = stripped.partition("=")
        if key.strip() != TOKEN_VARIABLE:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    return ""


def _strength_violation(lane: str, env_file: Path, token: str) -> str | None:
    """Return the strength violation for a required lane, or ``None`` when clean."""
    if not token:
        return (
            f"{env_file}: {TOKEN_VARIABLE} is empty — lane '{lane}' requires a non-empty "
            "token (generate one with openssl rand -hex 32; MADR-0034 F1 C3)"
        )
    lowered = token.lower()
    if any(marker in lowered for marker in PLACEHOLDER_MARKERS):
        return (
            f"{env_file}: {TOKEN_VARIABLE} is still a known placeholder — lane '{lane}' "
            "requires a real value (openssl rand -hex 32; MADR-0034 F1 C3)"
        )
    if len(token) < MIN_LENGTH:
        return (
            f"{env_file}: {TOKEN_VARIABLE} is {len(token)} characters, below the "
            f"{MIN_LENGTH}-character floor for lane '{lane}' (MADR-0034 F1 C3)"
        )
    if len(set(token)) < MIN_DISTINCT_CHARS:
        return (
            f"{env_file}: {TOKEN_VARIABLE} has {len(set(token))} distinct characters, below "
            f"the {MIN_DISTINCT_CHARS} required for a high-entropy lane '{lane}' token "
            "(MADR-0034 F1 C3)"
        )
    return None


def collect_violations(lane: str, env_files: Sequence[Path]) -> list[str]:
    """Return one violation message per problem found for *lane*.

    ``env_files[0]`` is the lane under validation; the remaining paths are peer
    lane files used only for the distinctness rule.
    """
    if not env_files:
        return []
    target = env_files[0]
    if not target.is_file():
        # The caller (scripts/e2e-preflight.sh) owns the missing-file policy.
        return []
    token = read_token(target)
    violations: list[str] = []
    if lane in REQUIRED_LANES:
        violation = _strength_violation(lane, target, token)
        if violation is not None:
            violations.append(violation)
    if token:
        for peer in env_files[1:]:
            # The caller may pass the target among the peers (it does: the
            # permission gate already collects every existing lane file); a
            # file can never conflict with itself.
            if peer.resolve() == target.resolve():
                continue
            if read_token(peer) == token:
                violations.append(
                    f"{target}: {TOKEN_VARIABLE} is not lane-distinct — it equals the token "
                    f"in {peer} (per-lane values only; MADR-0034 F1 C3)"
                )
    return violations


def main(argv: Sequence[str] | None = None) -> int:
    """Validate the lane token; return 1 on violations, 0 when clean, 2 on usage error."""
    arguments = sys.argv[1:] if argv is None else list(argv)
    if len(arguments) < 2:
        print(USAGE, file=sys.stderr)
        return 2
    lane, *paths = arguments
    if lane not in {"dev", "qa", "prod"}:
        print(f"unknown lane '{lane}' (expected dev|qa|prod)", file=sys.stderr)
        return 2
    violations = collect_violations(lane, [Path(path) for path in paths])
    for violation in violations:
        print(violation, file=sys.stderr)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(main())
