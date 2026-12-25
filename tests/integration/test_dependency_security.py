"""Dependency-security regression tests for the certifi trust store (#530, #533).

Pins the certifi remediation floor for CVE-2026-144304 / GHSA-6q48-6c7w-9gw2
(the locked 2026.7.22 bundle shipped the revoked emSign ECC Root CA - G3):
the project declaration, the uv lock, the Docker build guard, and the two
effective TLS trust stores (httpx uses the certifi bundle; httpx2 uses the
system trust store, never the certifi bundle).
"""

import importlib
import importlib.metadata
import re
import ssl
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock

import certifi
import httpx
import httpx2
import pytest
import truststore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CERTIFI_FLOOR = (2026, 10, 19)
REVOKED_CERT_SHA256 = "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"


def _trust_guard() -> ModuleType:
    """Import the trust guard lazily so a missing module fails one test at a time."""
    return importlib.import_module("coach_web.trust_guard")


def _version_tuple(version: str) -> tuple[int, ...]:
    """Return the numeric leading version components of *version*."""
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def _certifi_certificates() -> list[bytes]:
    """Return the DER-encoded CA certificates bundled in certifi."""
    context = ssl.create_default_context(cafile=certifi.where())
    return context.get_ca_certs(binary_form=True)


def _fingerprints(certificates: list[bytes]) -> set[str]:
    """Return the SHA-256 fingerprints of *certificates* via the guard."""
    guard = _trust_guard()
    return {guard.fingerprint_der(certificate) for certificate in certificates}


def _index_of_line(lines: list[str], needle: str) -> int:
    """Return the index of the first Dockerfile line containing *needle*."""
    matches = [index for index, line in enumerate(lines) if needle in line]
    assert matches, f"Dockerfile must contain {needle!r}"
    return matches[0]


