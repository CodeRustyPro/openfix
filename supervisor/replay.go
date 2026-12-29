package main

import (
	"context"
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
	"time"
)

const (
	maxBundle  = 16 << 20
	bundleName = "bundle.tar.gz"
)

var digestPattern = regexp.MustCompile(`^[a-f0-9]{64}$`)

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
	client, err := newDocker(root)
	if err != nil {
		return nil, err
	}
	if err := client.checkIsolation(ctx, opts.image); err != nil {
		return nil, err
	}
	return client.once(ctx, opts.image, "--mount=type=bind,src="+evidence+",dst=/evidence,readonly",
		"openfix", "--json", "--runtime", "/opt/openfix/python.zip",
		"verify", "/evidence/"+bundleName, "--digest", opts.digest)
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
