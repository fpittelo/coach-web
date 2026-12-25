"""Trust-store and certifi floor guards for the container image (#533).

Shared implementation for the Docker builder/runtime guards and the built-image
trust probe. Every validation is explicit and fail-closed: no ``assert`` is
used, because Python strips assertions under ``PYTHONOPTIMIZE=1``.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import os
import re
import ssl
import sys
from collections.abc import Sequence
from pathlib import Path

CERTIFI_FLOOR = (2026, 10, 19)
CERTIFI_FLOOR_TEXT = "2026.10.19"
REVOKED_CERT_SHA256 = "86a1ecba089c4a8d3bbe2734c612ba341d813e043cf9e8a862cd5c57a36bbe6b"
REVOKED_CERT_COMMON_NAME = "emSign ECC Root CA - G3"

SYSTEM_CA_CANDIDATES = (
    "/etc/ssl/cert.pem",
    "/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
    "/etc/pki/tls/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/etc/ssl/ca-bundle.pem",
)

_VERSION_RE = re.compile(r"^(\d{4})\.(\d{1,2})\.(\d{1,2})$")


class TrustGuardError(RuntimeError):
    """Raised when a trust guard fails closed."""


def parse_version(text: str) -> tuple[int, int, int]:
    """Parse a strict certifi ``YYYY.M.D`` version string."""
    match = _VERSION_RE.fullmatch(text.strip())
    if match is None:
        raise TrustGuardError(f"malformed certifi version metadata: {text!r}")
    year, month, day = (int(part) for part in match.groups())
    if not (1 <= month <= 12 and 1 <= day <= 31):
        raise TrustGuardError(f"malformed certifi version metadata: {text!r}")
    return year, month, day


def _dist_name(dist: importlib.metadata.Distribution) -> str | None:
    try:
        name = dist.metadata.get("Name")
    except Exception:  # noqa: BLE001 - malformed metadata must fail closed
        return None
    return name.strip().lower() if isinstance(name, str) else None


def _metadata_version(dist: importlib.metadata.Distribution) -> str | None:
    try:
        metadata = dist.metadata
    except Exception as exc:  # noqa: BLE001 - malformed metadata must fail closed
        raise TrustGuardError(f"unreadable certifi distribution metadata: {exc}") from exc
    value = metadata.get("Version")
    return value.strip() if isinstance(value, str) and value.strip() else None


def _find_site_packages_distributions(
    site_packages: Path,
) -> list[importlib.metadata.Distribution]:
    try:
        entries = list(site_packages.iterdir())
    except OSError as exc:
        raise TrustGuardError(
            f"cannot read site-packages directory {site_packages}: {exc}"
        ) from exc
    try:
        distributions = list(importlib.metadata.distributions(path=[str(site_packages)]))
    except Exception as exc:  # noqa: BLE001 - enumeration failure must fail closed
        raise TrustGuardError(f"cannot enumerate distributions in {site_packages}: {exc}") from exc
    candidates = [dist for dist in distributions if _dist_name(dist) == "certifi"]
    if not candidates and any(
        entry.name.startswith("certifi-") and entry.name.endswith((".dist-info", ".egg-info"))
        for entry in entries
    ):
        raise TrustGuardError("certifi distribution metadata is malformed")
    return candidates


def find_certifi_version(site_packages: Path | None = None) -> str:
    """Return the installed certifi version, optionally from *site_packages*."""
    if site_packages is None:
        try:
            candidates = [importlib.metadata.distribution("certifi")]
        except importlib.metadata.PackageNotFoundError as exc:
            raise TrustGuardError("certifi distribution metadata is missing") from exc
        except Exception as exc:  # noqa: BLE001 - malformed metadata must fail closed
            raise TrustGuardError(f"unreadable certifi distribution metadata: {exc}") from exc
    else:
        if not site_packages.is_dir():
            raise TrustGuardError(f"site-packages directory not found: {site_packages}")
        candidates = _find_site_packages_distributions(site_packages)
    if len(candidates) != 1:
        location = str(site_packages) if site_packages is not None else "current interpreter"
        raise TrustGuardError(
            f"expected exactly one certifi distribution in {location}, found {len(candidates)}"
        )
    version = _metadata_version(candidates[0])
    if version is None:
        raise TrustGuardError("certifi distribution metadata is missing Version")
    return version


def guard_certifi_version(site_packages: Path | None = None) -> str:
    """Fail closed unless the installed certifi meets the CVE-2026-144304 floor."""
    version = find_certifi_version(site_packages)
    parsed = parse_version(version)
    if parsed < CERTIFI_FLOOR:
        raise TrustGuardError(
            f"certifi {version} is below the CVE-2026-144304 floor {CERTIFI_FLOOR_TEXT}"
        )
    return version


def fingerprint_der(der: bytes) -> str:
    """Return the lowercase SHA-256 hex digest of a binary DER certificate."""
    return hashlib.sha256(der).hexdigest()


def enumerate_der_certificates(context: object, label: str) -> list[bytes]:
    """Enumerate non-empty binary DER CA certificates from an SSL context."""
    if not isinstance(context, ssl.SSLContext):
        raise TrustGuardError(f"{label}: unexpected SSLContext type {type(context).__name__}")
    try:
        certificates = context.get_ca_certs(binary_form=True)
    except Exception as exc:  # noqa: BLE001 - enumeration failure must fail closed
        raise TrustGuardError(f"{label}: CA enumeration failed: {exc}") from exc
    if not isinstance(certificates, list) or not certificates:
        raise TrustGuardError(f"{label}: CA set is empty")
    if not all(isinstance(cert, bytes) and cert for cert in certificates):
        raise TrustGuardError(f"{label}: CA enumeration returned a non-DER value")
    return certificates


def assert_revoked_fingerprint_absent(certificates: list[bytes], label: str) -> None:
    """Reject the revoked emSign G3 certificate by exact binary DER SHA-256."""
    if not certificates:
        raise TrustGuardError(f"{label}: CA set is empty")
    fingerprints = {fingerprint_der(cert) for cert in certificates}
    if REVOKED_CERT_SHA256 in fingerprints:
        raise TrustGuardError(
            f"{label}: revoked {REVOKED_CERT_COMMON_NAME} "
            f"(DER SHA-256 {REVOKED_CERT_SHA256}) is present"
        )


def system_trust_context() -> ssl.SSLContext:
    """Return a context enumerating the system trust store truststore uses."""
    try:
        context = ssl.create_default_context()
        certificates = context.get_ca_certs(binary_form=True)
    except Exception as exc:  # noqa: BLE001 - enumeration failure must fail closed
        raise TrustGuardError(f"system trust store: CA enumeration failed: {exc}") from exc
    if certificates:
        return context
    for candidate in SYSTEM_CA_CANDIDATES:
        if not os.path.isfile(candidate):
            continue
        try:
            candidate_context = ssl.create_default_context(cafile=candidate)
            candidate_certificates = candidate_context.get_ca_certs(binary_form=True)
        except Exception as exc:  # noqa: BLE001 - enumeration failure must fail closed
            raise TrustGuardError(
                f"system trust store ({candidate}): CA enumeration failed: {exc}"
            ) from exc
        if candidate_certificates:
            return candidate_context
    return context


def _certifi_bundle_path() -> Path:
    try:
        import certifi
    except ImportError as exc:
        raise TrustGuardError("certifi is not installed") from exc
    path = Path(certifi.where())
    if not path.is_file():
        raise TrustGuardError(f"certifi bundle not found: {path}")
    return path


def verify_certifi_bundle(cafile: Path | None = None) -> int:
    """Verify the installed certifi bundle and return its CA certificate count."""
    bundle = cafile if cafile is not None else _certifi_bundle_path()
    if not bundle.is_file():
        raise TrustGuardError(f"certifi bundle not found: {bundle}")
    try:
        context = ssl.create_default_context(cafile=str(bundle))
    except Exception as exc:  # noqa: BLE001 - malformed bundle must fail closed
        raise TrustGuardError(f"certifi bundle could not be loaded: {exc}") from exc
    certificates = enumerate_der_certificates(context, "certifi bundle")
    assert_revoked_fingerprint_absent(certificates, "certifi bundle")
    return len(certificates)


def verify_system_trust_store(context: ssl.SSLContext | None = None) -> int:
    """Verify the runtime system trust store and return its CA certificate count."""
    store_context = system_trust_context() if context is None else context
    certificates = enumerate_der_certificates(store_context, "system trust store")
    assert_revoked_fingerprint_absent(certificates, "system trust store")
    return len(certificates)


def verify_httpx2_context(context: object | None = None) -> int:
    """Verify the effective httpx2 trust store and return its CA count.

    Newer httpx2/httpcore2 on Linux returns a plain ssl.SSLContext loaded from
    the system store; older versions return a truststore.SSLContext whose type
    is not CA-set evidence by itself. Enumerate the OS store for the truststore
    branch, and require a plain context's DER fingerprint set to equal the
    verified system trust store; empty sets, enumeration errors, and mismatch
    all fail closed.
    """
    if context is None:
        try:
            import httpx2
        except ImportError as exc:
            raise TrustGuardError("httpx2 is not installed") from exc
        try:
            context = httpx2.create_ssl_context(trust_env=False)
        except Exception as exc:  # noqa: BLE001 - unexpected error must fail closed
            raise TrustGuardError(f"httpx2 trust context creation failed: {exc}") from exc
    try:
        import truststore
    except ImportError as exc:
        raise TrustGuardError("truststore is not installed") from exc
    if isinstance(context, truststore.SSLContext):
        store_certificates = enumerate_der_certificates(
            system_trust_context(), "httpx2 trust store"
        )
        assert_revoked_fingerprint_absent(store_certificates, "httpx2 trust store")
        return len(store_certificates)
    if not isinstance(context, ssl.SSLContext):
        raise TrustGuardError(
            f"httpx2 trust store: unexpected context type {type(context).__name__}"
        )
    certificates = enumerate_der_certificates(context, "httpx2 trust store")
    assert_revoked_fingerprint_absent(certificates, "httpx2 trust store")
    store_certificates = enumerate_der_certificates(system_trust_context(), "system trust store")
    assert_revoked_fingerprint_absent(store_certificates, "system trust store")
    if {fingerprint_der(cert) for cert in certificates} != {
        fingerprint_der(cert) for cert in store_certificates
    }:
        raise TrustGuardError(
            "httpx2 trust store: effective CA set does not match the system trust store"
        )
    return len(certificates)


def run_probe(site_packages: Path | None = None) -> dict[str, object]:
    """Run all trust guards and return the redacted evidence fields."""
    version = guard_certifi_version(site_packages)
    certifi_count = verify_certifi_bundle()
    system_count = verify_system_trust_store()
    httpx2_count = verify_httpx2_context()
    return {
        "certifi_version": version,
        "certifi_ca_count": certifi_count,
        "system_ca_count": system_count,
        "httpx2_ca_count": httpx2_count,
        "certifi_revoked_sha256_absent": True,
        "system_revoked_sha256_absent": True,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m coach_web.trust_guard")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for name in ("version", "probe"):
        command = subparsers.add_parser(name)
        command.add_argument("--site-packages", type=Path, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "version":
            version = guard_certifi_version(args.site_packages)
            print(f"certifi_version={version}")
        else:
            for key, value in run_probe(args.site_packages).items():
                rendered = str(value).lower() if isinstance(value, bool) else str(value)
                print(f"{key}={rendered}")
    except TrustGuardError as exc:
        print(f"trust-guard: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
