# Replay evidence on another machine

A bundle holds the original source, the frozen test, the fix and the recorded results. Replaying it repeats every check from scratch and compares the outcome. It does not need the run database, the model or GitHub.

You need the bundle, the same OpenFix version that created it, and the manifest digest. Get the digest from the maintainer or the draft pull request. A digest sent alongside the bundle proves nothing about who made it.

## With OpenFix installed

```bash
uv run openfix doctor --install-runtime
uv run openfix verify RUN_ID.tar.gz --digest MANIFEST
```

You can use `--public-key verifier.pub` instead of the digest if you already trust the maintainer's key.

## With the supervisor

`openfix-replay` is a small Go program that runs the same command with a deadline, bounded output and none of your environment variables except `PATH`. It accepts the result only if every required check is present. Build it with Go 1.27:

```bash
go -C supervisor build -o ../.openfix/openfix-replay .
```

### In a gVisor container

Use this on a Linux host for bundles you do not fully trust. The WebAssembly sandbox then runs inside a second one.

> This path has only been tested against a fake Docker command. Run the **OpenFix checks** workflow manually to test it on a real gVisor host first.

[Install gVisor](https://gvisor.dev/docs/user_guide/install/) and register `runsc` with Docker. Then build the image from the same OpenFix version and replay:

```bash
IMAGE=$(docker build --quiet --file supervisor/Dockerfile .)
.openfix/openfix-replay -image "$IMAGE" -digest MANIFEST RUN_ID.tar.gz
```

The container has no network, no added privileges, a read-only filesystem and an unprivileged user. It is limited to 2 CPUs, 2 GiB of memory and 512 processes. The supervisor never pulls an image and accepts only one pinned by digest. It first checks that `runsc` really starts gVisor, and stops if it does not. That check runs in a separate container that never sees the evidence. It is the only one that runs without Docker's system call filter, which would block it.

### Without a container

```bash
.openfix/openfix-replay -openfix .venv/bin/openfix -runtime .openfix/python.zip \
  -digest MANIFEST RUN_ID.tar.gz
```

Repository code still runs only in WebAssembly.

## Reading the result

Success prints one line of JSON and exits with status 0:

```json
{"verified":true,"manifest":"3bbf…47a2","isolation":"wasi","platform":"darwin/arm64","test":"tests.test_openfix_42.OpenFixRegression.test_issue_42","regressions":2,"seconds":7.894}
```

Anything else exits with status 1 and gives the reason. The default time limit is three minutes. Change it with `-timeout 10m`.

A verified replay means the recorded failure, fix and test results can be repeated. It does not mean the fix is correct in general.
