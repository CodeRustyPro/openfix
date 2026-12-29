"""Check the event chain against a signed head retained separately from the run database."""

import json
import os
import re
import tempfile
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from .domain import Refused, digest, encode


def atomic(path: Path, data: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)


def sign(key: Ed25519PrivateKey, content: dict) -> dict:
    return {"payload": content, "signature": key.sign(encode(content)).hex()}


def verify_signature(public: bytes, signed: dict, content: dict) -> None:
    try:
        if encode(content) != encode(signed["payload"]):
            raise Refused("Checkpoint does not match the retained history")
        Ed25519PublicKey.from_public_bytes(public).verify(
            bytes.fromhex(signed["signature"]), encode(content)
        )
    except (ValueError, KeyError, TypeError, InvalidSignature) as exc:
        raise Refused("Invalid signed checkpoint") from exc


def check_chain(events: list[dict], run_id: str) -> str:
    if not events:
        raise Refused("Missing run history")
    previous = "0" * 64
    for index, event in enumerate(events, 1):
        if (
            event.get("seq") != index
            or event.get("previous") != previous
            or event.get("run") != run_id
        ):
            raise Refused("Run history is incomplete or out of order")
        previous = digest(event)
    return previous


class Trust:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.public_path = root / "verifier.pub"
        self._secret = root / "signer.key"

    def key(self) -> Ed25519PrivateKey:
        if not self._secret.exists():
            if self.public_path.exists() or any(self.root.glob("*.checkpoint.json")):
                raise Refused("Existing signing key missing")
            key = Ed25519PrivateKey.generate()
            with tempfile.NamedTemporaryFile(dir=self.root) as tmp:
                tmp.write(key.private_bytes_raw())
                tmp.flush()
                try:
                    os.link(tmp.name, self._secret)
                except FileExistsError:
                    pass
        if self._secret.is_symlink() or self._secret.stat().st_mode & 0o077:
            raise Refused("Signing key must be a private file")
        key = Ed25519PrivateKey.from_private_bytes(self._secret.read_bytes())
        public = key.public_key().public_bytes_raw()
        if not self.public_path.exists():
            atomic(self.public_path, public)
        if self.public_path.read_bytes() != public:
            raise Refused("Signing key does not match retained public key")
        return key

    def path(self, run_id: str) -> Path:
        if not re.fullmatch("[a-f0-9]{32}", run_id):
            raise Refused("Invalid run ID")
        return self.root / f"{run_id}.checkpoint.json"

    def anchor(self, run_id: str, content: dict) -> None:
        atomic(self.path(run_id), encode(sign(self.key(), content)))

    def verify(self, run_id: str, content: dict) -> None:
        try:
            signed = json.loads(self.path(run_id).read_bytes())
            verify_signature(self.public_path.read_bytes(), signed, content)
        except (OSError, ValueError) as exc:
            raise Refused("Retained checkpoint or public key missing or unreadable") from exc
