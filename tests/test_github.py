import base64
import hashlib
import hmac
import json

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from openfix.github import (
    GitHub,
    GitHubDenied,
    GitHubError,
    Installation,
    Receipt,
    Trigger,
    parse_webhook,
)

INSTALL = Installation(repo="owner/demo", repo_id=41, installation_id=42, app_id=43)
SENDER = {"login": "alice", "type": "User", "id": 44}
ISSUE = {
    "number": 7,
    "title": "addition",
    "body": "Two plus two",
    "state": "open",
    "updated_at": "2026-12-22T13:33:41Z",
    "labels": [{"name": "openfix:fix"}],
}
HOOK = {
    "action": "labeled",
    "sender": SENDER,
    "label": ISSUE["labels"][0],
    "issue": ISSUE,
    "repository": {"full_name": INSTALL.repo, "id": 41},
    "installation": {"id": 42},
}
TRIGGER = Trigger(
    repo=INSTALL.repo,
    repo_id=41,
    installation_id=42,
    number=7,
    sender="alice",
    sender_id=44,
    revision=ISSUE["updated_at"],
)
FILES = {"calc.py": "return_value = 3\n", "tests/test_existing.py": "pass\n"}
CHANGES = {"calc.py": "return_value = 4\n", "tests/test_openfix_7.py": "assert 1\n"}
BASE, TREE, NEW_TREE, COMMIT = [c * 40 for c in "abcd"]
RUN = "f" * 32
DIGEST = "1" * 64
BRANCH = f"openfix/{RUN}"
URL = "https://github.com/owner/demo/pull/8"


def parse(payload, *, event="issues", suffix=b""):
    raw = json.dumps(payload, indent=2).encode()
    sig = "sha256=" + hmac.digest(b"test", raw, "sha256").hex()
    return parse_webhook(raw + suffix, sig, event, b"test", INSTALL)


def test_raw_signature_and_event():
    assert parse(HOOK) == TRIGGER
    with pytest.raises(GitHubDenied):
        parse(HOOK, suffix=b" ")
    with pytest.raises(GitHubDenied):
        parse(HOOK, event="pull_request")


@pytest.mark.parametrize(
    "change",
    [
        {"action": "unlabeled"},
        {"label": {"name": "other"}},
        {"sender": SENDER | {"type": "Bot"}},
        {"issue": ISSUE | {"state": "closed"}},
        {"issue": ISSUE | {"pull_request": {}}},
        {"repository": {"full_name": "owner/demo", "id": 55}},
        {"installation": {"id": 45}},
        {"repository": {"full_name": "other/demo", "id": 41}},
        {"sender": SENDER | {"login": "../admin"}},
        {"issue": ISSUE | {"number": True}},
        {"issue": None},
    ],
)
def test_rejects_signed_but_unauthorized_triggers(change):
    with pytest.raises(GitHubDenied):
        parse(HOOK | change)


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def entry(path, text):
    data = text.encode()
    oid = hashlib.sha1(b"blob %d\0" % len(data) + data, usedforsecurity=False).hexdigest()
    return {"path": path, "sha": oid, "mode": "100644", "type": "blob"}


