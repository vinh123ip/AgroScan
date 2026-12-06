"""Cryptographic signing and verification for AgroScan lot decisions (US23, 3.4.5.8, 3.5.5.4).

Uses external per-reviewer RSA-2048 keys and self-signed X.509 test certificates
(RSA-PSS / SHA-256) aligned with Database Design v1.2 (``agroscan.lot_decisions``
and ``check_decision_verification``). Private keys are kept in local workstation
files outside PostgreSQL and are never shared across reviewers.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
from typing import Optional

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID

TEST_CERTIFICATE_LABEL = "Test certificate — demonstration only"
SIGNING_ALGORITHM = "RSA-PSS/SHA-256"
VISUAL_LIMITATION_STATEMENT = (
    "Visual exterior inspection only. This document reflects surface visual "
    "assessment of sampled boxes and does not certify internal, chemical, "
    "residue, or microbiological food safety."
)


@dataclass(frozen=True)
class ReviewerKeyBundle:
    """External per-reviewer test key and X.509 certificate (never stored in DB)."""

    username: str
    private_key_pem: bytes
    certificate_der: bytes
    fingerprint_sha256: str
    valid_from: datetime
    valid_until: datetime
    subject_cn: str
    is_test_certificate: bool = True
    key_file_path: Optional[Path] = None


@dataclass(frozen=True)
class SignatureVerificationResult:
    """Result of verifying a signed lot manifest against an X.509 certificate."""

    valid: bool
    algorithm: str = SIGNING_ALGORITHM
    fingerprint_sha256: str = ""
    manifest_sha256: str = ""
    signature_sha256: str = ""
    subject_cn: str = ""
    is_test_certificate: bool = True
    valid_from: Optional[datetime] = None
    valid_until: Optional[datetime] = None
    error: str = ""


def compute_sha256_bytes(data: bytes) -> str:
    """Return the lowercase 64-character hex SHA-256 digest of ``data``."""
    return hashlib.sha256(data).hexdigest()


def compute_file_sha256(path: Path | str) -> str:
    """Return the lowercase 64-character hex SHA-256 digest of a file on disk."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def default_keystore_dir() -> Path:
    """Return the external local keystore directory outside the repository and DB."""
    override = os.environ.get("AGROSCAN_KEYSTORE_DIR", "").strip()
    if override:
        return Path(override)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        return Path(local_app) / "AgroScan" / "reviewer_keys"
    return Path.home() / ".agroscan" / "reviewer_keys"


def _safe_username(username: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.-]+", "_", (username or "reviewer").strip().lower())
    return cleaned or "reviewer"


