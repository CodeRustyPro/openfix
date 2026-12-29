package main

import (
	"bytes"
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

const taskName = "openfix-task-abcdefghijklmnopqrstuvwxyz"

// taskDocker logs each call and answers the kill, other commands and the state check separately.
func taskDocker(t *testing.T, kill, command, state string) (docker, func() []string) {
	t.Helper()
	calls := filepath.Join(t.TempDir(), "calls")
	fake := script(t, "docker", `echo "$*" >> '`+calls+`'
case "$*" in
*--entrypoint=dmesg*) `+booted+` ;;
*"kill -9 -1") `+kill+` ;;
exec*) `+command+` ;;
inspect*) `+state+` ;;
esac
`)
	t.Setenv("PATH", filepath.Dir(fake)+":"+os.Getenv("PATH"))
	client, err := newDocker(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	return client, func() []string {
		data, _ := os.ReadFile(calls)
		return strings.Split(strings.TrimSpace(string(data)), "\n")
	}
}

func TestTaskContainerIsConfined(t *testing.T) {
	client, calls := taskDocker(t, "", "", "")
	name, err := client.start(t.Context(), image)
	if err != nil || !taskPattern.MatchString(name) {
		t.Fatal(name, err)
	}
	log := calls()
	if len(log) != 2 || !strings.Contains(log[0], "--entrypoint=dmesg") {
		t.Fatalf("expected a gVisor check and a start, got %q", log)
	}
	for _, flag := range []string{
		"--detach", "--name=" + name + " ", "--pull=never", "--runtime=runsc", "--network=none", "--cap-drop=ALL",
		"--security-opt=no-new-privileges", "--user=65534:65534", "--memory=2g", "--pids-limit=512", image,
	} {
		if !strings.Contains(log[1], flag) {
			t.Errorf("missing %s in %s", flag, log[1])
		}
	}
	for _, weaker := range []string{"seccomp", "--privileged", "--cap-add", "--mount", "--volume"} {
		if strings.Contains(log[1], weaker) {
			t.Errorf("the task container has %s: %s", weaker, log[1])
		}
	}
}

func TestCommandKeepsItsExitCodeOutputAndInput(t *testing.T) {
	client, calls := taskDocker(t, "", "cat; echo problem >&2; exit 3", "echo true")
	got, err := client.execute(t.Context(), taskName, strings.NewReader("patch\n"), time.Minute, "git", "apply", "-")
	if err != nil || got.ExitCode != 3 || got.TimedOut || got.Output != "patch\nproblem\n" {
		t.Fatalf("got %+v, %v", got, err)
	}
	if log := calls(); log[0] != "exec --interactive "+taskName+" git apply -" {
		t.Fatalf("ran %q", log)
	}
}

func TestTimedOutCommandIsKilledInsideTheContainer(t *testing.T) {
	dead := filepath.Join(t.TempDir(), "dead")
	client, calls := taskDocker(t, "touch '"+dead+"'",
		"echo started; while [ ! -e '"+dead+"' ]; do sleep 0.05; done; exit 137", "echo true")
	got, err := client.execute(t.Context(), taskName, nil, time.Second, "pytest")
	if err != nil || !got.TimedOut || got.ExitCode != 137 || got.Output != "started\n" {
		t.Fatalf("got %+v, %v", got, err)
	}
	if log := calls(); len(log) != 2 || log[1] != "exec "+taskName+" /bin/sh -c kill -9 -1" {
		t.Fatalf("expected a kill inside the container and nothing else, got %q", log)
	}
}

func TestCommandThatCannotBeKilledLosesItsContainer(t *testing.T) {
	stopTimeout = 300 * time.Millisecond
	t.Cleanup(func() { stopTimeout = 15 * time.Second })
	for name, kill := range map[string]string{"kill fails": "exit 1", "kill has no effect": "exit 0"} {
		t.Run(name, func(t *testing.T) {
			client, calls := taskDocker(t, kill, "exec sleep 60", "echo true")
			_, err := client.execute(t.Context(), taskName, nil, 300*time.Millisecond, "pytest")
			if err == nil || !strings.Contains(err.Error(), "could not be stopped") {
				t.Fatal(err)
			}
			if log := calls(); log[len(log)-1] != "rm --force "+taskName {
				t.Fatalf("the container was kept: %q", log)
			}
		})
	}
}

func TestLongOutputIsCutAndTheContainerKept(t *testing.T) {
	client, calls := taskDocker(t, "", "echo first; head -c 3000000 /dev/zero | tr '\\0' x; echo; echo last; exit 1", "echo true")
	got, err := client.execute(t.Context(), taskName, nil, time.Minute, "pytest")
	if err != nil || !got.Truncated || got.TimedOut || got.ExitCode != 1 {
		t.Fatalf("got exit %d, truncated %t, %v", got.ExitCode, got.Truncated, err)
	}
	if !strings.HasPrefix(got.Output, "first\nx") || !strings.HasSuffix(got.Output, "x\nlast\n") ||
		!strings.Contains(got.Output, "\n[... 1951436 bytes cut ...]\n") || len(got.Output) > maxOutput+100 {
		t.Fatalf("kept %d bytes: %q ... %q", len(got.Output), got.Output[:20], got.Output[len(got.Output)-20:])
	}
	if log := strings.Join(calls(), "\n"); strings.Contains(log, "kill") || strings.Contains(log, "rm ") {
		t.Fatalf("the command or its container was stopped: %s", log)
	}
}

func TestOutputAtTheLimitIsWhole(t *testing.T) {
	for _, size := range []int{0, 1, maxOutput/2 + 1, maxOutput, maxOutput + 1, 5 * maxOutput} {
		var got excerpt
		for left := size; left > 0; left -= 7000 {
			got.Write(bytes.Repeat([]byte("x"), min(left, 7000)))
		}
		text, cut := got.text()
		if cut != (size > maxOutput) || strings.Count(text, "x") != min(size, maxOutput) {
			t.Errorf("%d bytes: cut %t, kept %d", size, cut, strings.Count(text, "x"))
		}
	}
}

func TestLostContainerIsNotAFailingCommand(t *testing.T) {
	client, _ := taskDocker(t, "", "echo 'No such container' >&2; exit 1", "exit 1")
	if got, err := client.execute(t.Context(), taskName, nil, time.Minute, "pytest"); err == nil {
		t.Fatalf("reported %+v", got)
	}
}

func TestTaskCommands(t *testing.T) {
	_, calls := taskDocker(t, "", "echo ran", "echo true")
	for _, args := range [][]string{
		{"start", "-image", "param:latest"}, {"run", taskName}, {"run", "postgres", "ls"}, {"stop", "postgres"}, {"stop"},
	} {
		if err := task(t.Context(), args[0], args[1:], nil, &bytes.Buffer{}); err == nil {
			t.Errorf("accepted %q", args)
		}
	}
	if log := calls(); log[0] != "" {
		t.Fatalf("ran %q", log)
	}
	var out bytes.Buffer
	if err := task(t.Context(), "run", []string{taskName, "pytest", "-rA"}, nil, &out); err != nil {
		t.Fatal(err)
	}
	var got taskResult
	if err := json.Unmarshal(out.Bytes(), &got); err != nil || got.Output != "ran\n" || got.ExitCode != 0 {
		t.Fatal(out.String(), err)
	}
	if err := task(t.Context(), "stop", []string{taskName}, nil, &out); err != nil {
		t.Fatal(err)
	}
	if log := calls(); log[0] != "exec "+taskName+" pytest -rA" || log[1] != "rm --force "+taskName {
		t.Fatalf("ran %q", log)
	}
}
