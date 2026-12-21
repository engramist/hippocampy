"""Ed25519 signing, verification, and canonical JSON for Cross-Machine Handoffs (Phase 1).

Every cross-machine envelope, directory entry, and delivery/ack event is signed over
canonical UTF-8 JSON using the sending installation's Ed25519 private key. Receiving
installations verify signatures against the pinned public key stored on the local
Oxigraph `Installation` node — never trusting transport auth alone.

Uses `cryptography` when available and falls back to the system `openssl` CLI (OpenSSL 3.x
on macOS and Linux) so zero additional pip dependencies are required.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


def canonical_json(payload: Any) -> bytes:
    """Deterministic UTF-8 JSON bytes for signing and hashing."""
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")


def public_key_fingerprint(public_key_pem: str) -> str:
    """SHA-256 hex fingerprint of a normalized PEM public key."""
    normalized = "\n".join(
        line.strip() for line in (public_key_pem or "").strip().splitlines() if line.strip()
    )
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _has_cryptography() -> bool:
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: F401
        return True
    except ImportError:
        return False


def _generate_pem_pair() -> tuple[str, str]:
    if _has_cryptography():
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        priv = Ed25519PrivateKey.generate()
        priv_pem = priv.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ).decode("utf-8")
        pub_pem = priv.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")
        return priv_pem, pub_pem

    priv_pem = subprocess.check_output(
        ["openssl", "genpkey", "-algorithm", "ED25519"],
        stderr=subprocess.DEVNULL,
    ).decode("utf-8")
    pub_pem = subprocess.check_output(
        ["openssl", "pkey", "-pubout"],
        input=priv_pem.encode("utf-8"),
        stderr=subprocess.DEVNULL,
    ).decode("utf-8")
    return priv_pem, pub_pem


def _derive_public_pem(private_key_pem: str) -> str:
    if _has_cryptography():
        from cryptography.hazmat.primitives import serialization

        priv = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
        return priv.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode("utf-8")

    return subprocess.check_output(
        ["openssl", "pkey", "-pubout"],
        input=private_key_pem.encode("utf-8"),
        stderr=subprocess.DEVNULL,
    ).decode("utf-8")


def sign_bytes(private_key_pem: str, data: bytes) -> str:
    """Sign `data` with an Ed25519 private key PEM; returns standard base64 signature."""
    if _has_cryptography():
        from cryptography.hazmat.primitives import serialization

        priv = serialization.load_pem_private_key(private_key_pem.encode("utf-8"), password=None)
        sig = priv.sign(data)
        return base64.b64encode(sig).decode("ascii")

    with tempfile.TemporaryDirectory(prefix="campy-sign-") as td:
        key_p = Path(td) / "key.pem"
        msg_p = Path(td) / "msg.bin"
        sig_p = Path(td) / "sig.bin"
        os.chmod(td, 0o700)
        key_p.write_text(private_key_pem, encoding="utf-8")
        os.chmod(key_p, 0o600)
        msg_p.write_bytes(data)
        subprocess.check_call(
            ["openssl", "pkeyutl", "-sign", "-inkey", str(key_p), "-rawin", "-in", str(msg_p), "-out", str(sig_p)],
            stderr=subprocess.DEVNULL,
        )
        return base64.b64encode(sig_p.read_bytes()).decode("ascii")


def verify_bytes(public_key_pem: str, data: bytes, signature_b64: str) -> bool:
    """Verify a base64 Ed25519 signature over `data`. Returns False on any error or mismatch."""
    if not (public_key_pem and signature_b64):
        return False
    try:
        sig = base64.b64decode(signature_b64.encode("ascii"), validate=True)
    except Exception:
        return False

    if _has_cryptography():
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import serialization

        try:
            pub = serialization.load_pem_public_key(public_key_pem.encode("utf-8"))
            pub.verify(sig, data)
            return True
        except (InvalidSignature, ValueError, TypeError):
            return False

    with tempfile.TemporaryDirectory(prefix="campy-verify-") as td:
        pub_p = Path(td) / "pub.pem"
        msg_p = Path(td) / "msg.bin"
        sig_p = Path(td) / "sig.bin"
        pub_p.write_text(public_key_pem, encoding="utf-8")
        msg_p.write_bytes(data)
        sig_p.write_bytes(sig)
        res = subprocess.run(
            [
                "openssl", "pkeyutl", "-verify",
                "-pubin", "-inkey", str(pub_p),
                "-rawin", "-in", str(msg_p), "-sigfile", str(sig_p),
            ],
            capture_output=True,
        )
        return res.returncode == 0


@dataclass(frozen=True)
class Ed25519KeyPair:
    private_key_pem: str
    public_key_pem: str
    fingerprint: str

    @classmethod
    def generate(cls) -> Ed25519KeyPair:
        priv_pem, pub_pem = _generate_pem_pair()
        return cls(
            private_key_pem=priv_pem,
            public_key_pem=pub_pem,
            fingerprint=public_key_fingerprint(pub_pem),
        )

    @classmethod
    def load_or_create(cls, key_path: Path) -> Ed25519KeyPair:
        """Load an existing Ed25519 private key from `key_path` or generate one with 0o600 perms."""
        key_path = Path(key_path).expanduser()
        if key_path.is_file():
            priv_pem = key_path.read_text(encoding="utf-8")
            pub_pem = _derive_public_pem(priv_pem)
            return cls(
                private_key_pem=priv_pem,
                public_key_pem=pub_pem,
                fingerprint=public_key_fingerprint(pub_pem),
            )
        kp = cls.generate()
        key_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(kp.private_key_pem)
        return kp

    def sign_payload(self, payload: dict[str, Any]) -> str:
        """Sign a dict (excluding any top-level 'signature' key) over canonical JSON."""
        clean = {k: v for k, v in payload.items() if k != "signature"}
        return sign_bytes(self.private_key_pem, canonical_json(clean))


def verify_signed_payload(public_key_pem: str, payload: dict[str, Any], signature_b64: str | None = None) -> bool:
    """Verify a signed dict (signature passed explicitly or in payload['signature'])."""
    sig = signature_b64 if signature_b64 is not None else payload.get("signature")
    if not isinstance(sig, str) or not sig:
        return False
    clean = {k: v for k, v in payload.items() if k != "signature"}
    return verify_bytes(public_key_pem, canonical_json(clean), sig)
