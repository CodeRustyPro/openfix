// Command openfix-replay repeats the checks in an OpenFix evidence bundle on another machine.
// Its start, run and stop commands work on a real repository inside one gVisor container.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"os"
	"os/signal"
	"slices"
	"syscall"
	"time"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if len(os.Args) > 1 && slices.Contains([]string{"start", "run", "stop"}, os.Args[1]) {
		if err := task(ctx, os.Args[1], os.Args[2:], os.Stdin, os.Stdout); err != nil {
			fmt.Fprintln(os.Stderr, "OpenFix task stopped.", err)
			stop()
			os.Exit(1)
		}
		return
	}

	var opts options
	flag.StringVar(&opts.digest, "digest", "", "manifest SHA-256 obtained separately from the bundle")
	flag.StringVar(&opts.image, "image", "", "replay image for gVisor, pinned as sha256:ID or NAME@sha256:DIGEST")
	flag.StringVar(&opts.openfix, "openfix", "", "local openfix executable, used instead of a container")
	flag.StringVar(&opts.runtime, "runtime", "", "CPython WASI zip for -openfix")
	flag.DurationVar(&opts.timeout, "timeout", 3*time.Minute, "limit for the whole replay")
	flag.Usage = func() {
		fmt.Fprintln(flag.CommandLine.Output(), "Usage: openfix-replay -digest SHA256 (-image IMAGE | -openfix PATH -runtime ZIP) BUNDLE")
		fmt.Fprintln(flag.CommandLine.Output(), "       openfix-replay start | run | stop  (add -h for details)")
		flag.PrintDefaults()
	}
	flag.Parse()
	if flag.NArg() != 1 {
		flag.Usage()
		os.Exit(2)
	}
	opts.bundle = flag.Arg(0)

	result, err := replay(ctx, opts)
	if err == nil {
		err = json.NewEncoder(os.Stdout).Encode(result)
	}
	if err != nil {
		if errors.Is(err, context.DeadlineExceeded) {
			err = fmt.Errorf("no result within %s", opts.timeout)
		}
		fmt.Fprintln(os.Stderr, "OpenFix replay stopped.", err)
		stop()
		os.Exit(1)
	}
}
