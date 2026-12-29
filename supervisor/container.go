package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"
)

const (
	maxOutput = 1 << 20
	maxStderr = 2 << 10
)

var (
	stopTimeout  = 15 * time.Second
	imagePattern = regexp.MustCompile(`^(?:[a-z0-9][a-z0-9._/:-]*@)?sha256:[a-f0-9]{64}$`)
	errOutput    = errors.New("the output limit was exceeded")
)

// confined applies to every container.
var confined = []string{
	"--pull=never", "--log-driver=none", "--runtime=runsc", "--network=none", "--cap-drop=ALL",
	"--security-opt=no-new-privileges", "--user=65534:65534",
	"--cpus=2", "--memory=2g", "--memory-swap=2g", "--pids-limit=512",
	"--tmpfs=/tmp:rw,noexec,nosuid,nodev,size=256m,mode=1777",
}

// docker runs the Docker client without the caller's credentials or environment.
type docker struct {
	path, root string
	env        []string
}

func newDocker(root string) (docker, error) {
	path, err := exec.LookPath("docker")
	if err != nil {
		return docker{}, fmt.Errorf("isolation is unavailable: %w", err)
	}
	config := filepath.Join(root, "docker")
	if err := os.Mkdir(config, 0o700); err != nil {
		return docker{}, err
	}
	return docker{path, root, []string{"PATH=" + os.Getenv("PATH"), "DOCKER_CONFIG=" + config}}, nil
}

func (d docker) client(ctx context.Context, args ...string) ([]byte, error) {
	return run(ctx, d.root, d.env, d.path, args...)
}

// once runs a single command in a read-only container and waits for it.
func (d docker) once(ctx context.Context, image, option, entrypoint string, args ...string) ([]byte, error) {
	name := "openfix-replay-" + strings.ToLower(rand.Text())
	output, err := d.client(ctx, slices.Concat([]string{"run", "--rm", "--name=" + name}, confined,
		[]string{"--read-only", option, "--entrypoint=" + entrypoint, image}, args)...)
	if err != nil {
		err = errors.Join(err, d.remove(ctx, name))
	}
	return output, err
}

// checkIsolation stops unless runsc really starts gVisor.
func (d docker) checkIsolation(ctx context.Context, image string) error {
	if !imagePattern.MatchString(image) {
		return errors.New("pin the image as sha256:ID or NAME@sha256:DIGEST")
	}
	// The operator pins the image, so this catches a misconfigured runtime rather than a hostile one.
	// Docker's default seccomp profile blocks dmesg without CAP_SYSLOG. Only this container, which never
	// sees evidence or a task, runs without that profile.
	kernel, err := d.once(ctx, image, "--security-opt=seccomp=unconfined", "dmesg")
	if err != nil {
		return fmt.Errorf("isolation is unavailable: %w", err)
	}
	if !bytes.Contains(kernel, []byte("Starting gVisor")) {
		return errors.New("isolation is unavailable: the runsc runtime did not start gVisor")
	}
	return nil
}

// remove stops a container that outlived its client. Killing the client alone leaves it running.
func (d docker) remove(ctx context.Context, name string) error {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), stopTimeout)
	defer cancel()
	_, err := d.client(ctx, "rm", "--force", name)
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
