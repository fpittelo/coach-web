"""Executable trust-store guard regression tests (#533).

CVE-2026-144304 / GHSA-6q48-6c7w-9gw2: certifi 2026.7.22 bundled the revoked
emSign ECC Root CA - G3. This suite pins the fail-closed ``coach_web.trust_guard``
behaviour: the version floor guard runs under ``python -O`` (no ``assert``),
the certifi bundle and the runtime system trust store are checked by exact DER
SHA-256 fingerprint, and httpx2's truststore context is type-checked without
pretending the type check is CA evidence.
"""

import importlib
import importlib.metadata
import os
import ssl
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import MagicMock

import httpx2
import pytest
import truststore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REVOKED_FIXTURE = PROJECT_ROOT / "tests" / "fixtures" / "revoked_emsign_g3.pem"
REVOKED_CERT_SHA256 = "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"
REVOKED_CERT_COMMON_NAME = "emSign ECC Root CA - G3"


def _trust_guard() -> ModuleType:
    """Import the guard lazily so a missing module fails one test at a time."""
    return importlib.import_module("coach_web.trust_guard")


def _run_guard_cli(*args: str) -> subprocess.CompletedProcess[str]:
    """Run ``python -O -m coach_web.trust_guard`` against the project sources."""
    env = os.environ.copy()
    source_path = str(PROJECT_ROOT / "src")
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = f"{source_path}{os.pathsep}{existing}" if existing else source_path
    env["PYTHONOPTIMIZE"] = "1"
    return subprocess.run(  # noqa: S603 - fixed argv, no user-controlled input
        [sys.executable, "-m", "coach_web.trust_guard", *args],
        cwd=PROJECT_ROOT,
        env=env,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )


def _parse_cli_fields(output: str) -> dict[str, str]:
    """Parse ``key=value`` lines printed by the guard CLI."""
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            fields[key.strip()] = value.strip()
    return fields


def _valid_metadata(version: str) -> str:
    """Return minimal certifi distribution METADATA for *version*."""
    return f"Metadata-Version: 2.1\nName: certifi\nVersion: {version}\n"


def _site_packages_with_metadata(tmp_path: Path, metadata: str | None) -> Path:
    """Create a fake site-packages with one certifi dist-info directory."""
    site_packages = tmp_path / "site-packages"
    dist_info = site_packages / "certifi-2026.11.20.dist-info"
    dist_info.mkdir(parents=True)
    if metadata is not None:
        (dist_info / "METADATA").write_text(metadata, encoding="utf-8")
    return site_packages


def _fake_context(certificates: object) -> MagicMock:
    """Return an ``ssl.SSLContext`` stand-in whose ``get_ca_certs`` returns data."""
    context = MagicMock(spec=ssl.SSLContext)
    context.get_ca_certs.return_value = certificates
    return context


def _raising_context(error: Exception) -> MagicMock:
    """Return an ``ssl.SSLContext`` stand-in whose ``get_ca_certs`` fails."""
    context = MagicMock(spec=ssl.SSLContext)
    context.get_ca_certs.side_effect = error
    return context


def _revoked_cert_der() -> bytes:
    """Return the DER bytes of the revoked emSign ECC Root CA - G3 fixture."""
    pem = REVOKED_FIXTURE.read_text(encoding="utf-8")
    return ssl.PEM_cert_to_DER_cert(pem)


class TestCertifiVersionGuardCli:
    """The version guard runs as an executable, non-assert CLI check."""

    @pytest.mark.parametrize("version", ["2026.11.20", "2026.10.19"])
    def test_accepts_versions_at_or_above_floor(self, tmp_path: Path, version: str) -> None:
        """Versions at or above the floor exit 0 and report the version."""
        site_packages = _site_packages_with_metadata(tmp_path, _valid_metadata(version))
        result = _run_guard_cli("version", "--site-packages", str(site_packages))
        assert result.returncode == 0, result.stderr
        fields = _parse_cli_fields(result.stdout)
        assert fields.get("certifi_version") == version

    @pytest.mark.parametrize("version", ["2026.7.22", "2026.10.18"])
    def test_rejects_below_floor_versions(self, tmp_path: Path, version: str) -> None:
        """Any certifi version below the floor fails closed with a clear error."""
        site_packages = _site_packages_with_metadata(tmp_path, _valid_metadata(version))
        result = _run_guard_cli("version", "--site-packages", str(site_packages))
        assert result.returncode != 0
        assert "trust-guard:" in result.stderr

    def test_rejects_missing_distribution(self, tmp_path: Path) -> None:
        """A site-packages without a certifi distribution fails closed."""
        site_packages = tmp_path / "site-packages"
        site_packages.mkdir()
        result = _run_guard_cli("version", "--site-packages", str(site_packages))
        assert result.returncode != 0
        assert "trust-guard:" in result.stderr

    def test_rejects_missing_metadata_file(self, tmp_path: Path) -> None:
        """A certifi dist-info without METADATA fails closed."""
        site_packages = _site_packages_with_metadata(tmp_path, None)
        result = _run_guard_cli("version", "--site-packages", str(site_packages))
        assert result.returncode != 0
        assert "trust-guard:" in result.stderr

    @pytest.mark.parametrize(
        "metadata",
        [
            pytest.param("Metadata-Version: 2.1\nName: certifi\n\n", id="missing-version"),
            pytest.param(
                "Metadata-Version: 2.1\nName: certifi\nVersion: not-a-version\n",
                id="malformed-version",
            ),
        ],
    )
    def test_rejects_missing_or_malformed_version_metadata(
        self, tmp_path: Path, metadata: str
    ) -> None:
        """METADATA without a parseable Version fails closed."""
        site_packages = _site_packages_with_metadata(tmp_path, metadata)
        result = _run_guard_cli("version", "--site-packages", str(site_packages))
        assert result.returncode != 0
        assert "trust-guard:" in result.stderr


