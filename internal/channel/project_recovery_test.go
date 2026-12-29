package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestRecoverProjectImageByCall(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 90*time.Second)
	defer cancel()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	const proof = "2183e51b628725b7f9e177be0575704c03cf625a6a8002ade381f7bb1bb2bb66"
	raw, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
	account := "muse_" + digest(raw)
	path := filepath.Join(t.TempDir(), "ledger.db")
	db, err := core.Open(ctx, path)
	must(t, err)
	defer db.Close()
	must(t, db.BindDesktopAccount(ctx, sc, proof))
	must(t, db.SetGrant(ctx, sc.Org, account, core.Image, true))
	base, ref := []byte("source"), []byte("ref")
	input := core.ProjectInput{Revision: "00000000-0000-4000-8000-000000000004", Artifact: "vfa1_00000000-0000-7000-8000-000000000001", SHA256: digest(base),
		References: []core.Reference{{Artifact: "vfa1_00000000-0000-7000-8000-000000000002", SHA256: digest(ref)}}}
	in := intent{1, "task", "socket", account, "muse-image-2", "edit", digest([]byte("original"))}
	p := Principal{sc, core.Image}
	req := in.request(p)
	req.Import = &input
	call, err := db.Enqueue(ctx, req)
	must(t, err)
	trace := core.WebsiteTrace{Thread: "thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: "call_" + strings.Repeat("1", 32)}
	web := interruptedWebsite{newOfflineWebsite(req, call.ID, trace.Job, "image/webp"), trace}
	refs := []core.ReferenceData{{Artifact: input.References[0].Artifact, Data: ref}}
	if e := db.DispatchWebsite(ctx, req, base, refs, web); !errors.Is(e, io.EOF) {
		t.Fatal(e)
	}
	must(t, db.Close())
	db, err = core.Open(ctx, path)
	must(t, err)
	defer db.Close()
	dir, err := os.MkdirTemp("", "muse-")
	must(t, err)
	defer os.RemoveAll(dir)
	text := func(context.Context, Principal, string) (ProjectTask, error) {
		t.Fatal("unexpected text lookup")
		return ProjectTask{}, core.ErrAccess
	}
	recovery, err := NewTextRecovery(ctx, db, sc, account, proof, filepath.Join(dir, "control.sock"), text)
	must(t, err)
	if recovery.Recover(ctx, call.ID) != core.ErrMissing {
		t.Fatal("text fallback")
	}
	task := ProjectTask{Intent: in, Media: core.Image, Kind: "user_import", Purpose: "edit", Artifact: input.Artifact, SHA256: input.SHA256, References: input.References}
	task.Scope.Org, task.Scope.User, task.Scope.Project, task.Scope.Revision = sc.Org, sc.User, sc.Project, input.Revision
	checks := 0
	recoverImage := recovery.WithProjectImages(func(_ context.Context, actor Principal, id string) (ProjectTask, error) {
		if actor != p || id != in.Task {
			t.Fatal("wrong scope")
		}
		checks++
		return task, nil
	})
	task.Scope.Revision = "00000000-0000-4000-8000-000000000005"
	if recoverImage(ctx, call.ID) != core.ErrConflict {
		t.Fatal("revision change accepted")
	}
	task.Scope.Revision = input.Revision
	task.References = nil
	if recoverImage(ctx, call.ID) != core.ErrConflict {
		t.Fatal("dropped reference accepted")
	}
	task.References = input.References
	if os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
		return
	}
	ln, err := net.Listen("unix", filepath.Join(dir, "original.sock"))
	must(t, err)
	defer ln.Close()
	done := make(chan error, 1)
	go func() {
		for range 2 {
			conn, e := ln.Accept()
			if e != nil {
				done <- e
				return
			}
			cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", "socket", "image")
			cmd.Stdin, cmd.Stdout, cmd.Stderr = conn, conn, os.Stderr
			cmd.WaitDelay = 3 * time.Second
			e = cmd.Run()
			conn.Close()
			if e != nil {
				done <- e
				return
			}
		}
		done <- nil
	}()
	checks = 0
	must(t, recoverImage(ctx, call.ID))
	must(t, <-done)
	if checks < 5 || web.sends != 1 {
		t.Fatal("missing authorization checks or duplicate submission")
	}
	expected, err := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), "I5-iceland.webp"))
	must(t, err)
	_, data, err := db.Read(ctx, sc, call.ID, 0)
	must(t, err)
	if !bytes.Equal(data, expected) {
		t.Fatal("wrong original")
	}
	ln.Close()
	must(t, recoverImage(ctx, call.ID))
	must(t, db.SetGrant(ctx, sc.Org, account, core.Image, false))
	if recoverImage(ctx, call.ID) == nil {
		t.Fatal("revoked order available")
	}
}