class TestCertifiDeclaration:
    """The certifi floor is enforced in the project, lock, and image build."""

    @pytest.fixture(scope="class")
    def pyproject(self) -> dict[str, Any]:
        """Return the parsed pyproject.toml mapping."""
        data = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        assert isinstance(data, dict)
        return data

    def test_pyproject_declares_certifi_floor(self, pyproject: dict[str, Any]) -> None:
        """certifi is a direct runtime dependency with a >= 2026.10.19 floor."""
        dependencies = pyproject["project"]["dependencies"]
        certifi_deps = [dep for dep in dependencies if re.match(r"^certifi(?=[<>=!~]|$)", dep)]
        assert certifi_deps, "certifi must be a direct runtime dependency (#530)"
        match = re.fullmatch(r"certifi>=(\d{4}\.\d+\.\d+)", certifi_deps[0])
        assert match is not None, f"unexpected certifi requirement: {certifi_deps[0]!r}"
        assert _version_tuple(match.group(1)) >= CERTIFI_FLOOR

    def test_uv_lock_resolves_certifi_at_or_above_floor(self) -> None:
        """The lock resolves certifi >= 2026.10.19 and records the direct edge."""
        lock = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text(encoding="utf-8"))
        certifi_packages = [pkg for pkg in lock["package"] if pkg.get("name") == "certifi"]
        assert len(certifi_packages) == 1, "uv.lock must contain exactly one certifi entry"
        assert _version_tuple(certifi_packages[0]["version"]) >= CERTIFI_FLOOR
        coach_web = next(pkg for pkg in lock["package"] if pkg.get("name") == "coach-web")
        requires = coach_web["metadata"]["requires-dist"]
        certifi_requires = [req for req in requires if req.get("name") == "certifi"]
        assert certifi_requires, "uv.lock metadata must record the direct certifi edge"
        assert certifi_requires[0].get("specifier") == ">=2026.10.19"

    def test_dockerfile_builder_runs_trust_guard(self) -> None:
        """The builder runs the non-assert trust guard against installed wheels."""
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        builder = dockerfile.split("AS runtime", 1)[0]
        assert (
            "coach_web.trust_guard version --site-packages /install/wheels" in builder
        ), "the builder must run the trust guard version check on /install/wheels"

    def test_dockerfile_runtime_runs_trust_guard_after_install_and_before_user(self) -> None:
        """The runtime checks version and probes trust stores as the last build check."""
        runtime = (
            (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8").split("AS runtime", 1)[1]
        )
        lines = runtime.splitlines()
        copy_indexes = [
            index
            for index, line in enumerate(lines)
            if line.startswith("COPY --from=builder") and "/app/site-packages" in line
        ]
        assert copy_indexes, "runtime must COPY the installed site-packages from the builder"
        user_indexes = [
            index for index, line in enumerate(lines) if line.strip() == "USER coach-web:coach-web"
        ]
        assert user_indexes, "runtime must drop privileges to the coach-web user"
        version_index = _index_of_line(
            lines, "coach_web.trust_guard version --site-packages /app/site-packages"
        )
        probe_index = _index_of_line(
            lines, "coach_web.trust_guard probe --site-packages /app/site-packages"
        )
        assert copy_indexes[0] < version_index < user_indexes[0]
        assert copy_indexes[0] < probe_index < user_indexes[0]


class TestCertifiTrustStores:
    """The active certifi bundle and both HTTP clients' trust stores are fixed."""

    def test_installed_certifi_meets_floor(self) -> None:
        """The runtime environment's installed certifi satisfies the floor."""
        assert _version_tuple(importlib.metadata.version("certifi")) >= CERTIFI_FLOOR

    def test_certifi_bundle_excludes_the_revoked_emsign_root(self) -> None:
        """The compromised emSign ECC Root CA - G3 fingerprint is absent from the bundle."""
        guard = _trust_guard()
        count = guard.verify_certifi_bundle()
        assert isinstance(count, int)
        assert count > 0
        fingerprints = _fingerprints(_certifi_certificates())
        assert REVOKED_CERT_SHA256 not in fingerprints

    def test_httpx_default_trust_store_is_the_certifi_bundle(self) -> None:
        """httpx's default TLS trust store fingerprints equal the certifi CA bundle."""
        context = httpx.create_ssl_context(trust_env=False)
        certificates = context.get_ca_certs(binary_form=True)
        assert certificates
        fingerprints = _fingerprints(certificates)
        assert fingerprints == _fingerprints(_certifi_certificates())
        assert REVOKED_CERT_SHA256 not in fingerprints

    def test_httpx2_default_trust_store_uses_system_store_not_certifi(self) -> None:
        """httpx2 uses the truststore system store, never the certifi bundle."""
        guard = _trust_guard()
        context = httpx2.create_ssl_context(trust_env=False)
        assert isinstance(context, ssl.SSLContext)
        system_certificates = guard.enumerate_der_certificates(
            guard.system_trust_context(), "system trust store"
        )
        system_fingerprints = _fingerprints(system_certificates)
        assert system_fingerprints
        assert REVOKED_CERT_SHA256 not in system_fingerprints
        assert system_fingerprints != _fingerprints(_certifi_certificates())
        result = guard.verify_httpx2_context(context)
        assert isinstance(result, int)
        assert result == len(system_certificates)
        if not isinstance(context, truststore.SSLContext):
            effective_certificates = guard.enumerate_der_certificates(context, "httpx2 trust store")
            assert _fingerprints(effective_certificates) == system_fingerprints

    def test_httpx2_trust_context_equivalence_rejects_wrong_clean_store(
        self, tmp_path: Path
    ) -> None:
        """A non-empty clean CA set unequal to the system store fails equivalence."""
        guard = _trust_guard()
        system_certificates = guard.enumerate_der_certificates(
            guard.system_trust_context(), "system trust store"
        )
        assert len(system_certificates) > 1
        bundle = tmp_path / "single-system-ca.pem"
        bundle.write_text(ssl.DER_cert_to_PEM_cert(system_certificates[0]), encoding="utf-8")
        wrong_context = ssl.create_default_context(cafile=str(bundle))
        with pytest.raises(guard.TrustGuardError):
            guard.verify_httpx2_context(wrong_context)

    def test_httpx2_trust_context_enumeration_failure_is_fail_closed(self) -> None:
        """A context whose enumeration fails raises TrustGuardError."""
        guard = _trust_guard()
        context = MagicMock(spec=ssl.SSLContext)
        context.get_ca_certs.side_effect = OSError("cannot read CA store")
        with pytest.raises(guard.TrustGuardError):
            guard.verify_httpx2_context(context)