class TestGuardFailClosedBehavior:
    """Unit-level fail-closed checks for the guard primitives."""

    def test_parse_version_accepts_three_part_versions(self) -> None:
        """The pinned floor and parse_version agree on three-part versions."""
        guard = _trust_guard()
        assert guard.CERTIFI_FLOOR == (2026, 10, 19)
        assert guard.CERTIFI_FLOOR_TEXT == "2026.10.19"
        assert guard.parse_version("2026.10.19") == (2026, 10, 19)
        assert guard.parse_version("2026.11.20") == (2026, 11, 20)

    @pytest.mark.parametrize(
        "version",
        ["", "not-a-version", "2026.10", "2026.10.19.1", "2026.10.x"],
    )
    def test_parse_version_rejects_malformed_versions(self, version: str) -> None:
        """parse_version fails closed instead of guessing a value."""
        guard = _trust_guard()
        with pytest.raises(guard.TrustGuardError):
            guard.parse_version(version)

    def test_enumerate_der_certificates_returns_der_bytes(self) -> None:
        """A valid context yields its non-empty DER certificates."""
        guard = _trust_guard()
        certificates = [b"first-certificate-der", b"second-certificate-der"]
        context = _fake_context(certificates)
        assert guard.enumerate_der_certificates(context, "test store") == certificates

    def test_enumerate_der_certificates_rejects_empty_ca_list(self) -> None:
        """An empty CA list is not evidence of a clean trust store."""
        guard = _trust_guard()
        context = _fake_context([])
        with pytest.raises(guard.TrustGuardError):
            guard.enumerate_der_certificates(context, "test store")

    @pytest.mark.parametrize(
        "certificates",
        [
            pytest.param([b"cert-der", "not-bytes"], id="mixed-non-bytes"),
            pytest.param([b""], id="empty-der"),
            pytest.param(["only-strings"], id="non-bytes-only"),
        ],
    )
    def test_enumerate_der_certificates_rejects_non_bytes_or_empty(
        self, certificates: list[object]
    ) -> None:
        """Every entry must be non-empty bytes or the guard fails closed."""
        guard = _trust_guard()
        context = _fake_context(certificates)
        with pytest.raises(guard.TrustGuardError):
            guard.enumerate_der_certificates(context, "test store")

    def test_enumerate_der_certificates_wraps_enumeration_errors(self) -> None:
        """An exception from get_ca_certs is surfaced as TrustGuardError."""
        guard = _trust_guard()
        context = _raising_context(OSError("cannot read CA store"))
        with pytest.raises(guard.TrustGuardError):
            guard.enumerate_der_certificates(context, "test store")

    @pytest.mark.parametrize("context", [object(), None, "not-a-context"])
    def test_enumerate_der_certificates_rejects_unexpected_context_type(
        self, context: object
    ) -> None:
        """Anything that is not an ssl.SSLContext is rejected."""
        guard = _trust_guard()
        with pytest.raises(guard.TrustGuardError):
            guard.enumerate_der_certificates(context, "test store")

    def test_revoked_fixture_matches_pinned_sha256(self) -> None:
        """The fixture's DER SHA-256 matches the revoked emSign root pin."""
        guard = _trust_guard()
        der = _revoked_cert_der()
        assert guard.REVOKED_CERT_SHA256 == REVOKED_CERT_SHA256
        assert guard.REVOKED_CERT_COMMON_NAME == REVOKED_CERT_COMMON_NAME
        assert guard.fingerprint_der(der) == REVOKED_CERT_SHA256

    def test_assert_revoked_fingerprint_absent_rejects_revoked_certificate(self) -> None:
        """The revoked emSign fixture fingerprint is rejected."""
        guard = _trust_guard()
        with pytest.raises(guard.TrustGuardError):
            guard.assert_revoked_fingerprint_absent([_revoked_cert_der()], "test bundle")

    def test_assert_revoked_fingerprint_absent_accepts_clean_certificates(self) -> None:
        """A non-empty certificate list without the revoked fingerprint passes."""
        guard = _trust_guard()
        result = guard.assert_revoked_fingerprint_absent([b"unrelated-certificate"], "test bundle")
        assert result is None

    def test_assert_revoked_fingerprint_absent_rejects_empty_list(self) -> None:
        """An empty certificate list cannot attest trust-store cleanliness."""
        guard = _trust_guard()
        with pytest.raises(guard.TrustGuardError):
            guard.assert_revoked_fingerprint_absent([], "test bundle")


