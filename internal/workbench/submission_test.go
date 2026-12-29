package workbench

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
)

func testController(t *testing.T, sc core.Scope, c Credentials, proof string) (string, *atomic.Value, func(http.Handler)) {
	t.Helper()
	dir, err := os.MkdirTemp("", "session-")
	check(t, err)
	t.Cleanup(func() { os.RemoveAll(dir) })
	socket := filepath.Join(dir, "control.sock")
	ln, err := net.Listen("unix", socket)
	check(t, err)
	const sid = "abcdefff-0000-4000-8000-000000000001"
	const rev = "abcdefff-0000-4000-8000-000000000002"
	const verified = "abcdefff-0000-4000-8000-000000000003"
	var state atomic.Value
	state.Store("idle")
	controller := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		v := map[string]any{"open": false, "state": "idle", "checked_at": 1, "proxy": true, "revision": rev, "verification_id": verified}
		switch state.Load() {
		case "adapter":
			v["sender_operations"] = []string{"image.generate", "video.generate"}
		case "duplicate":
			v["sender_operations"] = []string{"image.generate", "video.generate", "image.generate"}
		case "unsupported":
			v["sender_operations"] = []string{"image.edit"}
		case "busy":
			v["open"] = true
		case "offline":
			v["proxy"] = false
		case "missing":
			delete(v, "open")
		case "stale":
			v["verification_id"] = sid
		case "failed":
			w.WriteHeader(409)
			return
		}
		if r.URL.Path == "/check" {
			v["open"], v["session_id"], v["state"], v["account_proof"] = true, sid, "verified", proof
		} else if r.URL.Path != "/status" {
			w.WriteHeader(404)
			return
		}
		json.NewEncoder(w).Encode(v)
	})}
	go controller.Serve(ln)
	t.Cleanup(func() { controller.Close() })
	return socket, &state, func(ui http.Handler) {
		req := httptest.NewRequest("POST", "/v1/desktop/check", strings.NewReader(`{"session_id":"`+sid+`","revision":"`+sid+`"}`))
		for k, v := range map[string]string{"X-Station-Id": c.Station, "X-User-Id": sc.User, "X-Organization-Id": sc.Org, "X-Project-Id": sc.Project, "X-Request-Id": "verify", "Authorization": "Bearer " + c.Management, "Content-Type": "application/json"} {
			req.Header.Set(k, v)
		}
		rr := httptest.NewRecorder()
		ui.ServeHTTP(rr, req)
		if strings.Contains(rr.Body.String(), proof) || strings.Contains(rr.Body.String(), verified) {
			t.Fatal("identity disclosed")
		}
		if state.Load() == "failed" && rr.Code == 409 {
			return
		}
		if rr.Code != 200 {
			t.Fatal("check", rr.Code)
		}
	}
}

func TestSubmissionSession(t *testing.T) {
	ctx := t.Context()
	db, err := core.Open(ctx, filepath.Join(t.TempDir(), "ledger"))
	check(t, err)
	defer db.Close()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	key := func(v string) string { return strings.Repeat(v, 32) }
	c := Credentials{"station", key("a"), key("b"), key("c")}
	proof := key("12")
	raw, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
	account := fmt.Sprintf("muse_%x", sha256.Sum256(raw))
	socket, state, verify := testController(t, sc, c, proof)
	cfg := SubmissionConfig{RecoveryConfig: RecoveryConfig{Account: account, Readers: map[core.Media]channel.TextReaderBinding{core.Video: {Origin: "https://private", Token: key("f")}}},
		Registration: func(channel.Principal) channel.DesktopRegistration { return channel.DesktopRegistration{} },
		Allowed:      func(channel.Principal, string, string) bool { return false }}
	build := func() (http.Handler, func(context.Context) error, error) {
		ui, _, step, e := managedSubmission(db, sc, c, key("d"), key("e"), cfg, socket)
		return ui, step, e
	}
	for _, k := range []string{"a", "b", "c", "d", "e", "f"} {
		cfg.Frame = channel.TextReaderBinding{Origin: "https://frames", Token: key(k)}
		if _, _, e := build(); e == nil {
			t.Fatal("shared frame token")
		}
	}
	cfg.Frame.Token = key("g")
	ui, step, e := build()
	check(t, e)
	if step(ctx) != core.ErrAccess {
		t.Fatal("active before verification")
	}
	verify(ui)
	if step(ctx) != core.ErrMissing {
		t.Fatal("empty queue not active")
	}
	state.Store("failed")
	verify(ui)
	if step(ctx) != core.ErrAccess {
		t.Fatal("active after failed verification")
	}
	state.Store("idle")
	verify(ui)
	if step(ctx) != core.ErrMissing {
		t.Fatal("failed to restore session")
	}
	cfg.Discovery = &channel.Discovery{Endpoint: "https://etcd.verdantflare-station.svc.cluster.local:2379", ScopeID: "scope", Username: "reader", Password: key("h")}
	if _, _, e := build(); e == nil {
		t.Fatal("ambiguous installation")
	}
	cfg.Registration = nil
	cfg.Discovery.Password = cfg.Frame.Token
	if _, _, e := build(); e == nil {
		t.Fatal("frame token reused for discovery")
	}
	cfg.Discovery.Password = key("h")
	_, next, e := build()
	check(t, e)
	if next(ctx) != core.ErrAccess {
		t.Fatal("session survived gateway restart")
	}
}

