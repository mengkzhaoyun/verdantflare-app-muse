package core

import (
	"bytes"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

// Exit without Store.Close or test cleanup at the handoff and between outputs.
// The child inherits no browser, service or account credentials from the host.
func TestProcessLoss(t *testing.T) {
	ctx := t.Context()
	r := request(Image, "restart")
	data := []byte("original")
	if phase := os.Getenv("MUSE_CORE_CHILD_PHASE"); phase != "" {
		s := database(t, "crash.db")
		switch phase {
		case "claim":
			must(t, s.SetGrant(ctx, r.Org, r.Account, r.Media, true))
			start(t, s, r)
		case "partial":
			c, e := s.ByKey(ctx, r.Scope, r.Key)
			must(t, e)
			b := bind(r, c)
			must(t, s.RecordReceipt(ctx, b, "fixture", ""))
			must(t, s.Manifest(ctx, b, "fixture", []Original{original(Image, data), original(Image, []byte("second"))}))
			must(t, s.Deliver(ctx, b, "fixture", 0, data))
		default:
			t.Fatal("bad phase")
		}
		os.Exit(23)
	}
	dir := t.TempDir()
	exe, e := os.Executable()
	must(t, e)
	for _, phase := range []string{"claim", "partial"} {
		cmd := exec.CommandContext(ctx, exe, "-test.run=^TestProcessLoss$")
		cmd.Dir = dir
		cmd.Env = []string{"MUSE_CORE_CHILD_PHASE=" + phase, "SystemRoot=" + os.Getenv("SystemRoot"), "TMP=" + dir, "TEMP=" + dir, "TMPDIR=" + dir}
		output, err := cmd.CombinedOutput()
		var exit *exec.ExitError
		if !errors.As(err, &exit) || exit.ExitCode() != 23 {
			t.Fatalf("%v %s", err, output)
		}
		s := database(t, filepath.Join(dir, "crash.db"))
		active, e := s.Pending(ctx, r.Scope)
		must(t, e)
		if len(active) != 1 || active[0].DomainTask != r.DomainTask {
			t.Fatal(active)
		}
		other := r.Scope
		other.User = "another"
		hidden, e := s.Pending(ctx, other)
		must(t, e)
		if len(hidden) > 0 {
			t.Fatal(hidden)
		}
		_, e = s.Claim(ctx, r)
		expect(t, e, ErrState)
		if phase == "claim" {
			if active[0].State != Unknown {
				t.Fatal(active)
			}
		} else {
			if active[0].State != Collecting || active[0].Job != "fixture" {
				t.Fatal(active)
			}
			c, err := s.Get(ctx, r.Scope, active[0].ID)
			must(t, err)
			b := c.Binding(r.Scope)
			must(t, s.CollectionFailed(ctx, b, "fixture"))
			missing, e := s.Missing(ctx, r.Scope, b.ID)
			must(t, e)
			if len(missing) != 1 || missing[0] != 1 {
				t.Fatal(missing)
			}
			must(t, s.Restore(ctx, b, "fixture", 1, []byte("second")))
			_, got, e := s.Read(ctx, r.Scope, b.ID, 0)
			must(t, e)
			if !bytes.Equal(got, data) {
				t.Fatal("first output changed")
			}
			active, e = s.Pending(ctx, r.Scope)
			must(t, e)
			if len(active) != 0 {
				t.Fatal(active)
			}
		}
		must(t, s.Close())
	}
}
