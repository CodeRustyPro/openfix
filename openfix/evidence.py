"""A bounded, signed evidence archive. Nothing from an archive is extracted to disk."""

import gzip
import io
import json
import re
import tarfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from .audit import atomic, check_chain, sign, verify_signature
from .domain import POLICY, Refused, Request, digest, encode, sha
from .model import Reproduction
from .patches import Change, patches
from .sandbox import Sandbox
from .store import Phase, Run, Store
from .verification import verify

MAX_ARCHIVE = 16 * 1024 * 1024
LIMITATIONS = [
    "Only the selected Python files and listed unittest cases were checked.",
    "A passing example does not establish general correctness. Review its relevance.",
    "The guest can affect its own test process. The verifier also checks a separate return value.",
    "Usage is a peak-price estimate. The deterministic demo uses no paid model.",
    "This archive contains the approved source snapshot. Share it only with authorized reviewers.",
]


@dataclass(frozen=True)
class Evidence:
    run_id: str
    request: Request
    case: Reproduction
    edits: dict[str, str]
    change: Change
    checks: dict
    usage: list[dict]
    environment: dict
    manifest: str
    signer: bytes
    archive_sha256: str

    @property
    def changes(self) -> dict[str, str]:
        return self.edits | {self.request.scope.test_path: self.change.test}

    def replay(self, worker: Sandbox) -> dict:
        if self.environment != worker.environment:
            raise Refused("Environment does not match the evidence")
        worker.probe()
        repeated = verify(worker, self.request, self.case, self.edits)
        if encode(repeated) != encode(self.checks):
            raise Refused("Replayed results differ from the evidence")
        return repeated