func TestProjectImageSender(t *testing.T) {
	ctx := t.Context()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	dir, err := os.MkdirTemp("", "muse-send-")
	check(t, err)
	defer os.RemoveAll(dir)
	ln, err := net.Listen("unix", filepath.Join(dir, "submit.sock"))
	check(t, err)
	defer ln.Close()
	sender := desktopSender{scope: sc, account: "account", controller: filepath.Join(dir, "control.sock"),
		verification: "abcdefff-0000-4000-8000-000000000003", revision: "abcdefff-0000-4000-8000-000000000002"}
	ref := core.ReferenceData{Artifact: "vfa1_00000000-0000-7000-8000-000000000001", Data: []byte("reference")}
	pin := &core.ProjectInput{Revision: "00000000-0000-4000-8000-000000000004",
		References: []core.Reference{{Artifact: ref.Artifact, SHA256: fmt.Sprintf("%x", sha256.Sum256(ref.Data))}}}
	r := core.Request{Scope: sc, Media: core.Image, Account: "account", Key: "key", DomainTask: "task", Operation: "generate", Model: "muse-image-2", InputHash: strings.Repeat("1", 64), Import: pin}
	if _, _, _, e := sender.open(ctx, r); e != core.ErrAccess {
		t.Fatal("unconfigured reader")
	}
	reads := 0
	sender.projects = &ProjectImageHost{Read: func(_ context.Context, req core.Request) ([]byte, []core.ReferenceData, error) {
		reads++
		if req != r {
			t.Fatal("wrong project input")
		}
		if reads == 1 {
			return nil, nil, core.ErrAccess
		}
		return []byte("base"), []core.ReferenceData{ref}, nil
	}}
	r.Operation = "edit"
	if _, _, _, e := sender.open(ctx, r); e != core.ErrAccess || reads != 0 {
		t.Fatal("missing edit base")
	}
	pin.Artifact = "vfa1_00000000-0000-7000-8000-000000000002"
	pin.SHA256 = fmt.Sprintf("%x", sha256.Sum256([]byte("base")))
	if _, _, _, e := sender.open(ctx, r); e != core.ErrAccess || reads != 1 {
		t.Fatal("lost project authorization")
	}
	pipe, base, refs, e := sender.open(ctx, r)
	check(t, e)
	defer pipe.Close()
	conn, e := ln.Accept()
	check(t, e)
	defer conn.Close()
	var header []string
	check(t, json.NewDecoder(conn).Decode(&header))
	if len(header) != 11 || header[0] != "submit-project-v1" || header[9] != "edit" || header[10] != pin.Revision ||
		string(base) != "base" || len(refs) != 1 || refs[0].Artifact != ref.Artifact || string(refs[0].Data) != "reference" {
		t.Fatal("project header or inputs changed")
	}
}