class TestTrustStoreProbes:
    """The certifi bundle, system store, and httpx2 context probes."""

    def test_verify_certifi_bundle_rejects_bundle_with_revoked_certificate(
        self, tmp_path: Path
    ) -> None:
        """A CA bundle containing the revoked fixture fails closed."""
        guard = _trust_guard()
        bundle = tmp_path / "affected-bundle.pem"
        bundle.write_text(REVOKED_FIXTURE.read_text(encoding="utf-8"), encoding="utf-8")
        with pytest.raises(guard.TrustGuardError):
            guard.verify_certifi_bundle(bundle)

    def test_verify_certifi_bundle_accepts_installed_bundle(self) -> None:
        """The installed fixed certifi bundle yields a positive CA count."""
        guard = _trust_guard()
        count = guard.verify_certifi_bundle()
        assert isinstance(count, int)
        assert count > 0

    def test_verify_system_trust_store_reports_clean_store(self) -> None:
        """The runtime system store is non-empty and excludes the revoked root."""
        guard = _trust_guard()
        count = guard.verify_system_trust_store()
        assert isinstance(count, int)
        assert count > 0
        certificates = guard.enumerate_der_certificates(
            guard.system_trust_context(), "system trust store"
        )
        fingerprints = {guard.fingerprint_der(cert) for cert in certificates}
        assert REVOKED_CERT_SHA256 not in fingerprints

    def test_verify_httpx2_context_accepts_real_httpx2_context(self) -> None:
        """httpx2's default trust context yields positive system-store evidence."""
        guard = _trust_guard()
        context = httpx2.create_ssl_context(trust_env=False)
        assert isinstance(context, ssl.SSLContext)
        result = guard.verify_httpx2_context(context)
        assert isinstance(result, int)
        assert result > 0
        assert result == guard.verify_system_trust_store()

    def test_verify_httpx2_context_default_uses_httpx2_context(self) -> None:
        """The probe defaults to constructing httpx2's trust context."""
        guard = _trust_guard()
        result = guard.verify_httpx2_context()
        assert isinstance(result, int)
        assert result > 0

    @pytest.mark.parametrize("context", [object(), "not-a-context"])
    def test_verify_httpx2_context_rejects_unexpected_objects(self, context: object) -> None:
        """Any object that is not a trust context fails closed."""
        guard = _trust_guard()
        with pytest.raises(guard.TrustGuardError):
            guard.verify_httpx2_context(context)

    def test_verify_httpx2_context_rejects_empty_ssl_context(self) -> None:
        """An empty plain ssl.SSLContext has no CA-set evidence and fails closed."""
        guard = _trust_guard()
        empty_context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        with pytest.raises(guard.TrustGuardError):
            guard.verify_httpx2_context(empty_context)

    def test_verify_httpx2_context_accepts_plain_system_ssl_context(self) -> None:
        """A plain ssl.SSLContext matching the system store yields DER evidence."""
        guard = _trust_guard()
        result = guard.verify_httpx2_context(guard.system_trust_context())
        assert isinstance(result, int)
        assert result > 0
        assert result == guard.verify_system_trust_store()

    def test_verify_httpx2_context_rejects_wrong_clean_store(self, tmp_path: Path) -> None:
        """A different clean CA set is rejected by the equivalence check."""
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

    def test_verify_httpx2_context_rejects_enumeration_error(self) -> None:
        """An ssl.SSLContext whose CA enumeration fails is rejected."""
        guard = _trust_guard()
        context = _raising_context(OSError("cannot read CA store"))
        with pytest.raises(guard.TrustGuardError):
            guard.verify_httpx2_context(context)

    def test_verify_httpx2_context_rejects_truststore_enumeration_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The truststore branch enumerates the OS store and fails closed on error."""
        guard = _trust_guard()
        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        monkeypatch.setattr(
            guard,
            "system_trust_context",
            lambda: _raising_context(OSError("cannot read CA store")),
        )
        with pytest.raises(guard.TrustGuardError):
            guard.verify_httpx2_context(context)

    def test_probe_cli_reports_clean_trust_stores(self) -> None:
        """The probe CLI prints non-empty counts and absence flags."""
        result = _run_guard_cli("probe")
        assert result.returncode == 0, result.stderr
        fields = _parse_cli_fields(result.stdout)
        assert fields["certifi_version"] == importlib.metadata.version("certifi")
        assert int(fields["certifi_ca_count"]) > 0
        assert int(fields["system_ca_count"]) > 0
        assert fields["certifi_revoked_sha256_absent"] == "true"
        assert fields["system_revoked_sha256_absent"] == "true"
        assert int(fields["httpx2_ca_count"]) > 0
