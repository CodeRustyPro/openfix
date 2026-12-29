package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"slices"
	"strings"
	"syscall"
	"time"
)

const (
	maxBundle   = 16 << 20
	maxOutput   = 1 << 20
	maxStderr   = 2 << 10
	stopTimeout = 15 * time.Second
	bundleName  = "bundle.tar.gz"
)

var (
	digestPattern = regexp.MustCompile(`^[a-f0-9]{64}$`)
	imagePattern  = regexp.MustCompile(`^(?:[a-z0-9][a-z0-9._/:-]*@)?sha256:[a-f0-9]{64}$`)
	errOutput     = errors.New("the replay exceeded its output limit")
)

type options struct {
	bundle, digest, image, openfix, runtime string
	timeout                                 time.Duration
}

type report struct {
	Verified    bool    `json:"verified"`
	Manifest    string  `json:"manifest"`
	Isolation   string  `json:"isolation"`
	Image       string  `json:"image,omitempty"`
	Platform    string  `json:"platform"`
	Test        string  `json:"test"`
	Regressions int     `json:"regressions"`
	Seconds     float64 `json:"seconds"`
}

func replay(ctx context.Context, opts options) (report, error) {
	if !digestPattern.MatchString(opts.digest) {
		return report{}, errors.New("supply the trusted manifest digest with -digest")
	}
	if (opts.image == "") == (opts.openfix == "") {
		return report{}, errors.New("choose either -image or -openfix")
	}
	started := time.Now()
	ctx, cancel := context.WithTimeout(ctx, opts.timeout)
	defer cancel()
	root, err := os.MkdirTemp("", "openfix-replay-")
	if err != nil {
		return report{}, err
	}
	defer os.RemoveAll(root)
	evidence, err := stage(opts.bundle, root)
	if err != nil {
		return report{}, err
	}

	result := report{
		Manifest: opts.digest,
		Image:    opts.image,
		Platform: runtime.GOOS + "/" + runtime.GOARCH,
	}
	var output []byte
	if opts.image != "" {
		result.Isolation = "wasi in gvisor"
		output, err = inContainer(ctx, opts, root, evidence)
	} else {
		result.Isolation = "wasi"
		output, err = onHost(ctx, opts, root, evidence)
	}
	result.Test, result.Regressions, err = check(output, err, opts.digest)
	if err != nil {
		return report{}, err
	}
	result.Verified = true
	result.Seconds = time.Since(started).Round(time.Millisecond).Seconds()
	return result, nil
}

// stage copies the bundle so nobody can change it during the replay. The container user can read
// the inner directory through its mount. The outer directory keeps other host users out.
func stage(bundle, root string) (string, error) {
	source, err := os.Open(bundle)
	if err != nil {
		return "", err
	}
	defer source.Close()
	data, err := io.ReadAll(io.LimitReader(source, maxBundle+1))
	if err != nil {
		return "", err
	}
	if len(data) > maxBundle {
		return "", errors.New("the bundle exceeds 16 MiB")
	}
	directory := filepath.Join(root, "evidence")
	path := filepath.Join(directory, bundleName)
	return directory, errors.Join(
		os.Mkdir(directory, 0o755),
		os.WriteFile(path, data, 0o444),
		os.Chmod(path, 0o444),
		os.Chmod(directory, 0o755),
	)
}

func onHost(ctx context.Context, opts options, root, evidence string) ([]byte, error) {
	openfix, err := exec.LookPath(opts.openfix)
	if err != nil {
		return nil, err
	}
	if openfix, err = filepath.Abs(openfix); err != nil {
		return nil, err
	}
	archive, err := filepath.Abs(opts.runtime)
	if err != nil {
		return nil, err
	}
	env := []string{"PATH=" + os.Getenv("PATH"), "HOME=" + root, "TMPDIR=" + root}
	return run(ctx, root, env, openfix, "--json", "--runtime", archive,
		"verify", filepath.Join(evidence, bundleName), "--digest", opts.digest)
}