def _archive(files: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, content in sorted(files.items()):
            member = tarfile.TarInfo(name)
            member.size = len(content)
            tar.addfile(member, io.BytesIO(content))
    if stream.tell() > MAX_ARCHIVE:
        raise Refused("Evidence exceeds the archive size limit")
    return stream.getvalue()


def _files(compressed: bytes) -> dict[str, bytes]:
    decoder = zlib.decompressobj(wbits=31)
    data = decoder.decompress(compressed, MAX_ARCHIVE + 1)
    if (
        len(compressed) > MAX_ARCHIVE
        or len(data) > MAX_ARCHIVE
        or not decoder.eof
        or decoder.unused_data
    ):
        raise Refused("Oversized, truncated or concatenated evidence archive")
    files = {}
    stream = io.BytesIO(data)
    while True:
        header = stream.read(512)
        if not header or header == bytes(512):
            break
        member = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
        name = member.name
        if (
            member.type != tarfile.REGTYPE
            or not re.fullmatch(r"[a-z][a-z0-9_.-]{0,63}", name)
            or name in files
            or not 0 <= member.size <= MAX_ARCHIVE
            or len(files) >= 32
        ):
            raise Refused("Unexpected evidence member")
        files[name] = stream.read(member.size)
        stream.seek(-member.size % 512, io.SEEK_CUR)
    if _archive(files) != data:
        raise Refused("Noncanonical evidence archive")
    return files


def _artifacts(
    request: Request,
    case: Reproduction,
    edits: dict[str, str],
    change: Change,
    checks: dict,
    usage: list[dict],
    environment: dict,
    events: list[dict],
) -> dict[str, bytes]:
    return {
        "authorization.json": encode(request.model_dump(exclude={"snapshot": {"files"}})),
        "source.json": encode(request.snapshot.files),
        "example.json": encode(case.model_dump()),
        "edits.json": encode(edits),
        "reproduction.patch": change.reproduction.encode(),
        "implementation.patch": change.implementation.encode(),
        "original-test.log": encode(checks["original"]),
        "patched-test.log": encode(checks["patched"]),
        "regression-results.json": encode(checks["regressions"]),
        "environment.json": encode(environment),
        "usage.json": encode(usage),
        "audit.jsonl": b"".join(encode(event) + b"\n" for event in events),
        "policy-decisions.json": encode(
            {
                "policy": POLICY,
                "allowed_sources": request.scope.sources,
                "editable_function": f"{request.scope.module}.{request.scope.function}",
                "frozen": request.scope.test_path,
                "changed_sources": sorted(edits),
                "automatic_publication": False,
                "manual_relevance_review": "required",
            }
        ),
    }


def _manifest(run_id: str, change: Change, events: list[dict], files: dict[str, bytes]) -> dict:
    return {
        "format": "openfix-evidence/1",
        "run": run_id,
        "tree": change.tree,
        "head": check_chain(events, run_id),
        "limitations": LIMITATIONS,
        "files": {name: sha(data) for name, data in files.items()},
    }


def seal(
    store: Store,
    run: Run,
    case: Reproduction,
    edits: dict[str, str],
    checks: dict,
    usage: list[dict],
    environment: dict,
) -> Run:
    change = patches(run.request, case, edits)
    run = store.update(
        run,
        Phase.VERIFYING,
        "independent checks passed",
        facts={
            "tree": change.tree,
            "results": digest(checks),
            "usage": digest(usage),
            "environment": digest(environment),
        },
    )
    _, events = store.audit(run.id)
    files = _artifacts(run.request, case, edits, change, checks, usage, environment, events)
    manifest = _manifest(run.id, change, events, files)
    private = store.trust.key()
    files["manifest.json"] = encode(manifest)
    files["integrity.json"] = encode(sign(private, {"manifest": digest(manifest)}))
    files["verifier.pub"] = private.public_key().public_bytes_raw()
    atomic(store.bundle(run.id), gzip.compress(_archive(files), mtime=0))
    loaded = read(store.bundle(run.id), public=store.trust.public_path.read_bytes())
    if loaded.manifest != digest(manifest):
        raise Refused("Evidence changed during sealing")
    return store.update(
        run,
        Phase.REVIEW,
        "ready for manual review",
        evidence=loaded.manifest,
        archive_sha256=loaded.archive_sha256,
        tree=change.tree,
        facts={"manifest": loaded.manifest},
    )


def read(path: Path, *, public: bytes | None = None, expected: str | None = None) -> Evidence:
    """A supplied public key or manifest digest must come from outside the bundle."""
    try:
        with path.open("rb") as stream:
            compressed = stream.read(MAX_ARCHIVE + 1)
        files = _files(compressed)
        raw_manifest = files.pop("manifest.json")
        manifest = json.loads(raw_manifest)
        fingerprint = digest(manifest)
        if public is None and not expected:
            raise Refused("Supply the trusted public key or an independently retained digest")
        if expected is not None and expected != fingerprint:
            raise Refused("Evidence digest changed")
        signer = files.pop("verifier.pub")
        if public is not None and signer != public:
            raise Refused("Evidence signer differs from the trusted key")
        raw_integrity = files.pop("integrity.json")
        signed = json.loads(raw_integrity)
        if raw_integrity != encode(signed) or raw_manifest != encode(manifest):
            raise Refused("Evidence metadata is not canonical")
        verify_signature(signer, signed, {"manifest": fingerprint})
        if manifest["files"] != {name: sha(body) for name, body in files.items()}:
            raise Refused("Evidence file hashes do not match the signed manifest")
        run_id = manifest["run"]
        if not re.fullmatch("[a-f0-9]{32}", run_id):
            raise Refused("Invalid evidence run ID")
        auth = json.loads(files["authorization.json"])
        auth["snapshot"]["files"] = json.loads(files["source.json"])
        request = Request.model_validate(auth)
        case = Reproduction.model_validate_json(files["example.json"])
        edits = json.loads(files["edits.json"])
        checks = {
            "original": json.loads(files["original-test.log"]),
            "patched": json.loads(files["patched-test.log"]),
            "regressions": json.loads(files["regression-results.json"]),
        }
        environment = json.loads(files["environment.json"])
        usage = json.loads(files["usage.json"])
        events = [json.loads(line) for line in files["audit.jsonl"].splitlines()]
        change = patches(request, case, edits)
        if (
            events[0]["facts"]["request"] != digest(request.model_dump())
            or events[-1]["facts"]
            != {
                "tree": change.tree,
                "results": digest(checks),
                "usage": digest(usage),
                "environment": digest(environment),
            }
            or files != _artifacts(request, case, edits, change, checks, usage, environment, events)
            or encode(manifest) != encode(_manifest(run_id, change, events, files))
        ):
            raise Refused("Evidence cannot be reconstructed from the supplied sources")
        return Evidence(
            run_id,
            request,
            case,
            edits,
            change,
            checks,
            usage,
            environment,
            fingerprint,
            signer,
            sha(compressed),
        )
    except (
        KeyError,
        IndexError,
        AttributeError,
        ValueError,
        TypeError,
        OSError,
        tarfile.TarError,
        zlib.error,
        OverflowError,
        RecursionError,
    ) as exc:
        raise Refused("Unreadable or malformed evidence archive") from exc


def for_run(store: Store, run: Run) -> Evidence:
    if not run.evidence or not run.tree:
        raise Refused("This run has no sealed evidence")
    result = read(
        store.bundle(run.id),
        public=store.trust.public_path.read_bytes(),
        expected=run.evidence,
    )
    if (
        result.run_id != run.id
        or result.request != run.request
        or result.change.tree != run.tree
        or result.archive_sha256 != run.archive_sha256
        or result.case != run.frozen
    ):
        raise Refused("Evidence does not belong to this run")
    return result
