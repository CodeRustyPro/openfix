"""GitHub App boundary for one explicitly selected pilot repository."""

import base64
import hashlib
import hmac
import json
import re
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt
from pydantic import BaseModel, ConfigDict, Field, PositiveInt

LABEL = "openfix:fix"
MAX_FILE = 128 * 1024
MAX_RESPONSE = 2 * 1024 * 1024
type Tree = dict[str, str]


class GitHubError(Exception):
    """Publication may be retried after a transport or service failure."""


class GitHubDenied(GitHubError):
    """Authorization or content no longer matches. Invalidate approval."""


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True, extra="forbid", hide_input_in_errors=True)


class _Target(_Record):
    repo: str = Field(pattern=r"^[a-zA-Z0-9-]+/[a-zA-Z0-9_-][a-zA-Z0-9_.-]*$", max_length=160)
    repo_id: PositiveInt
    installation_id: PositiveInt


class Installation(_Target):
    app_id: PositiveInt


class Trigger(_Target):
    number: PositiveInt
    sender: str = Field(pattern=r"^[a-zA-Z0-9_-]+$", max_length=100)
    sender_id: PositiveInt
    revision: str = Field(min_length=1, max_length=100)


class Snapshot(_Record):
    trigger: Trigger
    title: str
    body: str
    base_ref: str
    base_sha: str
    files: dict[str, str]


class Receipt(_Record):
    commit: str
    url: str


def _require(ok: object, message: str) -> None:
    if not ok:
        raise GitHubDenied(message)


def _match(trigger: Trigger, installation: Installation) -> None:
    _require(
        trigger.repo == installation.repo
        and trigger.repo_id == installation.repo_id
        and trigger.installation_id == installation.installation_id,
        "Repository not allowed",
    )


def _open_issue(issue: dict) -> None:
    _require(issue["state"] == "open" and "pull_request" not in issue, "Expected an open issue")


def parse_webhook(
    raw: bytes, signature: str, event: str, secret: bytes, installation: Installation
) -> Trigger:
    expected = "sha256=" + hmac.digest(secret, raw, "sha256").hex()
    _require(
        secret
        and isinstance(signature, str)
        and signature.isascii()
        and hmac.compare_digest(signature, expected),
        "Invalid webhook signature",
    )
    _require(event == "issues" and len(raw) <= MAX_RESPONSE, "Unsupported webhook")
    try:
        payload = json.loads(raw.decode("utf-8"))
        issue = payload["issue"]
        sender = payload["sender"]
        _require(
            payload["action"] == "labeled"
            and payload["label"]["name"] == LABEL
            and sender["type"] == "User",
            "Unsupported trigger",
        )
        _open_issue(issue)
        trigger = Trigger(
            repo=payload["repository"]["full_name"],
            repo_id=payload["repository"]["id"],
            installation_id=payload["installation"]["id"],
            number=issue["number"],
            sender=sender["login"],
            sender_id=sender["id"],
            revision=issue["updated_at"],
        )
        _match(trigger, installation)
        return trigger
    except (KeyError, TypeError, ValueError, RecursionError):
        raise GitHubDenied("Invalid issue payload") from None


def _sha(value: Any) -> str:
    _require(
        isinstance(value, str) and re.fullmatch("[a-f0-9]{40}", value), "Invalid Git object ID"
    )
    return value


def _blob_id(content: bytes) -> str:
    return hashlib.sha1(
        f"blob {len(content)}\0".encode() + content, usedforsecurity=False
    ).hexdigest()


def _paths(paths: list[str]) -> None:
    _require(0 < len(paths) <= 64 and len(set(paths)) == len(paths), "Invalid source selection")
    for path in paths:
        _require(
            len(path) <= 200
            and re.fullmatch(r"(?:[A-Za-z_]\w*/)*[A-Za-z_]\w*\.py", path, re.ASCII),
            "Unsupported Python path",
        )


