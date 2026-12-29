package main

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"os/exec"
	"regexp"
	"slices"
	"strings"
	"syscall"
	"time"
)

// keepAlive is the container's first process. It collects finished children and survives killAll.
const keepAlive = "while :; do sleep 3600 & wait; done"

var taskPattern = regexp.MustCompile(`^openfix-task-[a-z0-9]{26}$`)

type taskResult struct {
	ExitCode  int     `json:"exit_code"`
	TimedOut  bool    `json:"timed_out"`
	Truncated bool    `json:"truncated"`
	Output    string  `json:"output"`
	Seconds   float64 `json:"seconds"`
}

// task handles the start, run and stop commands. One container serves one attempt.
func task(ctx context.Context, action string, args []string, stdin io.Reader, stdout io.Writer) error {
	flags := flag.NewFlagSet(action, flag.ExitOnError)
	var image string
	var timeout time.Duration
	var input bool
	switch action {
	case "start":
		flags.StringVar(&image, "image", "", "task image, pinned as sha256:ID or NAME@sha256:DIGEST")
	case "run":
		flags.DurationVar(&timeout, "timeout", 10*time.Minute, "limit for the command")
		flags.BoolVar(&input, "stdin", false, "pass standard input to the command")
	}
	flags.Parse(args)
	name, command := flags.Arg(0), flags.Args()
	switch {
	case action == "start" && len(command) != 0:
		return errors.New("usage: openfix-replay start -image IMAGE")
	case action == "run" && (len(command) < 2 || timeout <= 0):
		return errors.New("usage: openfix-replay run [-timeout 10m] [-stdin] CONTAINER COMMAND...")
	case action == "stop" && len(command) != 1:
		return errors.New("usage: openfix-replay stop CONTAINER")
	case action != "start" && !taskPattern.MatchString(name):
		return errors.New("name a container that start returned")
	}

	root, err := os.MkdirTemp("", "openfix-task-")
	if err != nil {
		return err
	}
	defer os.RemoveAll(root)
	client, err := newDocker(root)
	if err != nil {
		return err
	}
	switch action {
	case "start":
		if name, err = client.start(ctx, image); err == nil {
			_, err = fmt.Fprintln(stdout, name)
		}
		return err
	case "stop":
		return client.remove(ctx, name)
	}
	if !input {
		stdin = nil
	}
	result, err := client.execute(ctx, name, stdin, timeout, command[1:]...)
	if err != nil {
		return err
	}
	return json.NewEncoder(stdout).Encode(result)
}

// start leaves a container running. Its files are writable and last until it is removed.
func (d docker) start(ctx context.Context, image string) (string, error) {
	if err := d.checkIsolation(ctx, image); err != nil {
		return "", err
	}
	name := "openfix-task-" + strings.ToLower(rand.Text())
	if _, err := d.client(ctx, slices.Concat([]string{"run", "--detach", "--rm", "--name=" + name}, confined,
		[]string{"--env=HOME=/tmp", "--entrypoint=/bin/sh", image, "-c", keepAlive})...); err != nil {
		return "", errors.Join(err, d.remove(ctx, name))
	}
	return name, nil
}

// execute runs one command in a started container. A command that must stop is killed inside the
// container, because killing the Docker client would leave it running.
func (d docker) execute(ctx context.Context, name string, stdin io.Reader, timeout time.Duration, command ...string) (taskResult, error) {
	limited, cancel := context.WithTimeout(ctx, timeout)
	defer cancel()
	var output excerpt
	args := []string{"exec"}
	if stdin != nil {
		args = append(args, "--interactive")
	}
	cmd := exec.CommandContext(limited, d.path, slices.Concat(args, []string{name}, command)...)
	cmd.Dir, cmd.Env, cmd.Stdin, cmd.Stdout, cmd.Stderr = d.root, d.env, stdin, &output, &output
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	var stopped bool
	var killed error
	cmd.Cancel = func() error {
		stopped, killed = true, d.killAll(ctx, name)
		return killed
	}
	// The client ends by itself once its command is dead. If it does not, the kill did not work.
	cmd.WaitDelay = stopTimeout
	started := time.Now()
	err := cmd.Run()
	result := taskResult{Seconds: time.Since(started).Round(time.Millisecond).Seconds()}
	if cmd.ProcessState == nil {
		return taskResult{}, err
	}
	result.ExitCode = cmd.ProcessState.ExitCode()
	result.Output, result.Truncated = output.text()

	if result.ExitCode < 0 || killed != nil {
		return taskResult{}, errors.Join(errors.New("the command could not be stopped, so its container was removed"),
			killed, d.remove(ctx, name))
	}
	if ctx.Err() != nil {
		return taskResult{}, ctx.Err()
	}
	if result.TimedOut = stopped; !stopped && result.ExitCode != 0 {
		// Docker reports its own failures with the same exit codes as a failing command.
		if state, err := d.client(ctx, "inspect", "--format={{.State.Running}}", name); err != nil || strings.TrimSpace(string(state)) != "true" {
			return taskResult{}, errors.Join(errors.New("the container is not running"), err)
		}
	}
	return result, nil
}

// excerpt keeps the start and end of long output. Test summaries come last.
type excerpt struct {
	head, tail []byte
	total      int
}

func (e *excerpt) Write(p []byte) (int, error) {
	const half = maxOutput / 2
	e.total += len(p)
	room := min(half-len(e.head), len(p))
	e.head = append(e.head, p[:room]...)
	e.tail = append(e.tail, p[room:]...)
	if len(e.tail) > 2*half {
		e.tail = append([]byte(nil), e.tail[len(e.tail)-half:]...)
	}
	return len(p), nil
}

func (e *excerpt) text() (string, bool) {
	if e.total <= maxOutput {
		return string(e.head) + string(e.tail), false
	}
	tail := e.tail[len(e.tail)-maxOutput/2:]
	return fmt.Sprintf("%s\n[... %d bytes cut ...]\n%s", e.head, e.total-len(e.head)-len(tail), tail), true
}

// killAll ends every process in the container except its first one, including any that detached.
func (d docker) killAll(ctx context.Context, name string) error {
	ctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), stopTimeout)
	defer cancel()
	_, err := d.client(ctx, "exec", name, "/bin/sh", "-c", "kill -9 -1")
	return err
}