class Server:
    def __init__(self, key):
        self.key = key
        self.pem = key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        self.client = self.connect()
        self.issue = dict(ISSUE)
        self.access = {"user": SENDER, "permission": "write"}
        self.base = BASE
        self.ci = False
        self.blobs = {entry(p, t)["sha"]: t.encode() for p, t in FILES.items()}
        self.tree = {
            "sha": TREE,
            "truncated": False,
            "tree": [entry(p, t) for p, t in FILES.items()] + [entry("README.md", "never read")],
        }
        self.refs = {}
        self.pulls = []
        self.new_tree = {}
        self.commit = {}
        self.writes = []
        self.drop_after = ""
        self.writer_tokens = 0

    def connect(self, token="ci-secret"):
        return GitHub(
            INSTALL, self.pem, ci_token=token, transport=httpx.MockTransport(self.request)
        )

    def snapshot(self):
        return self.client.snapshot(TRIGGER, list(FILES))

    def publish(self, snapshot):
        return self.client.publish(snapshot, RUN, CHANGES, DIGEST, "Regression checks passed.")

    def request(self, request):
        assert request.url.host == "api.github.com"
        path = request.url.path
        token = request.headers["authorization"].removeprefix("Bearer ")
        data = json.loads(request.content) if request.content else None
        if path.startswith("/app"):
            claims = jwt.decode(token, self.key.public_key(), algorithms=["RS256"])
            assert claims["iss"] == "43"
            if path == "/app":
                return httpx.Response(200, json={"id": 43, "slug": "openfix"})
            assert path == "/app/installations/42/access_tokens" and request.method == "POST"
            assert data is not None
            assert data["repository_ids"] == [41]
            if data["permissions"] == {"contents": "read", "issues": "read"}:
                return httpx.Response(201, json={"token": "reader"})
            assert data["permissions"] == {"contents": "write", "pull_requests": "write"}
            self.writer_tokens += 1
            return httpx.Response(201, json={"token": "writer"})
        assert path.startswith("/repos/owner/demo")
        path = path.removeprefix("/repos/owner/demo")
        if request.method == "POST":
            assert token == "writer"
            result = self.write(path, data)
            self.writes.append(path)
            if self.drop_after == path:
                self.drop_after = ""
                raise httpx.ReadTimeout("secret transport details")
            return httpx.Response(201, json=result)
        assert request.method == "GET"
        if path == "/actions/permissions":
            assert token == "ci-secret"
            return httpx.Response(200, json={"enabled": self.ci})
        if path == "/pulls":
            assert token == "writer"
            assert request.url.params["head"] == f"owner:{BRANCH}"
            assert request.url.params["state"] == "all"
            return httpx.Response(200, json=self.pulls)
        if path.startswith("/git/ref/heads/"):
            ref = path.removeprefix("/git/ref/heads/")
            sha = self.base if ref == "main" else self.refs.get(ref)
            if not sha:
                return httpx.Response(404)
            return httpx.Response(
                200, json={"ref": f"refs/heads/{ref}", "object": {"type": "commit", "sha": sha}}
            )
        if path.startswith("/git/blobs/"):
            assert token == "reader"
            oid = path.split("/")[-1]
            blob = self.blobs[oid]
            return httpx.Response(
                200,
                json={
                    "sha": oid,
                    "size": len(blob),
                    "encoding": "base64",
                    "content": base64.encodebytes(blob).decode(),
                },
            )
        if path not in (f"/git/trees/{NEW_TREE}", f"/git/commits/{COMMIT}"):
            assert token == "reader"
        reads = {
            "": {"id": 41, "full_name": "owner/demo", "default_branch": "main"},
            "/collaborators/alice/permission": self.access,
            "/issues/7": self.issue,
            f"/git/commits/{self.base}": {"sha": self.base, "tree": {"sha": TREE}},
            f"/git/trees/{TREE}": self.tree,
            f"/git/trees/{NEW_TREE}": self.new_tree,
            f"/git/commits/{COMMIT}": self.commit,
        }
        assert path in reads
        return httpx.Response(200, json=reads[path])

    def write(self, path, data):
        if path == "/git/trees":
            assert data["base_tree"] == TREE
            assert {item["path"]: item["content"] for item in data["tree"]} == CHANGES
            entries = {item["path"]: item for item in self.tree["tree"]}
            entries.update({p: entry(p, t) for p, t in CHANGES.items()})
            self.new_tree = {"sha": NEW_TREE, "truncated": False, "tree": list(entries.values())}
            return self.new_tree
        if path == "/git/commits":
            assert data["parents"] == [BASE] and data["tree"] == NEW_TREE
            assert DIGEST in data["message"]
            self.commit = data | {
                "sha": COMMIT,
                "parents": [{"sha": BASE}],
                "tree": {"sha": NEW_TREE},
            }
            return self.commit
        if path == "/git/refs":
            assert data == {"ref": f"refs/heads/{BRANCH}", "sha": COMMIT}
            assert not self.refs
            self.refs[BRANCH] = COMMIT
            return data
        assert path == "/pulls" and not self.pulls
        assert data["draft"] and data["head"] == BRANCH and data["base"] == "main"
        assert "AI-generated" in data["body"] and DIGEST in data["body"]
        pull = data | {
            "number": 8,
            "state": "open",
            "html_url": URL,
            "user": {"type": "Bot", "login": "openfix[bot]"},
            "head": {"repo": {"id": 41}, "ref": BRANCH, "sha": self.refs[BRANCH]},
            "base": {"repo": {"id": 41}, "ref": "main", "sha": BASE},
        }
        self.pulls.append(pull)
        return pull


@pytest.fixture
def server(key):
    return Server(key)


@pytest.mark.parametrize("drop", ["", "/git/trees", "/git/commits", "/git/refs", "/pulls"])
def test_publish_recovers_after_lost_response(server, drop):
    snapshot = server.snapshot()
    assert snapshot.files == FILES and snapshot.base_sha == BASE
    assert server.writer_tokens == 0
    server.drop_after = drop
    if drop:
        with pytest.raises(GitHubError) as error:
            server.publish(snapshot)
        assert type(error.value) is GitHubError and "secret" not in str(error.value)
    receipt = server.publish(snapshot)
    assert receipt == Receipt(commit=COMMIT, url=URL)
    writes = server.writes.copy()
    assert server.publish(snapshot) == receipt
    assert server.writes == writes
    assert writes.count("/git/refs") == writes.count("/pulls") == 1


