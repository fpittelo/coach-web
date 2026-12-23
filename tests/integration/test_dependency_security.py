"""Dependency-security regression tests for the certifi trust store (#530).

Pins the certifi remediation floor for CVE-2026-144304 / GHSA-6q48-6c7w-9gw2
(the locked 2026.7.22 bundle shipped the revoked emSign ECC Root CA - G3):
the project declaration, the uv lock, the Docker build guard, and the two
effective TLS trust stores (httpx uses the certifi bundle; httpx2 uses the
system trust store, never the certifi bundle).
"""

import importlib.metadata
import re
import ssl
import tomllib
from pathlib import Path
from typing import Any, cast

import certifi
import httpx
import httpx2
import pytest
import truststore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
CERTIFI_FLOOR = (2026, 10, 19)
COMPROMISED_EM_SIGN_ROOT = "emSign ECC Root CA - G3"


def _version_tuple(version: str) -> tuple[int, ...]:
    """Return the numeric leading version components of *version*."""
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def _common_names(ctx: ssl.SSLContext) -> set[str]:
    """Return the common names of every CA certificate loaded in *ctx*."""
    names: set[str] = set()
    for cert in ctx.get_ca_certs():
        subject = cast(list[list[tuple[str, str]]], cert["subject"])
        for rdn in subject:
            for key, value in rdn:
                if key == "commonName":
                    names.add(value)
    return names


def _certifi_context() -> ssl.SSLContext:
    """Build the default trust store loaded from the certifi CA bundle."""
    return ssl.create_default_context(cafile=certifi.where())


def _certifi_der_certs() -> set[bytes]:
    """Return the DER-encoded CA certificates bundled in certifi."""
    return set(_certifi_context().get_ca_certs(binary_form=True))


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

    def test_dockerfile_builder_guards_certifi_floor(self) -> None:
        """The image build fails closed when the resolved certifi is below the floor."""
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
        builder = dockerfile.split("AS runtime", 1)[0]
        assert "certifi" in builder, "the builder must inspect the installed certifi"
        assert "2026.10.19" in builder, "the builder guard must name the fixed floor"
        assert "CVE-2026-144304" in builder, "the builder guard must cite the advisory"


class TestCertifiTrustStores:
    """The active certifi bundle and both HTTP clients' trust stores are fixed."""

    def test_installed_certifi_meets_floor(self) -> None:
        """The runtime environment's installed certifi satisfies the floor."""
        assert _version_tuple(importlib.metadata.version("certifi")) >= CERTIFI_FLOOR

    def test_certifi_bundle_excludes_the_revoked_emsign_root(self) -> None:
        """The compromised emSign ECC Root CA - G3 is absent from the bundle."""
        assert COMPROMISED_EM_SIGN_ROOT not in _common_names(_certifi_context())

    def test_httpx_default_trust_store_is_the_certifi_bundle(self) -> None:
        """httpx's default TLS trust store is exactly the certifi CA bundle."""
        ctx = httpx.create_ssl_context(trust_env=False)
        assert set(ctx.get_ca_certs(binary_form=True)) == _certifi_der_certs()
        assert COMPROMISED_EM_SIGN_ROOT not in _common_names(ctx)

    def test_httpx2_default_trust_store_uses_system_store_not_certifi(self) -> None:
        """httpx2 verifies against the system trust store, not the certifi bundle."""
        ctx = httpx2.create_ssl_context(trust_env=False)
        try:
            trusted = set(ctx.get_ca_certs(binary_form=True))
        except NotImplementedError:
            # truststore.SSLContext delegates verification to the OS system store.
            assert isinstance(ctx, truststore.SSLContext)
            return
        system = set(ssl.create_default_context().get_ca_certs(binary_form=True))
        assert trusted == system
        assert trusted != _certifi_der_certs()