func inContainer(ctx context.Context, opts options, root, evidence string) ([]byte, error) {
	if !imagePattern.MatchString(opts.image) {
		return nil, errors.New("pin the image as sha256:ID or NAME@sha256:DIGEST")
	}
	docker, err := exec.LookPath("docker")
	if err != nil {
		return nil, fmt.Errorf("isolation is unavailable: %w", err)
	}
	config := filepath.Join(root, "docker")
	if err := os.Mkdir(config, 0o700); err != nil {
		return nil, err
	}
	env := []string{"PATH=" + os.Getenv("PATH"), "DOCKER_CONFIG=" + config}

	container := func(option, entrypoint string, args ...string) ([]byte, error) {
		name := "openfix-replay-" + strings.ToLower(rand.Text())
		argv := append([]string{
			"run", "--rm", "--name=" + name, "--pull=never", "--log-driver=none",
			"--runtime=runsc", "--network=none", "--read-only", "--cap-drop=ALL",
			"--security-opt=no-new-privileges", "--user=65534:65534",
			"--cpus=2", "--memory=2g", "--memory-swap=2g", "--pids-limit=512",
			"--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
			option, "--entrypoint=" + entrypoint, opts.image,
		}, args...)
		output, err := run(ctx, root, env, docker, argv...)
		if err != nil {
			err = errors.Join(err, remove(ctx, root, env, docker, name))
		}
		return output, err
	}

	// The operator pins the image, so this catches a misconfigured runtime rather than a hostile one.
	// Docker's default seccomp profile blocks dmesg without CAP_SYSLOG. Only this container, which never
	// sees the evidence, runs without that profile.
	kernel, err := container("--security-opt=seccomp=unconfined", "dmesg")
	if err != nil {
		return nil, fmt.Errorf("isolation is unavailable: %w", err)
	}
	if !bytes.Contains(kernel, []byte("Starting gVisor")) {
		return nil, errors.New("isolation is unavailable: the runsc runtime did not start gVisor")
	}
	return container("--mount=type=bind,src="+evidence+",dst=/evidence,readonly",
		"openfix", "--json", "--runtime", "/opt/openfix/python.zip",
		"verify", "/evidence/"+bundleName, "--digest", opts.digest)
}

// remove stops a container that outlived its client. Killing the client alone leaves it running.
func remove(ctx context.Context, root string, env []string, docker, name string) error {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), stopTimeout)
	defer cancel()
	_, err := run(ctx, root, env, docker, "rm", "--force", name)
	if err == nil || strings.Contains(err.Error(), "No such container") {
		return nil
	}
	return fmt.Errorf("container %s may still be running: %w", name, err)
}

func run(ctx context.Context, dir string, env []string, name string, args ...string) ([]byte, error) {
	ctx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	stdout := capture{limit: maxOutput, overflow: func() { cancel(errOutput) }}
	stderr := capture{limit: maxStderr, overflow: func() {}}
	cmd := exec.CommandContext(ctx, name, args...)
	cmd.Dir, cmd.Env, cmd.Stdout, cmd.Stderr = dir, env, &stdout, &stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	cmd.Cancel = func() error { return syscall.Kill(-cmd.Process.Pid, syscall.SIGKILL) }
	cmd.WaitDelay = 5 * time.Second
	err := cmd.Run()
	if cause := context.Cause(ctx); cause != nil {
		return nil, cause
	}
	if err != nil && stderr.data.Len() > 0 {
		err = fmt.Errorf("%w: %q", err, stderr.data.String())
	}
	return stdout.data.Bytes(), err
}

type capture struct {
	data     bytes.Buffer
	limit    int
	overflow func()
}

func (c *capture) Write(p []byte) (int, error) {
	if room := c.limit - c.data.Len(); len(p) > room {
		c.data.Write(p[:room])
		c.overflow()
		return len(p), nil
	}
	return c.data.Write(p)
}

type testResult struct {
	ID     string `json:"test_id"`
	Status string `json:"status"`
}

type outcome struct {
	Error    string `json:"error"`
	Verified bool   `json:"verified"`
	Manifest string `json:"manifest"`
	Checks   struct {
		Original    testResult `json:"original"`
		Patched     testResult `json:"patched"`
		Regressions struct {
			Base      []testResult `json:"base"`
			Candidate []testResult `json:"candidate"`
		} `json:"regressions"`
	} `json:"checks"`
}

// check requires a complete result. A successful exit or a "verified" flag alone is not enough.
func check(output []byte, failure error, digest string) (string, int, error) {
	var got outcome
	malformed := json.Unmarshal(output, &got)
	if failure != nil {
		if malformed == nil && got.Error != "" {
			return "", 0, fmt.Errorf("openfix refused the replay: %q", got.Error)
		}
		return "", 0, failure
	}
	if malformed != nil {
		return "", 0, errors.New("the replay returned malformed output")
	}
	before, after, suite := got.Checks.Original, got.Checks.Patched, got.Checks.Regressions
	if !got.Verified || got.Manifest != digest || got.Error != "" ||
		before.ID == "" || before.Status != "failed" ||
		after != (testResult{before.ID, "passed"}) ||
		len(suite.Base) == 0 || !slices.Equal(suite.Base, suite.Candidate) ||
		slices.ContainsFunc(suite.Base, func(r testResult) bool { return r.ID == "" || r.Status != "passed" }) {
		return "", 0, errors.New("the replay did not establish every required check")
	}
	return before.ID, len(suite.Candidate), nil
}