@pytest.mark.parametrize(
    "change", ["label", "access", "base", "revision", "body", "sender", "ci", "missing_ci"]
)
def test_revocation_precedes_writes(server, change):
    snapshot = server.snapshot()
    match change:
        case "label":
            server.issue["labels"] = []
        case "access":
            server.access["permission"] = "read"
        case "base":
            server.base = "e" * 40
        case "revision":
            server.issue["updated_at"] = "changed"
        case "body":
            server.issue["body"] = "changed"
        case "sender":
            server.access["user"] = SENDER | {"id": 99}
        case "ci":
            server.ci = True
        case "missing_ci":
            server.client = server.connect(None)
    with pytest.raises(GitHubDenied):
        server.publish(snapshot)
    assert not server.writes and not server.writer_tokens


@pytest.mark.parametrize("change", ["mode", "truncated", "unlisted", "contents", "missing"])
def test_rejects_unexpected_tree_or_blob(server, change):
    match change:
        case "mode":
            server.tree["tree"][0]["mode"] = "120000"
        case "truncated":
            server.tree["truncated"] = True
        case "unlisted":
            server.tree["tree"].append(entry("tests/extra.py", "pass"))
        case "contents":
            server.blobs[next(iter(server.blobs))] = b"unauthorized"
        case "missing":
            server.tree["tree"].pop(1)
    with pytest.raises(GitHubDenied):
        server.snapshot()


@pytest.mark.parametrize(
    "change", ["closed", "url", "author", "draft", "parent", "tree", "fork", "missing_branch"]
)
def test_refuses_conflicting_history(server, change):
    snapshot = server.snapshot()
    server.publish(snapshot)
    writes = server.writes.copy()
    match change:
        case "closed":
            server.pulls[0]["state"] = "closed"
        case "url":
            server.pulls[0]["html_url"] = "https://example.org"
        case "author":
            server.pulls[0]["user"]["login"] = "other[bot]"
        case "draft":
            server.pulls[0]["draft"] = False
        case "parent":
            server.commit["parents"] = []
        case "tree":
            server.new_tree["tree"].append(entry("extra", "unapproved"))
        case "fork":
            server.pulls[0]["head"]["repo"]["id"] = 1
        case "missing_branch":
            server.refs.clear()
    with pytest.raises(GitHubDenied):
        server.publish(snapshot)
    assert server.writes == writes


@pytest.mark.parametrize(
    "bad", ["tests/test_existing.py", "setup.py", "../calc.py", "tests/test_openfix_8.py"]
)
def test_rejects_unapproved_edits(server, bad):
    with pytest.raises(GitHubDenied):
        server.client.publish(server.snapshot(), RUN, CHANGES | {bad: "pass"}, DIGEST, "")
    assert not server.writes and not server.writer_tokens


def test_no_redirects_or_secret_leak(server):
    def redirect(request):
        assert request.url.host == "api.github.com"
        return httpx.Response(
            307, headers={"Location": "https://example.com/private"}, text="secret"
        )

    client = GitHub(INSTALL, server.pem, transport=httpx.MockTransport(redirect))
    with pytest.raises(GitHubDenied) as error:
        client.snapshot(TRIGGER, list(FILES))
    assert "private" not in str(error.value) and "secret" not in str(error.value)


@pytest.mark.parametrize("run_id", ["main", "../main", "a" * 31, "A" * 32])
def test_invalid_branch_identifiers_never_reach_publication(server, run_id):
    with pytest.raises(GitHubDenied):
        server.client.publish(server.snapshot(), run_id, CHANGES, DIGEST, "")
    assert not server.writes and not server.writer_tokens


def test_second_ci_check_blocks_activation_during_object_creation(server):
    def flip_ci(request):
        response = server.request(request)
        if request.url.path.endswith("/git/commits") and request.method == "POST":
            server.ci = True
        return response

    snapshot = server.snapshot()
    client = GitHub(
        INSTALL, server.pem, ci_token="ci-secret", transport=httpx.MockTransport(flip_ci)
    )
    with pytest.raises(GitHubDenied):
        client.publish(snapshot, RUN, CHANGES, DIGEST, "")
    assert not server.refs and not server.pulls