def generate_test_reviewer_identity(
    username: str,
    *,
    valid_days: int = 365,
    expired: bool = False,
) -> ReviewerKeyBundle:
    """Generate an individual RSA-2048 keypair and self-signed test X.509 cert."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        raise ValueError("Reviewer username is required to generate a test certificate.")

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    now_utc = datetime.now(timezone.utc)
    if expired:
        not_before = now_utc - timedelta(days=30)
        not_after = now_utc - timedelta(days=1)
    else:
        not_before = now_utc - timedelta(minutes=5)
        not_after = now_utc + timedelta(days=max(1, valid_days))

    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.ORGANIZATION_NAME, "AgroScan Capstone C2SE.07"),
            x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME, TEST_CERTIFICATE_LABEL),
            x509.NameAttribute(NameOID.COMMON_NAME, clean_user),
        ]
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(not_before)
        .not_valid_after(not_after)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(private_key, hashes.SHA256())
    )
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    cert_der = cert.public_bytes(serialization.Encoding.DER)
    fingerprint = compute_sha256_bytes(cert_der)
    return ReviewerKeyBundle(
        username=clean_user,
        private_key_pem=private_pem,
        certificate_der=cert_der,
        fingerprint_sha256=fingerprint,
        valid_from=not_before,
        valid_until=not_after,
        subject_cn=clean_user,
        is_test_certificate=True,
        key_file_path=None,
    )


def ensure_local_reviewer_identity(
    username: str,
    *,
    key_dir: Optional[Path] = None,
) -> ReviewerKeyBundle:
    """Load or create an individual external PEM key + DER cert for ``username``."""
    clean_user = (username or "").strip().lower()
    if not clean_user:
        raise ValueError("Reviewer username is required.")

    directory = Path(key_dir) if key_dir is not None else default_keystore_dir()
    directory.mkdir(parents=True, exist_ok=True)
    slug = _safe_username(clean_user)
    key_path = directory / f"{slug}_test_key.pem"
    cert_path = directory / f"{slug}_test_cert.der"

    if key_path.is_file() and cert_path.is_file():
        private_pem = key_path.read_bytes()
        cert_der = cert_path.read_bytes()
        try:
            cert = x509.load_der_x509_certificate(cert_der)
            valid_from = cert.not_valid_before_utc
            valid_until = cert.not_valid_after_utc
            if valid_from <= datetime.now(timezone.utc) <= valid_until:
                cn_attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
                subject_cn = str(cn_attrs[0].value) if cn_attrs else clean_user
                ou_attrs = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
                is_test = any("demonstration" in str(a.value).lower() for a in ou_attrs)
                return ReviewerKeyBundle(
                    username=clean_user,
                    private_key_pem=private_pem,
                    certificate_der=cert_der,
                    fingerprint_sha256=compute_sha256_bytes(cert_der),
                    valid_from=valid_from,
                    valid_until=valid_until,
                    subject_cn=subject_cn,
                    is_test_certificate=is_test or True,
                    key_file_path=key_path,
                )
        except Exception:
            pass

    bundle = generate_test_reviewer_identity(clean_user)
    key_path.write_bytes(bundle.private_key_pem)
    cert_path.write_bytes(bundle.certificate_der)
    return ReviewerKeyBundle(
        username=bundle.username,
        private_key_pem=bundle.private_key_pem,
        certificate_der=bundle.certificate_der,
        fingerprint_sha256=bundle.fingerprint_sha256,
        valid_from=bundle.valid_from,
        valid_until=bundle.valid_until,
        subject_cn=bundle.subject_cn,
        is_test_certificate=bundle.is_test_certificate,
        key_file_path=key_path,
    )


def sign_manifest_rsa_pss(manifest_bytes: bytes, private_key_pem: bytes) -> bytes:
    """Sign canonical UTF-8 ``manifest_bytes`` with RSA-PSS / SHA-256."""
    if not manifest_bytes:
        raise ValueError("Manifest bytes cannot be empty.")
    try:
        private_key = serialization.load_pem_private_key(private_key_pem, password=None)
    except Exception as exc:
        raise ValueError(f"Invalid reviewer private key: {exc}") from exc
    if not isinstance(private_key, rsa.RSAPrivateKey):
        raise ValueError("Reviewer key must be an RSA private key.")
    return private_key.sign(
        manifest_bytes,
        padding.PSS(
            mgf=padding.MGF1(hashes.SHA256()),
            salt_length=padding.PSS.MAX_LENGTH,
        ),
        hashes.SHA256(),
    )


def verify_signed_decision(
    manifest_bytes: bytes,
    signature: bytes,
    certificate_der: bytes,
    *,
    expected_fingerprint: Optional[str] = None,
    check_time: Optional[datetime] = None,
) -> SignatureVerificationResult:
    """Cryptographically verify an RSA-PSS/SHA-256 lot decision signature."""
    manifest_sha = compute_sha256_bytes(manifest_bytes) if manifest_bytes else ""
    sig_sha = compute_sha256_bytes(signature) if signature else ""
    cert_fp = compute_sha256_bytes(certificate_der) if certificate_der else ""

    if not manifest_bytes or not signature or not certificate_der:
        return SignatureVerificationResult(
            valid=False,
            fingerprint_sha256=cert_fp,
            manifest_sha256=manifest_sha,
            signature_sha256=sig_sha,
            error="Missing manifest, signature, or certificate bytes.",
        )

    try:
        cert = x509.load_der_x509_certificate(certificate_der)
    except Exception as exc:
        return SignatureVerificationResult(
            valid=False,
            fingerprint_sha256=cert_fp,
            manifest_sha256=manifest_sha,
            signature_sha256=sig_sha,
            error=f"Malformed X.509 certificate: {exc}",
        )

    cn_attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    subject_cn = str(cn_attrs[0].value) if cn_attrs else ""
    ou_attrs = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATIONAL_UNIT_NAME)
    is_test = any("demonstration" in str(a.value).lower() for a in ou_attrs) or True
    valid_from = cert.not_valid_before_utc
    valid_until = cert.not_valid_after_utc

    if expected_fingerprint and cert_fp != expected_fingerprint.strip().lower():
        return SignatureVerificationResult(
            valid=False,
            fingerprint_sha256=cert_fp,
            manifest_sha256=manifest_sha,
            signature_sha256=sig_sha,
            subject_cn=subject_cn,
            is_test_certificate=is_test,
            valid_from=valid_from,
            valid_until=valid_until,
            error="Certificate fingerprint does not match the enrolled reviewer binding.",
        )

    at_time = check_time or datetime.now(timezone.utc)
    if at_time.tzinfo is None:
        at_time = at_time.replace(tzinfo=timezone.utc)
    if not (valid_from <= at_time <= valid_until):
        return SignatureVerificationResult(
            valid=False,
            fingerprint_sha256=cert_fp,
            manifest_sha256=manifest_sha,
            signature_sha256=sig_sha,
            subject_cn=subject_cn,
            is_test_certificate=is_test,
            valid_from=valid_from,
            valid_until=valid_until,
            error="Certificate is expired or not yet valid at signing time.",
        )

    pub_key = cert.public_key()
    if not isinstance(pub_key, rsa.RSAPublicKey):
        return SignatureVerificationResult(
            valid=False,
            fingerprint_sha256=cert_fp,
            manifest_sha256=manifest_sha,
            signature_sha256=sig_sha,
            subject_cn=subject_cn,
            is_test_certificate=is_test,
            valid_from=valid_from,
            valid_until=valid_until,
            error="Certificate does not contain an RSA public key.",
        )

    # Support both PSS.MAX_LENGTH and PSS.DIGEST_LENGTH (32 bytes, used in fixtures).
    verified_ok = False
    for salt_len in (padding.PSS.AUTO, padding.PSS.MAX_LENGTH, hashes.SHA256.digest_size):
        try:
            pub_key.verify(
                signature,
                manifest_bytes,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=salt_len),
                hashes.SHA256(),
            )
            verified_ok = True
            break
        except InvalidSignature:
            continue
        except Exception:
            continue

    if not verified_ok:
        return SignatureVerificationResult(
            valid=False,
            fingerprint_sha256=cert_fp,
            manifest_sha256=manifest_sha,
            signature_sha256=sig_sha,
            subject_cn=subject_cn,
            is_test_certificate=is_test,
            valid_from=valid_from,
            valid_until=valid_until,
            error="RSA-PSS/SHA-256 signature verification failed (tampered manifest or wrong key).",
        )

    return SignatureVerificationResult(
        valid=True,
        fingerprint_sha256=cert_fp,
        manifest_sha256=manifest_sha,
        signature_sha256=sig_sha,
        subject_cn=subject_cn,
        is_test_certificate=is_test,
        valid_from=valid_from,
        valid_until=valid_until,
        error="",
    )
