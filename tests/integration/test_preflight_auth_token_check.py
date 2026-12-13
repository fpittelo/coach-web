"""Regression tests for the lane bearer-token strength assertion (#467 C3/AC4).

``scripts/e2e-preflight.sh`` must reject an empty, placeholder or low-entropy
``COACH_MCP_AUTH_TOKEN`` on the qa/prod lanes (MADR-0034 F1 condition C3): an
empty token silently re-opens the unauthenticated intra-pod MCP endpoint that
F1 exists to close. The dev lane alone may stay empty (documented dev mode).

The validation logic lives in ``scripts/preflight_auth_token_check.py``
(extracted from the bash script so it can be fixture-tested, mirroring
``preflight_env_permissions_check.py``). These tests pin its contract: the
target lane file is validated, peer lane files are only used for the
lane-distinctness check, violations name the FILE and the reason (never the
token value), exit 1 on any violation, 0 otherwise, 2 on usage error.
"""

import importlib.util
import runpy
import secrets
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CHECKER_PATH = PROJECT_ROOT / "scripts" / "preflight_auth_token_check.py"


@pytest.fixture(scope="module")
def checker() -> ModuleType:
    """Load scripts/preflight_auth_token_check.py as a module."""
    assert CHECKER_PATH.is_file(), "scripts/preflight_auth_token_check.py must exist"
    spec = importlib.util.spec_from_file_location("preflight_auth_token_check", CHECKER_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_env_file(tmp_path: Path, name: str, token: str | None) -> Path:
    """Create a fixture lane env file carrying *token* (or no token line)."""
    lines = ["OPENROUTER_API_KEY=placeholder"]
    if token is not None:
        lines.append(f"COACH_MCP_AUTH_TOKEN={token}")
    path = tmp_path / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run_checker(*args: str | Path) -> subprocess.CompletedProcess[str]:
    """Run the checker CLI exactly as e2e-preflight.sh does."""
    return subprocess.run(
        [sys.executable, str(CHECKER_PATH), *(str(argument) for argument in args)],
        capture_output=True,
        text=True,
        check=False,
        cwd=PROJECT_ROOT,
    )


class TestDevLaneMayStayEmpty:
    """The dev lane is the only lane allowed to run unauthenticated (C3)."""

    def test_empty_token_passes_on_dev(self, checker: ModuleType, tmp_path: Path) -> None:
        """An empty dev token raises no violation (documented dev mode)."""
        path = make_env_file(tmp_path, ".env.dev", "")
        assert checker.collect_violations("dev", [path]) == []

    def test_missing_token_line_passes_on_dev(self, checker: ModuleType, tmp_path: Path) -> None:
        """A dev file without the variable at all is tolerated."""
        path = make_env_file(tmp_path, ".env.dev", None)
        assert checker.collect_violations("dev", [path]) == []


class TestProdLikeLanesFailClosed:
    """qa/prod require a non-empty, high-entropy token (C3)."""

    @pytest.mark.parametrize("lane", ["qa", "prod"])
    def test_empty_token_is_rejected(self, checker: ModuleType, tmp_path: Path, lane: str) -> None:
        """An empty token is a violation naming the file and the lane."""
        path = make_env_file(tmp_path, f".env.{lane}", "")
        violations = checker.collect_violations(lane, [path])
        assert len(violations) == 1
        assert str(path) in violations[0]
        assert lane in violations[0]

    @pytest.mark.parametrize("lane", ["qa", "prod"])
    def test_missing_token_line_is_rejected(
        self, checker: ModuleType, tmp_path: Path, lane: str
    ) -> None:
        """An absent token line is the same failure as an empty one."""
        path = make_env_file(tmp_path, f".env.{lane}", None)
        assert len(checker.collect_violations(lane, [path])) == 1

    @pytest.mark.parametrize(
        "placeholder",
        [
            "generate_with_openssl_rand_hex_32",
            "changeme",
            "your_api_key_here",
            "PASTE_TOKEN_HERE",
            "replace_me_with_a_real_token",
        ],
    )
    def test_known_placeholders_are_rejected(
        self, checker: ModuleType, tmp_path: Path, placeholder: str
    ) -> None:
        """Every documented placeholder is refused on a prod-like lane."""
        path = make_env_file(tmp_path, ".env.prod", placeholder)
        violations = checker.collect_violations("prod", [path])
        assert len(violations) == 1
        assert "placeholder" in violations[0]

    def test_short_token_is_rejected(self, checker: ModuleType, tmp_path: Path) -> None:
        """A token shorter than the 32-character floor is refused."""
        path = make_env_file(tmp_path, ".env.qa", "short-but-unique-token")
        violations = checker.collect_violations("qa", [path])
        assert len(violations) == 1
        assert "32" in violations[0]

    def test_low_entropy_token_is_rejected(self, checker: ModuleType, tmp_path: Path) -> None:
        """A long but single-character token is not high-entropy."""
        path = make_env_file(tmp_path, ".env.qa", "a" * 48)
        violations = checker.collect_violations("qa", [path])
        assert len(violations) == 1
        assert "distinct" in violations[0]

    def test_high_entropy_token_passes(self, checker: ModuleType, tmp_path: Path) -> None:
        """A generated openssl-style token passes on qa and prod."""
        token = secrets.token_hex(32)
        for lane in ("qa", "prod"):
            path = make_env_file(tmp_path, f".env.{lane}", token)
            assert checker.collect_violations(lane, [path]) == []

    def test_quoted_token_is_accepted(self, checker: ModuleType, tmp_path: Path) -> None:
        """A quoted value (as Compose env files allow) is unwrapped before checks."""
        path = make_env_file(tmp_path, ".env.qa", f'"{secrets.token_hex(32)}"')
        assert checker.collect_violations("qa", [path]) == []

    def test_violation_never_echoes_the_token(self, checker: ModuleType, tmp_path: Path) -> None:
        """No violation message may contain the token value (C5)."""
        path = make_env_file(tmp_path, ".env.qa", "a" * 48)
        violations = checker.collect_violations("qa", [path])
        assert all("a" * 48 not in violation for violation in violations)


class TestLaneDistinctness:
    """The same token must never be reused across lanes (C3)."""

    def test_shared_token_between_lanes_is_rejected(
        self, checker: ModuleType, tmp_path: Path
    ) -> None:
        """A qa token equal to the dev token is a violation naming the peer file."""
        token = secrets.token_hex(32)
        dev = make_env_file(tmp_path, ".env.dev", token)
        qa = make_env_file(tmp_path, ".env.qa", token)
        violations = checker.collect_violations("qa", [qa, dev])
        assert len(violations) == 1
        assert str(dev) in violations[0]
        assert token not in violations[0]

    def test_distinct_tokens_pass(self, checker: ModuleType, tmp_path: Path) -> None:
        """Distinct per-lane tokens raise no violation."""
        dev = make_env_file(tmp_path, ".env.dev", secrets.token_hex(32))
        qa = make_env_file(tmp_path, ".env.qa", secrets.token_hex(32))
        assert checker.collect_violations("qa", [qa, dev]) == []

    def test_empty_peer_token_is_not_a_conflict(self, checker: ModuleType, tmp_path: Path) -> None:
        """An empty dev token is not a lane-distinctness conflict."""
        dev = make_env_file(tmp_path, ".env.dev", "")
        qa = make_env_file(tmp_path, ".env.qa", secrets.token_hex(32))
        assert checker.collect_violations("qa", [qa, dev]) == []

    def test_target_repeated_among_peers_is_not_a_self_conflict(
        self, checker: ModuleType, tmp_path: Path
    ) -> None:
        """e2e-preflight.sh passes every existing lane file; the target can repeat."""
        qa = make_env_file(tmp_path, ".env.qa", secrets.token_hex(32))
        assert checker.collect_violations("qa", [qa, qa]) == []


class TestCliContract:
    """CLI behavior: lane + files in, stderr violations out, exit codes 0/1/2."""

    def test_cli_passes_on_a_strong_token(self, tmp_path: Path) -> None:
        """The CLI exits 0 with no output for a valid qa token."""
        result = run_checker("qa", make_env_file(tmp_path, ".env.qa", secrets.token_hex(32)))
        assert result.returncode == 0
        assert result.stderr == ""

    def test_cli_fails_on_an_empty_token(self, tmp_path: Path) -> None:
        """The CLI exits 1 and names the offending file on stderr."""
        path = make_env_file(tmp_path, ".env.prod", "")
        result = run_checker("prod", path)
        assert result.returncode == 1
        assert str(path) in result.stderr

    def test_cli_without_arguments_fails_closed(self) -> None:
        """The CLI without arguments returns 2 (usage error)."""
        result = run_checker()
        assert result.returncode == 2
        assert "usage" in result.stderr.lower()

    def test_cli_rejects_an_unknown_lane(self, tmp_path: Path) -> None:
        """An unknown lane is a usage error, never a silent pass."""
        result = run_checker("staging", make_env_file(tmp_path, ".env.staging", ""))
        assert result.returncode == 2
        assert "unknown lane" in result.stderr.lower()

    def test_cli_skips_a_missing_target_file(self, tmp_path: Path) -> None:
        """The caller owns the missing-file policy; a missing path is skipped."""
        result = run_checker("qa", tmp_path / ".env.qa")
        assert result.returncode == 0


class TestMainInProcess:
    """main() is exercised in-process so the module's own coverage is complete."""

    def test_main_returns_zero_when_clean(self, checker: ModuleType, tmp_path: Path) -> None:
        """main() returns 0 for a strong qa token."""
        path = make_env_file(tmp_path, ".env.qa", secrets.token_hex(32))
        assert checker.main(["qa", str(path)]) == 0

    def test_main_returns_one_on_violation(self, checker: ModuleType, tmp_path: Path) -> None:
        """main() returns 1 when the prod token is empty."""
        path = make_env_file(tmp_path, ".env.prod", "")
        assert checker.main(["prod", str(path)]) == 1

    def test_main_without_arguments_fails_closed(self, checker: ModuleType) -> None:
        """main() without arguments returns 2 (usage error)."""
        assert checker.main([]) == 2


class TestModuleEntrypoint:
    """The __main__ guard is exercised so the module reaches full coverage."""

    def test_module_entrypoint_exits_with_usage_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Running the module as __main__ with no args exits 2 (usage error)."""
        monkeypatch.setattr(sys, "argv", [str(CHECKER_PATH)])
        with pytest.raises(SystemExit) as excinfo:
            runpy.run_path(str(CHECKER_PATH), run_name="__main__")
        assert excinfo.value.code == 2
