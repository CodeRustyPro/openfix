import asyncio
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from openfix.audit import Trust
from openfix.demo import LocalBroker, delivery, task_named
from openfix.domain import Consent, Refused
from openfix.intake import MAX_BODY, accept, application
from openfix.store import Phase, Store

SECRET = b"dummy-secret-for-signed-fixtures-1234"


@pytest.fixture
def broker(tmp_path):
    store = Store(tmp_path / "runs", Trust(tmp_path / "separate"))
    return LocalBroker(store, task_named("discount"))


def test_signed_webhook_retries_return_same_run_without_launching_solver(broker):
    service = application(broker.store, broker.consent, broker, SECRET)
    raw, headers = delivery(broker.task, SECRET)
    headers = {
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": headers["delivery"],
        "X-Hub-Signature-256": headers["signature"],
    }

    async def check():
        transport = httpx.ASGITransport(app=service)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:

            async def send(data):
                return await client.post("/webhooks/github", content=data, headers=headers)

            assert (await send(raw + b" ")).status_code == 403
            assert (await send(b"." * (MAX_BODY + 1))).status_code == 413
            assert broker.store.history() == []
            first = await send(raw)
            assert first.status_code == 202
            assert (await send(raw)).json() == first.json()
            headers["X-GitHub-Delivery"] = "relabelled-retry"
            assert (await send(raw)).json() == first.json()
            assert (await client.get("/webhooks/github")).status_code == 405
            assert (await client.get("/runs")).status_code == 404

    asyncio.run(check())
    [queued] = broker.store.history()
    assert queued.phase == Phase.QUEUED and queued.request.mode == "github"
    assert not broker.store.bundle(queued.id).exists()
    assert not (broker.store.home / "mock").exists()


def test_concurrent_retries_and_conflicting_delivery(broker):
    raw, headers = delivery(broker.task, SECRET)

    def accept_one(_):
        return accept(broker.store, broker.consent, broker, SECRET, raw, **headers).id

    with ThreadPoolExecutor(max_workers=6) as workers:
        assert len(set(workers.map(accept_one, range(6)))) == 1
    changed, other = delivery(broker.task, SECRET)
    other["delivery"] = headers["delivery"]
    with pytest.raises(Refused):
        accept(broker.store, broker.consent, broker, SECRET, changed, **other)
    assert len(broker.store.history()) == 1


def test_signed_head_detects_full_rollback_and_bad_signature(broker, tmp_path):
    store = broker.store
    queued = broker.queue()
    backup = tmp_path / "backup.sqlite"
    shutil.copy(store.db, backup)
    current = store.update(queued, Phase.BASELINE, "start")
    with pytest.raises(Refused, match="changed"):
        store.update(queued, Phase.BASELINE, "duplicate")
    shutil.copy(backup, store.db)
    with pytest.raises(Refused, match="Checkpoint"):
        store.get(queued.id)
    head = store.trust.path(current.id)
    payload = json.loads(head.read_text())
    payload["signature"] = "0" * 128
    head.write_text(json.dumps(payload))
    with pytest.raises(Refused):
        store.audit(current.id)


@pytest.mark.parametrize("change", ["state", "event", "truncate", "remove-key"])
def test_tampering_cannot_authorize_a_run(broker, change):
    store = broker.store
    run = broker.queue()
    with store.connection() as db:
        if change == "state":
            data = run.model_copy(update={"phase": Phase.APPROVED}).model_dump_json()
            db.execute("UPDATE runs SET data=?", (data,))
        elif change == "event":
            db.execute("UPDATE events SET data='{}'")
        elif change == "truncate":
            db.execute("DELETE FROM events")
        else:
            store.trust.public_path.unlink()
    with pytest.raises(Refused):
        store.get(run.id)
    assert not (store.home / "mock").exists()


def test_state_machine_refuses_invalid_transitions_and_parallel_claims(broker):
    run = broker.queue()
    with pytest.raises(Refused):
        broker.store.update(run, Phase.PUBLISHED, "jump")
    with (
        broker.store.exclusive(run.id),
        pytest.raises(Refused, match="active"),
        broker.store.exclusive(run.id),
    ):
        pytest.fail("A second publisher acquired the same run")


def test_example_consent_loads_and_grants_nothing():
    consent = Consent.read(Path(__file__).parents[1] / "examples" / "openfix.toml")
    assert not consent.allow_model_upload and not consent.allow_draft
    assert consent.bug(42).example