def _changes(snapshot: Snapshot, changes: dict[str, str]) -> None:
    test = f"tests/test_openfix_{snapshot.trigger.number}.py"
    _require(
        test in changes and test not in snapshot.files and len(changes) > 1,
        "Expected new regression test and source edits",
    )
    for path, text in changes.items():
        if path != test:
            name = path.split("/")[-1]
            _require(
                path in snapshot.files
                and not ({"test", "tests"} & set(path.split("/")))
                and not name.startswith("test_")
                and not name.endswith("_test.py")
                and name not in {"setup.py", "conftest.py", "noxfile.py", "test.py", "tests.py"}
                and text != snapshot.files[path],
                "Unexpected source edit",
            )
        _require(
            isinstance(text, str)
            and text.strip()
            and "\0" not in text
            and len(text.encode()) <= MAX_FILE,
            "Invalid file content",
        )


class _API:
    def __init__(self, client: httpx.Client, install: Installation, bearer: str):
        self.client = client
        self.install = install
        self.bearer = bearer
        self.root = f"/repos/{install.repo}"

    def request(
        self, token: str, path: str, data: dict | None = None, *, missing: bool = False
    ) -> Any:
        method = "GET" if data is None else "POST"
        with self.client.stream(
            method, path, headers={"Authorization": f"Bearer {token}"}, json=data
        ) as response:
            status = response.status_code
            if status == 404 and missing:
                return None
            if status != (200 if data is None else 201):
                if status == 403 and (
                    "retry-after" in response.headers
                    or response.headers.get("x-ratelimit-remaining") == "0"
                ):
                    raise GitHubError("GitHub rate limited the request")
                if status in (401, 403, 404, 409, 410, 422) or 300 <= status < 400:
                    raise GitHubDenied(f"GitHub refused the request ({status})")
                raise GitHubError(f"GitHub request failed ({status})")
            body = bytearray()
            for chunk in response.iter_bytes():
                body.extend(chunk)
                _require(len(body) <= MAX_RESPONSE, "GitHub response too large")
            result = json.loads(body)
            if not isinstance(result, (dict, list)):
                raise GitHubError("Malformed GitHub response")
            return result

    def token(self, permissions: dict[str, str]) -> str:
        result = self.request(
            self.bearer,
            f"/app/installations/{self.install.installation_id}/access_tokens",
            {"repository_ids": [self.install.repo_id], "permissions": permissions},
        )
        token = result["token"]
        _require(
            isinstance(token, str) and token and not re.search(r"\s", token),
            "Missing installation token",
        )
        return token

    def ref(self, token: str, branch: str, *, missing: bool = False) -> str | None:
        result = self.request(token, f"{self.root}/git/ref/heads/{branch}", missing=missing)
        if result is None:
            return None
        _require(
            result["ref"] == f"refs/heads/{branch}" and result["object"]["type"] == "commit",
            "Unexpected branch identity",
        )
        return _sha(result["object"]["sha"])

    def tree(self, token: str, tree_id: str) -> Tree:
        result = self.request(token, f"{self.root}/git/trees/{tree_id}?recursive=1")
        _require(
            result["sha"] == tree_id
            and result["truncated"] is False
            and len(result["tree"]) <= 1024,
            "Incomplete or oversized Git tree",
        )
        blobs = {}
        for entry in result["tree"]:
            if entry["type"] == "tree" and entry["mode"] == "040000":
                continue
            path = entry["path"]
            _require(
                entry["type"] == "blob" and entry["mode"] == "100644" and path not in blobs,
                "Unsupported file mode or duplicate path",
            )
            blobs[path] = _sha(entry["sha"])
        return blobs

    def snapshot(self, trigger: Trigger, paths: list[str]) -> tuple[Snapshot, str, Tree]:
        _match(trigger, self.install)
        _paths(paths)
        token = self.token({"contents": "read", "issues": "read"})
        repo = self.request(token, self.root)
        branch = repo["default_branch"]
        _require(
            repo["id"] == trigger.repo_id
            and repo["full_name"] == trigger.repo
            and re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9_./-]*", branch)
            and ".." not in branch
            and "/." not in branch
            and "//" not in branch,
            "Repository or default branch changed",
        )
        access = self.request(token, f"{self.root}/collaborators/{trigger.sender}/permission")
        user = access["user"]
        _require(
            user["id"] == trigger.sender_id
            and user["login"] == trigger.sender
            and user["type"] == "User"
            and access["permission"] in ("write", "admin", "maintain"),
            "Sender lacks write access",
        )
        issue = self.request(token, f"{self.root}/issues/{trigger.number}")
        _open_issue(issue)
        _require(
            issue["number"] == trigger.number
            and issue["updated_at"] == trigger.revision
            and any(label["name"] == LABEL for label in issue["labels"]),
            "Issue or label changed",
        )
        base = _sha(self.ref(token, branch))
        commit = self.request(token, f"{self.root}/git/commits/{base}")
        _require(commit["sha"] == base, "Base commit mismatch")
        tree_id = _sha(commit["tree"]["sha"])
        tree = self.tree(token, tree_id)
        _require(
            {p for p in tree if p.lower().endswith(".py")} == set(paths),
            "Python file selection differs from repository",
        )
        files = {}
        for path in paths:
            sha = tree[path]
            blob = self.request(token, f"{self.root}/git/blobs/{sha}")
            _require(blob["encoding"] == "base64" and blob["size"] <= MAX_FILE, "Unsupported blob")
            content = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
            _require(
                blob["size"] == len(content)
                and blob["sha"] == _blob_id(content) == sha
                and b"\0" not in content,
                "Blob mismatch",
            )
            files[path] = content.decode("utf-8")
        return (
            Snapshot(
                trigger=trigger,
                title=issue["title"],
                body=issue["body"] if issue["body"] is not None else "",
                base_ref=branch,
                base_sha=base,
                files=files,
            ),
            tree_id,
            tree,
        )

    def require_actions_disabled(self, ci_token: str) -> None:
        ci = self.request(ci_token, f"{self.root}/actions/permissions")
        _require(ci["enabled"] is False, "GitHub Actions must be disabled")

    def publish(
        self,
        snapshot: Snapshot,
        run_id: str,
        changes: dict[str, str],
        digest: str,
        summary: str,
        ci_token: str,
    ) -> Receipt:
        _require(
            re.fullmatch("[a-f0-9]{32}", run_id) and re.fullmatch("[a-f0-9]{64}", digest),
            "Invalid publication identity",
        )
        _changes(snapshot, changes)
        trigger = snapshot.trigger
        live, tree_id, tree = self.snapshot(trigger, list(snapshot.files))
        _require(live == snapshot, "Snapshot changed since approval")
        app = self.request(self.bearer, "/app")
        _require(app["id"] == self.install.app_id, "App identity mismatch")
        bot = f"{app['slug']}[bot]"
        self.require_actions_disabled(ci_token)
        token = self.token({"contents": "write", "pull_requests": "write"})
        branch = f"openfix/{run_id}"
        _require(branch != snapshot.base_ref, "Bot branch is the default branch")
        commit_id = self.ref(token, branch, missing=True)
        query = urlencode(
            {"head": f"{trigger.repo.split('/')[0]}:{branch}", "state": "all", "per_page": 2}
        )
        drafts = self.request(token, f"{self.root}/pulls?{query}")
        _require(
            isinstance(drafts, list) and (not drafts or (len(drafts) == 1 and commit_id)),
            "Ambiguous pull request history",
        )
        actor = {"name": bot, "email": f"{bot}@users.noreply.github.com", "date": trigger.revision}
        title = f"OpenFix proposal for issue #{trigger.number}"
        message = f"{title}\n\nRun {run_id}\nEvidence {digest}"
        body = f"AI-generated proposal by OpenFix. Requires maintainer review.\n\n{summary}\n\nRun `{run_id}`\nEvidence `{digest}`"
        expected = tree | {path: _blob_id(text.encode()) for path, text in changes.items()}
        create = commit_id is None
        if commit_id is None:
            entries = [
                {"path": path, "mode": "100644", "type": "blob", "content": text}
                for path, text in sorted(changes.items())
            ]
            result = self.request(
                token, f"{self.root}/git/trees", {"base_tree": tree_id, "tree": entries}
            )
            new_tree = _sha(result["sha"])
            result = self.request(
                token,
                f"{self.root}/git/commits",
                {
                    "message": message,
                    "tree": new_tree,
                    "parents": [snapshot.base_sha],
                    "author": actor,
                    "committer": actor,
                },
            )
            commit_id = _sha(result["sha"])
        commit = self.request(token, f"{self.root}/git/commits/{commit_id}")
        _require(
            commit["sha"] == commit_id
            and [p["sha"] for p in commit["parents"]] == [snapshot.base_sha]
            and commit["message"] == message
            and commit["author"] == actor
            and commit["committer"] == actor
            and self.tree(token, _sha(commit["tree"]["sha"])) == expected,
            "Bot commit or tree differs from approval",
        )
        if not drafts:
            _require(self.ref(token, snapshot.base_ref) == snapshot.base_sha, "Base branch changed")
            self.require_actions_disabled(ci_token)
        if create:
            self.request(
                token, f"{self.root}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit_id}
            )
        _require(self.ref(token, branch) == commit_id, "Bot branch changed")
        if drafts:
            pull = drafts[0]
        else:
            pull = self.request(
                token,
                f"{self.root}/pulls",
                {
                    "head": branch,
                    "base": snapshot.base_ref,
                    "title": title,
                    "body": body,
                    "draft": True,
                },
            )
        number = pull["number"]
        url = f"https://github.com/{trigger.repo}/pull/{number}"
        head, base = pull["head"], pull["base"]
        _require(
            type(number) is int
            and number > 0
            and pull["html_url"] == url
            and pull["draft"] is True
            and pull["state"] == "open"
            and pull["user"]["login"] == bot
            and pull["user"]["type"] == "Bot"
            and pull["body"] == body
            and pull["title"] == title
            and head["repo"]["id"] == base["repo"]["id"] == trigger.repo_id
            and head["ref"] == branch
            and head["sha"] == commit_id
            and base["ref"] == snapshot.base_ref
            and base["sha"] == snapshot.base_sha,
            "Draft pull request mismatch",
        )
        return Receipt(commit=commit_id, url=url)


