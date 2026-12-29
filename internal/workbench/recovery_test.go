package workbench

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestTextRecoveryReverification(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	db, err := core.Open(t.Context(), filepath.Join(t.TempDir(), "ledger"))
	check(t, err)
	defer db.Close()
	key := func(v string) string { return strings.Repeat(v, 32) }
	c := Credentials{"station", key("a"), key("b"), key("c")}
	proof := key("12")
	raw, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
	account := fmt.Sprintf("muse_%x", sha256.Sum256(raw))
	socket, state, verify := testController(t, sc, c, proof)
	rec := &desktopRecovery{account: account, lookup: func(context.Context, channel.Principal, string) (channel.ProjectTask, error) {
		t.Fatal("login must not start collection")
		return channel.ProjectTask{}, core.ErrAccess
	}}
	ui, _, err := managedHandlers(db, sc, c, "", "", nil, socket, rec)
	check(t, err)
	verify(ui)
	initial := rec.session.Load()
	if initial == nil {
		t.Fatal("missing text recovery session")
	}
	state.Store("failed")
	rec.busy.Lock()
	verify(ui)
	rec.busy.Unlock()
	if rec.session.Load() != initial {
		t.Fatal("verification interrupted active recovery")
	}
	verify(ui)
	if rec.session.Load() != nil {
		t.Fatal("failed verification retained text recovery session")
	}
	state.Store("idle")
	verify(ui)
	if fresh := rec.session.Load(); fresh == nil || fresh == initial {
		t.Fatal("fresh verification did not restore text recovery")
	}
}

func TestRecoveryCredentials(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	db, err := core.Open(t.Context(), filepath.Join(t.TempDir(), "ledger"))
	check(t, err)
	defer db.Close()
	token := func(c string) string { return strings.Repeat(c, 32) }
	c := Credentials{"station", token("a"), token("b"), token("c")}
	cfg := RecoveryConfig{Account: "account", Readers: map[core.Media]channel.TextReaderBinding{}}
	t.Setenv("MUSE_DESKTOP", "enabled")
	for _, k := range []string{"a", "b", "c", "d", "e"} {
		cfg.Readers[core.Image] = channel.TextReaderBinding{Origin: "https://private", Token: token(k)}
		if _, _, err = ManagedWithRecovery(db, sc, c, token("d"), token("e"), cfg); err == nil {
			t.Fatal("shared token")
		}
	}
	cfg.Readers[core.Image] = channel.TextReaderBinding{Origin: "https://private", Token: token("f")}
	_, _, err = ManagedWithRecovery(db, sc, c, token("d"), token("e"), cfg)
	check(t, err)
	t.Setenv("MUSE_DESKTOP", "")
	if _, _, err = ManagedWithRecovery(db, sc, c, token("d"), token("e"), cfg); err == nil {
		t.Fatal("missing controller")
	}
}

