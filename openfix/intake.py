"""Signed, repository-specific intake. No generation or publication on the HTTP path."""

import re
from typing import Protocol

from fastapi import FastAPI, HTTPException
from fastapi import Request as HTTPRequest
from fastapi.concurrency import run_in_threadpool

from .domain import Consent, Mode, Refused, Request, digest, sha
from .github import GitHubDenied, GitHubError, Snapshot, Trigger, parse_webhook
from .store import Run, Store

MAX_BODY = 256 * 1024


class Reader(Protocol):
    def snapshot(self, trigger: Trigger, paths: list[str]) -> Snapshot: ...


def accept(
    store: Store,
    consent: Consent,
    reader: Reader,
    secret: bytes,
    raw: bytes,
    *,
    signature: str,
    delivery: str,
    event: str,
    mode: Mode = "github",
) -> Run:
    payload = sha(raw)
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", delivery) or len(raw) > MAX_BODY:
            raise Refused("Invalid delivery")
        trigger = parse_webhook(raw, signature, event, secret, consent.installation)
        scope = consent.bug(trigger.number)
        duplicate = store.lookup(delivery, payload)
        if duplicate:
            return store.get(duplicate)
        snapshot = reader.snapshot(trigger, scope.paths)
        if snapshot.trigger != trigger:
            raise Refused("Snapshot identity mismatch")
        request = Request(
            mode=mode,
            snapshot=snapshot,
            scope=scope,
            consent_digest=digest(consent.model_dump()),
        )
        return store.create(request, delivery=delivery, payload=payload)
    except (Refused, GitHubDenied, ValueError) as exc:
        store.ingress_denial(type(exc).__name__, payload)
        raise Refused("Delivery rejected by signature, authorization or scope checks") from exc


def application(store: Store, consent: Consent, reader: Reader, secret: bytes) -> FastAPI:
    if len(secret) < 32:
        raise Refused("Configure a webhook secret of at least 32 bytes")
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.post("/webhooks/github", status_code=202)
    async def webhook(request: HTTPRequest) -> dict:
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > MAX_BODY:
                raise HTTPException(413, "Delivery too large")
            raw.extend(part)
        try:
            run = await run_in_threadpool(
                accept,
                store,
                consent,
                reader,
                secret,
                bytes(raw),
                signature=request.headers.get("x-hub-signature-256", ""),
                event=request.headers.get("x-github-event", ""),
                delivery=request.headers.get("x-github-delivery", ""),
            )
        except Refused as exc:
            raise HTTPException(403, "Rejected") from exc
        except GitHubError as exc:
            raise HTTPException(503, "Authorization service unavailable") from exc
        return {"id": run.id, "phase": run.phase}

    return app
