package main

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

var (
	digest = strings.Repeat("a", 64)
	image  = "sha256:" + strings.Repeat("b", 64)
)

const valid = `{"verified":true,"manifest":"DIGEST","checks":{` +
	`"original":{"test_id":"t.New.test_issue_1","status":"failed"},` +
	`"patched":{"test_id":"t.New.test_issue_1","status":"passed"},` +
	`"regressions":{"base":[{"test_id":"t.Old.test_a","status":"passed"}],` +
	`"candidate":[{"test_id":"t.Old.test_a","status":"passed"}]}}}`

func result() string { return strings.Replace(valid, "DIGEST", digest, 1) }

func script(t *testing.T, name, body string) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), name)
	if err := os.WriteFile(path, []byte("#!/bin/sh\n"+body), 0o755); err != nil {
		t.Fatal(err)
	}
	return path
}

func bundle(t *testing.T) string {
	t.Helper()
	path := filepath.Join(t.TempDir(), "run.tar.gz")
	if err := os.WriteFile(path, []byte("evidence"), 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// fakeDocker logs each call and answers the gVisor probe, the replay and the removal separately.
func fakeDocker(t *testing.T, probe, verify string) (calls func() []string) {
	t.Helper()
	log := filepath.Join(t.TempDir(), "calls")
	docker := script(t, "docker", `echo "$* config=$DOCKER_CONFIG token=$DUMMY_TOKEN" >> '`+log+`'
case "$*" in
rm*) exit 0 ;;
*--entrypoint=dmesg*) `+probe+` ;;
*) `+verify+` ;;
esac
`)
	t.Setenv("PATH", filepath.Dir(docker)+":"+os.Getenv("PATH"))
	t.Setenv("DUMMY_TOKEN", "leaked")
	return func() []string {
		data, _ := os.ReadFile(log)
		return strings.Split(strings.TrimSpace(string(data)), "\n")
	}
}

const booted = `echo '[    0.000000] Starting gVisor...'`

func TestContainerReplayIsConfined(t *testing.T) {
	calls := fakeDocker(t, booted, "echo '"+result()+"'")
	got, err := replay(t.Context(), options{bundle: bundle(t), digest: digest, image: image, timeout: time.Minute})
	if err != nil {
		t.Fatal(err)
	}
	if !got.Verified || got.Manifest != digest || got.Regressions != 1 || got.Isolation != "wasi in gvisor" {
		t.Fatalf("unexpected report %+v", got)
	}
	log := calls()
	if len(log) != 2 {
		t.Fatalf("expected a probe and a replay, got %q", log)
	}
	for _, call := range log {
		for _, flag := range []string{
			"--pull=never", "--runtime=runsc", "--network=none", "--read-only", "--cap-drop=ALL",
			"--security-opt=no-new-privileges", "--user=65534:65534", "--memory=2g", "--memory-swap=2g",
			"--cpus=2", "--pids-limit=512", image,
		} {
			if !strings.Contains(call, flag) {
				t.Errorf("missing %s in %s", flag, call)
			}
		}
		if !strings.HasSuffix(call, "/docker token=") {
			t.Errorf("host environment or Docker credentials reached the client: %s", call)
		}
	}
	if !strings.Contains(log[1], "verify /evidence/bundle.tar.gz --digest "+digest) {
		t.Errorf("the replay does not pin the digest: %s", log[1])
	}
}

func TestOnlyTheProbeRunsWithoutSeccomp(t *testing.T) {
	calls := fakeDocker(t, booted, "echo '"+result()+"'")
	if _, err := replay(t.Context(), options{bundle: bundle(t), digest: digest, image: image, timeout: time.Minute}); err != nil {
		t.Fatal(err)
	}
	log := calls()
	if len(log) != 2 {
		t.Fatalf("expected a probe and a replay, got %q", log)
	}
	probe, evidence := log[0], log[1]
	if !strings.Contains(probe, "--entrypoint=dmesg") || !strings.Contains(probe, "--security-opt=seccomp=unconfined") {
		t.Errorf("the probe cannot read the kernel log: %s", probe)
	}
	if strings.Contains(probe, "evidence") || strings.Contains(probe, "--mount") {
		t.Errorf("the probe can see the evidence: %s", probe)
	}
	if !strings.Contains(evidence, "--entrypoint=openfix") || !strings.Contains(evidence, ",dst=/evidence,readonly") {
		t.Errorf("the replay has no read-only evidence: %s", evidence)
	}
	if strings.Count(evidence, "--runtime") != 2 || !strings.Contains(evidence, "--runtime=runsc ") {
		t.Errorf("the evidence container does not use runsc alone: %s", evidence)
	}
	for _, weaker := range []string{"seccomp", "unconfined", "--privileged", "--cap-add"} {
		if strings.Contains(evidence, weaker) {
			t.Errorf("the evidence container has %s: %s", weaker, evidence)
		}
	}
}

func TestContainerFailsClosed(t *testing.T) {
	for name, test := range map[string]struct{ probe, verify, want string }{
		"no runsc":     {"echo 'unknown or invalid runtime name: runsc' >&2; exit 125", "echo '" + result() + "'", "isolation is unavailable"},
		"other kernel": {"echo 'Linux version 6.8'", "echo '" + result() + "'", "did not start gVisor"},
		"refused":      {booted, `echo '{"error":"Evidence digest changed"}'; exit 1`, "Evidence digest changed"},
		"crash":        {booted, "echo '" + result() + "'; exit 137", "exit status 137"},
	} {
		t.Run(name, func(t *testing.T) {
			calls := fakeDocker(t, test.probe, test.verify)
			_, err := replay(t.Context(), options{bundle: bundle(t), digest: digest, image: image, timeout: time.Minute})
			if err == nil || !strings.Contains(err.Error(), test.want) {
				t.Fatalf("got %v, want %q", err, test.want)
			}
			if strings.Contains(test.want, "gVisor") || strings.Contains(test.want, "isolation") {
				if log := strings.Join(calls(), "\n"); strings.Contains(log, "--entrypoint=openfix") {
					t.Fatalf("evidence ran without isolation: %s", log)
				}
			}
		})
	}
}

func TestTimeoutRemovesTheContainer(t *testing.T) {
	calls := fakeDocker(t, booted, "sleep 60")
	started := time.Now()
	_, err := replay(t.Context(), options{bundle: bundle(t), digest: digest, image: image, timeout: time.Second})
	if !errors.Is(err, context.DeadlineExceeded) || time.Since(started) > 20*time.Second {
		t.Fatalf("got %v after %s", err, time.Since(started))
	}
	log := calls()
	last := log[len(log)-1]
	name := strings.TrimPrefix(strings.Fields(log[1])[2], "--name=")
	if !strings.HasPrefix(last, "rm --force "+name+" ") {
		t.Fatalf("container %s was not removed: %s", name, last)
	}
}

func TestStoppingKillsEveryLocalProcess(t *testing.T) {
	pidfile := filepath.Join(t.TempDir(), "pid")
	openfix := script(t, "openfix", "sleep 60 &\necho $! > '"+pidfile+"'\nwait\n")
	_, err := replay(t.Context(), options{bundle: bundle(t), digest: digest, openfix: openfix, timeout: time.Second})
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatal(err)
	}
	data, err := os.ReadFile(pidfile)
	if err != nil {
		t.Fatal(err)
	}
	pid, err := strconv.Atoi(strings.TrimSpace(string(data)))
	if err != nil {
		t.Fatal(err)
	}
	for range 50 {
		if errors.Is(syscall.Kill(pid, 0), syscall.ESRCH) {
			return
		}
		time.Sleep(20 * time.Millisecond)
	}
	t.Fatalf("process %d survived", pid)
}

func TestOutputIsBounded(t *testing.T) {
	openfix := script(t, "openfix", "exec yes\n")
	_, err := replay(t.Context(), options{bundle: bundle(t), digest: digest, openfix: openfix, timeout: 30 * time.Second})
	if !errors.Is(err, errOutput) {
		t.Fatal(err)
	}
}

func TestInputsAreCheckedBeforeAnythingRuns(t *testing.T) {
	openfix := script(t, "openfix", "echo '"+result()+"'\n")
	large := filepath.Join(t.TempDir(), "large")
	if err := os.WriteFile(large, make([]byte, maxBundle+1), 0o600); err != nil {
		t.Fatal(err)
	}
	for name, opts := range map[string]options{
		"no digest":      {bundle: bundle(t), openfix: openfix},
		"no isolation":   {bundle: bundle(t), digest: digest},
		"both":           {bundle: bundle(t), digest: digest, openfix: openfix, image: image},
		"unpinned image": {bundle: bundle(t), digest: digest, image: "openfix-replay:latest"},
		"image is flag":  {bundle: bundle(t), digest: digest, image: "--privileged"},
		"missing bundle": {bundle: "missing", digest: digest, openfix: openfix},
		"large bundle":   {bundle: large, digest: digest, openfix: openfix},
	} {
		t.Run(name, func(t *testing.T) {
			calls := fakeDocker(t, booted, "echo '"+result()+"'")
			opts.timeout = time.Minute
			if got, err := replay(t.Context(), opts); err == nil {
				t.Fatalf("accepted %+v", got)
			}
			if log := calls(); log[0] != "" {
				t.Fatalf("ran %q", log)
			}
		})
	}
}

func TestIncompleteResultsAreRefused(t *testing.T) {
	if _, count, err := check([]byte(result()), nil, digest); err != nil || count != 1 {
		t.Fatal(count, err)
	}
	for name, change := range map[string][2]string{
		"not verified":      {`"verified":true`, `"verified":false`},
		"another manifest":  {digest, strings.Repeat("c", 64)},
		"base passed":       {`"status":"failed"`, `"status":"passed"`},
		"another test":      {`"patched":{"test_id":"t.New`, `"patched":{"test_id":"t.Other`},
		"lost regression":   {`"candidate":[{"test_id":"t.Old.test_a","status":"passed"}]`, `"candidate":[]`},
		"no regressions":    {`"base":[{"test_id":"t.Old.test_a","status":"passed"}],"candidate":[{"test_id":"t.Old.test_a","status":"passed"}]`, `"base":[],"candidate":[]`},
		"failed regression": {`"base":[{"test_id":"t.Old.test_a","status":"passed"}],"candidate":[{"test_id":"t.Old.test_a","status":"passed"}]`, `"base":[{"test_id":"t.Old.test_a","status":"failed"}],"candidate":[{"test_id":"t.Old.test_a","status":"failed"}]`},
		"error reported":    {`{"verified"`, `{"error":"x","verified"`},
		"trailing output":   {`]}}}`, `]}}} extra`},
	} {
		t.Run(name, func(t *testing.T) {
			changed := strings.Replace(result(), change[0], change[1], 1)
			if changed == result() {
				t.Fatal("the case did not change the result")
			}
			if _, _, err := check([]byte(changed), nil, digest); err == nil {
				t.Fatal("accepted")
			}
		})
	}
}