def test_full_app_path_with_mock_http_and_real_guest(tmp_path, monkeypatch, key):
    """Keep HTTP contracts, signatures, storage, Git and the worker intact in one test."""
    import os
    import sys
    from pathlib import Path

    from typer.testing import CliRunner

    from openfix import cli, evidence
    from openfix.audit import Trust
    from openfix.domain import Consent
    from openfix.intake import accept
    from openfix.model import DeepSeek
    from openfix.store import Store

    if not os.environ.get("OPENFIX_RUNTIME"):
        pytest.skip("Set OPENFIX_RUNTIME to the verified CPython WASI archive")
    archive = Path(os.environ["OPENFIX_RUNTIME"])
    module = sys.modules[__name__]
    files = {
        "calc.py": "def add(a, b):\n    return a - b\n",
        "tests/test_existing.py": (
            "import unittest\nfrom calc import add\n"
            "class Sums(unittest.TestCase):\n"
            "    def test_identity(self): self.assertEqual(add(5, 0), 5)\n"
        ),
    }
    monkeypatch.setattr(module, "FILES", files)
    server = Server(key)
    config = tmp_path / "openfix.toml"
    config.write_text("""
allow_model_upload = true
allow_draft = true
[installation]
repo = "owner/demo"
repo_id = 41
installation_id = 42
app_id = 43
[[bugs]]
number = 7
module = "calc"
function = "add"
sources = ["calc.py"]
tests = ["tests/test_existing.py"]
example = {args = [2, 2], expected = 4}
""")
    home = tmp_path / "state"
    store = Store(home, Trust(tmp_path / "state-trust"))
    consent = Consent.read(config)
    secret = b"synthetic test secret with enough bytes"
    raw = json.dumps(HOOK).encode()
    run = accept(
        store,
        consent,
        server.client,
        secret,
        raw,
        signature="sha256=" + hmac.digest(secret, raw, "sha256").hex(),
        delivery="test-1",
        event="issues",
    )
    assert server.writer_tokens == 0
    fixed = "def add(a, b):\n    return a + b\n"
    replies = [{"args": [2, 2], "expected": 4}, {"files": {"calc.py": fixed}}]

    def gateway(request):
        assert request.url.host == "api.deepseek.com"
        assert request.headers["authorization"] == "Bearer dummy-model-key"
        payload = json.loads(request.content)
        view = json.loads(payload["messages"][1]["content"])
        assert view["sources"] == {"calc.py": files["calc.py"]}
        assert b"ci-secret" not in request.content and b"PRIVATE KEY" not in request.content
        assert b"test_identity" not in request.content
        return httpx.Response(
            200,
            json={
                "model": "deepseek-flash",
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(replies.pop(0))},
                    }
                ],
                "usage": {
                    "prompt_tokens": 50,
                    "prompt_cache_hit_tokens": 20,
                    "prompt_cache_miss_tokens": 30,
                    "completion_tokens": 25,
                    "total_tokens": 75,
                },
            },
        )

    monkeypatch.setenv("DEEPSEEK_API_KEY", "dummy-model-key")
    monkeypatch.setattr(cli, "_github", lambda *a, **kw: server.client)
    monkeypatch.setattr(
        cli, "DeepSeek", lambda value: DeepSeek(value, transport=httpx.MockTransport(gateway))
    )
    args = [
        "--json",
        "--home",
        str(home),
        "--trust",
        str(store.trust.root),
        "--config",
        str(config),
        "--runtime",
        str(archive),
    ]
    runner = CliRunner()

    def invoke(*command, status=0):
        result = runner.invoke(cli.app, [*args, *command])
        assert result.exit_code == status, result.output
        return json.loads(result.stdout)

    assert invoke("analyze", "owner/demo#7")["base"] == BASE
    assert "error" in invoke("solve", run.id, status=1)
    proposed = invoke("solve", run.id, "--allow-paid", "--budget", "0.50")
    assert proposed["phase"] == "review" and not replies
    assert proposed["cost_usd"] == "0.00007824"
    reviewed = invoke("review", run.id)
    assert reviewed["manifest"] == proposed["manifest"]
    assert "error" in invoke("publish", run.id, "--live", status=1)
    assert server.writes == []
    approved = invoke("approve", run.id, "--digest", reviewed["manifest"], "--confirm-relevance")
    assert approved["phase"] == "approved" and not server.writer_tokens
    proof = evidence.for_run(store, store.get(run.id))
    monkeypatch.setattr(module, "BRANCH", "openfix/" + run.id)
    monkeypatch.setattr(module, "CHANGES", proof.changes)
    monkeypatch.setattr(module, "DIGEST", reviewed["manifest"])
    assert proof.changes["calc.py"] == fixed
    assert "error" in invoke("publish", run.id, status=1)
    assert not server.writes
    published = invoke("publish", run.id, "--live")
    assert published["receipt"] == {"commit": COMMIT, "url": URL}
    assert invoke("publish", run.id, "--live") == published
    assert server.writes == ["/git/trees", "/git/commits", "/git/refs", "/pulls"]
    assert len(server.pulls) == 1 and server.pulls[0]["draft"]
    assert "openfix verify" in server.pulls[0]["body"]
    assert invoke("audit", run.id)["verified"]