class GitHub:
    def __init__(
        self,
        installation: Installation,
        private_key: bytes,
        *,
        ci_token: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ):
        self.installation = installation
        self._key = private_key
        self._ci = ci_token
        self._transport = transport

    @contextmanager
    def _api(self) -> Iterator[_API]:
        now = int(time.time())
        try:
            bearer = jwt.encode(
                {"iat": now - 60, "exp": now + 540, "iss": str(self.installation.app_id)},
                self._key,
                algorithm="RS256",
            )
            with httpx.Client(
                base_url="https://api.github.com",
                transport=self._transport,
                trust_env=False,
                follow_redirects=False,
                timeout=15,
                headers={
                    "Accept": "application/vnd.github+json",
                    "Accept-Encoding": "identity",
                    "X-GitHub-Api-Version": "2026-03-10",
                },
            ) as client:
                yield _API(client, self.installation, bearer)
        except (
            httpx.HTTPError,
            OSError,
            jwt.PyJWTError,
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            RecursionError,
        ):
            raise GitHubError("Invalid GitHub configuration, connection or response") from None

    def snapshot(self, trigger: Trigger, paths: list[str]) -> Snapshot:
        with self._api() as api:
            return api.snapshot(trigger, paths)[0]

    def publish(
        self,
        snapshot: Snapshot,
        run_id: str,
        changes: dict[str, str],
        evidence_digest: str,
        summary: str,
    ) -> Receipt:
        if not self._ci:
            raise GitHubDenied("Missing independent Actions read credential")
        with self._api() as api:
            return api.publish(snapshot, run_id, changes, evidence_digest, summary, self._ci)