// Run against an order with a pinned browser receipt and real local originals.
func checkRecoveryRoute(t *testing.T, db *core.Store, sc core.Scope, c Credentials, host channel.DesktopHost, proof string, call core.Call, profile string) int {
	t.Helper()
	dir, err := os.MkdirTemp("", "muse-")
	check(t, err)
	defer os.RemoveAll(dir)
	socket := filepath.Join(dir, "control.sock")
	var reads atomic.Int32
	if profile != "" {
		ln, err := net.Listen("unix", filepath.Join(dir, "original.sock"))
		check(t, err)
		done := make(chan error, 1)
		ctx, cancel := context.WithTimeout(t.Context(), 60*time.Second)
		go func() {
			for {
				conn, e := ln.Accept()
				if e != nil {
					done <- nil
					return
				}
				if reads.Add(1) != 1 {
					conn.Close()
					continue
				}
				conn.SetDeadline(time.Now().Add(50 * time.Second))
				cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", "recover", string(call.Media), profile)
				cmd.Stdin, cmd.Stdout, cmd.Stderr = conn, conn, os.Stderr
				cmd.WaitDelay = 3 * time.Second
				e = cmd.Run()
				conn.Close()
				if e != nil {
					done <- e
					return
				}
			}
		}()
		defer func() {
			ln.Close()
			defer cancel()
			if e := <-done; e != nil {
				t.Error(e)
			}
			if reads.Load() != 1 {
				t.Errorf("original connections %d", reads.Load())
			}
		}()
	}
	listener, err := net.Listen("unix", socket)
	check(t, err)
	const sid = "abcdefff-0000-4000-8000-000000000001"
	const rev = "abcdefff-0000-4000-8000-000000000002"
	const verified = "abcdefff-0000-4000-8000-000000000003"
	var busy atomic.Bool
	var stale atomic.Bool
	controller := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		id := verified
		if stale.Load() {
			id = sid
		}
		v := map[string]any{"open": false, "state": "idle", "checked_at": 1, "proxy": true, "revision": rev, "verification_id": id}
		if r.URL.Path == "/check" || busy.Load() {
			v["open"], v["session_id"], v["state"], v["account_proof"] = true, sid, "verified", proof
		}
		json.NewEncoder(w).Encode(v)
	})}
	go controller.Serve(listener)
	defer controller.Close()
	queries := 0
	rec := &desktopRecovery{account: call.Account, lookup: func(ctx context.Context, p channel.Principal, id string) (channel.ProjectTask, error) {
		queries++
		return host.Lookup(ctx, p, id)
	}}
	management, api, err := managedHandlers(db, sc, c, "", "", nil, socket, rec)
	check(t, err)
	const path = "/internal/muse/recover-text"
	invoke := func(h http.Handler, method, target, credential, id, payload string) int {
		req := httptest.NewRequest(method, target, strings.NewReader(payload))
		for k, v := range map[string]string{"X-Station-Id": c.Station, "X-User-Id": sc.User, "X-Organization-Id": sc.Org, "X-Project-Id": sc.Project, "X-Request-Id": id, "Authorization": "Bearer " + credential, "Content-Type": "application/json"} {
			req.Header.Set(k, v)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		if bytes.Contains(rr.Body.Bytes(), []byte(proof)) || bytes.Contains(rr.Body.Bytes(), []byte(verified)) {
			t.Fatal("private proof disclosed")
		}
		return rr.Code
	}
	body, _ := json.Marshal([]string{call.ID, rev})
	post := func(id string) int { return invoke(management, "POST", path, c.Management, id, string(body)) }
	if post("early") != 409 || invoke(management, "POST", path, c.Video, "wrong", string(body)) != 403 {
		t.Fatal("early recovery")
	}
	if invoke(management, "POST", "/v1/desktop/check", c.Management, "verify", `{"session_id":"`+sid+`","revision":"`+sid+`"}`) != 200 || rec.session.Load() == nil {
		t.Fatal("not ready after verification")
	}
	if invoke(api, "POST", path, c.Management, "wrong-port", string(body)) == 204 || invoke(management, "GET", path, c.Management, "read", string(body)) == 204 {
		t.Fatal("recovery route exposed")
	}
	if invoke(management, "POST", path, c.Management, "invalid", `["other","bad","extra"]`) != 400 {
		t.Fatal("invalid body")
	}
	busy.Store(true)
	if post("busy") != 409 {
		t.Fatal("recovery during takeover")
	}
	busy.Store(false)
	stale.Store(true)
	if post("stale") != 409 {
		t.Fatal("stale desktop")
	}
	stale.Store(false)
	if queries != 0 {
		t.Fatal("unexpected lookup")
	}
	if profile != "" {
		if post("revoked") != 409 || queries != 1 || reads.Load() != 0 {
			t.Fatal("started browser despite project denial")
		}
		queries = 0
	}
	expected := 1
	if profile != "" {
		expected++ // Recheck the task after reading the last byte.
	}
	if status := post("manual"); status != 204 || queries != expected {
		t.Fatalf("recovery status %d, lookups %d", status, queries)
	}
	if post("manual") != 409 || queries != expected {
		t.Fatal("duplicate request")
	}
	if post("already-collected") != 204 || queries != expected+1 {
		t.Fatal("completed order lookup")
	}
	restarted := &desktopRecovery{account: call.Account, lookup: rec.lookup}
	management, _, err = managedHandlers(db, sc, c, "", "", nil, socket, restarted)
	check(t, err)
	if invoke(management, "GET", "/v1/desktop", c.Management, "refresh", "") != 200 || post("after-restart") != 409 || queries != expected+1 {
		t.Fatal("refresh or restart restored authority")
	}
	return int(reads.Load())
}
