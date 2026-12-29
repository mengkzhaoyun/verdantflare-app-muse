package workbench

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// Run the production controller against a temporary profile. Only the website
// and proxy are simulated. Windows Python lacks AF_UNIX, so Go owns the socket.
const controllerFixture = `
import json, sys
from pathlib import Path
from unittest.mock import Mock, patch
sys.path.insert(0, "../../clients/browser")
from muse_desktop import Controller
viewer = Mock()
viewer.running.return_value = True
viewer.address.return_value = "Owner+Test@example.invalid"
def start():
    return Controller(Path(sys.argv[1]), viewer, lambda: True)
controller = start()
expire_once = sys.argv[2] == "expire"
write_failure = sys.argv[2] == "write-failure"
for line in sys.stdin:
    action, data = json.loads(line)
    if expire_once and action == "confirm":
        controller.last -= 901
        expire_once = False
    if action == "restart":
        controller = start()
        action = "status"
    if write_failure and action == "confirm":
        write_failure = False
        with patch("muse_desktop.os.link", side_effect=OSError("unavailable")):
            code, result = controller.handle(action, data)
    else:
        code, result = controller.handle(action, data)
    print(code, json.dumps(result), flush=True)
`

func desktopFixture(t *testing.T, root, scenario string) (string, func()) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	t.Cleanup(cancel)
	cmd := exec.CommandContext(ctx, "python", "-B", "-c", controllerFixture, root, scenario)
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err = cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		in.Close()
		if err := cmd.Wait(); err != nil {
			t.Error(err)
		}
	})
	reader := bufio.NewReader(out)
	socket := filepath.Join(root, "d.sock")
	l, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	var mu sync.Mutex
	var restart bool
	srv := http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu.Lock()
		defer mu.Unlock()
		action := strings.TrimPrefix(r.URL.Path, "/")
		if restart {
			action = "restart"
			restart = false
		}
		body, err := io.ReadAll(r.Body)
		if err != nil {
			t.Error(err)
			return
		}
		if err = json.NewEncoder(in).Encode([]any{action, json.RawMessage(body)}); err != nil {
			t.Error(err)
			return
		}
		var code int
		if _, err = fmt.Fscan(reader, &code); err != nil {
			t.Error(err)
			return
		}
		reply, err := reader.ReadBytes('\n')
		if err != nil {
			t.Error(err)
			return
		}
		w.WriteHeader(code)
		w.Write(reply)
	})}
	go srv.Serve(l)
	t.Cleanup(func() { srv.Close() })
	return socket, func() {
		mu.Lock()
		restart = true
		mu.Unlock()
	}
}

func TestDesktopConfirmationAcrossServices(t *testing.T) {
	ctx := t.Context()
	root := t.TempDir()
	socket, restart := desktopFixture(t, root, "write-failure")
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	ledger := filepath.Join(root, "orders.db")
	db, err := core.Open(ctx, ledger)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if db != nil {
			db.Close()
		}
	}()
	var events bytes.Buffer
	routes := func() *http.ServeMux {
		mux := http.NewServeMux()
		desktopRoutesWithLog(mux, sc, socket, db, log.New(&events, "", 0))
		return mux
	}
	mux := routes()
	var state desktopState
	call := func(action, want string) {
		t.Helper()
		method, path := "GET", "/v1/desktop"
		if action != "" {
			method = "POST"
			path += "/" + action
		}
		body, _ := json.Marshal(map[string]string{"session_id": state.Session, "revision": state.Revision})
		rec := httptest.NewRecorder()
		mux.ServeHTTP(rec, httptest.NewRequest(method, path, bytes.NewReader(body)))
		if want == "unavailable" && rec.Code == 503 && strings.Contains(rec.Body.String(), "DESKTOP_UNAVAILABLE") {
			return
		}
		state = desktopState{}
		if rec.Code != 200 || json.Unmarshal(rec.Body.Bytes(), &state) != nil || state.State != want || strings.Contains(rec.Body.String(), "account_proof") || strings.Contains(rec.Body.String(), "verification_id") {
			t.Fatalf("%s: %d %s, want %s", action, rec.Code, state.State, want)
		}
	}
	call("", "idle")
	call("open", "login")
	call("check", "confirm")
	call("", "confirm")
	session, revision := state.Session, state.Revision
	call("confirm", "unavailable")
	call("", "verify")
	if !state.Open || state.Session != session || state.Revision == revision || state.Checked != 0 || state.Email != "" {
		t.Fatal("binding failure closed the desktop or reused the old confirmation")
	}
	if events.String() != "desktop check confirm\ndesktop confirm DESKTOP_UNAVAILABLE\n" {
		t.Fatal("unexpected failure event")
	}
	events.Reset()
	call("check", "confirm")
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}
	call("confirm", "unavailable")
	if events.String() != "desktop check confirm\ndesktop confirm ledger_failed\n" {
		t.Fatal("failed registration must be distinguishable from controller failure")
	}
	db, err = core.Open(ctx, ledger)
	if err != nil {
		t.Fatal(err)
	}
	mux = routes()
	call("", "mismatch")
	call("close", "idle")
	if state.Checked != 0 {
		t.Fatal("failed ledger write presented as bound on close")
	}
	call("", "idle")
	if state.Checked != 0 {
		t.Fatal("failed ledger write presented as bound on refresh")
	}
	call("open", "login")
	call("check", "verified")
	call("close", "idle")
	call("", "idle")
	if state.Checked == 0 || state.Email != "Owner+Test@example.invalid" {
		t.Fatal("confirmed owner missing")
	}
	// Losing the application process must not let a stale browser timestamp
	// act as a fresh database acknowledgement.
	mux = routes()
	call("", "idle")
	if state.Checked != 0 {
		t.Fatal("gateway restart reused stale verification")
	}
	restart()
	call("", "idle")
	call("open", "login")
	call("check", "verified")
	call("", "verified")
	call("close", "idle")
	if state.Checked == 0 {
		t.Fatal("confirmed registration did not recover")
	}
	for _, m := range []core.Media{core.Image, core.Video} {
		if ok, err := db.HasMediaGrant(ctx, sc, m); ok || err != nil {
			t.Fatal("unexpected media grant", err)
		}
	}
}

func TestDesktopBrowserConfirmation(t *testing.T) {
	if os.Getenv("MUSE_BROWSER_TEST") != "1" {
		t.Skip("requires Playwright")
	}
	root := t.TempDir()
	socket, _ := desktopFixture(t, root, "expire")
	ctx, cancel := context.WithTimeout(t.Context(), 45*time.Second)
	defer cancel()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	db, err := core.Open(ctx, filepath.Join(root, "browser.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	mux := http.NewServeMux()
	var events bytes.Buffer
	desktopRoutesWithLog(mux, sc, socket, db, log.New(&events, "", 0))
	mux.Handle("/", studioRoutes(db, sc, views(db, sc)))
	srv := httptest.NewServer(mux)
	defer srv.Close()
	cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/desktop_browser.py", srv.URL, filepath.Join(root, "browser.db"))
	if out, err := cmd.CombinedOutput(); err != nil {
		t.Fatalf("desktop browser: %v %s", err, out)
	}
	srv.Close()
	const want = "desktop check confirm\ndesktop confirm DESKTOP_CHANGED\ndesktop check confirm\ndesktop confirm verified\ndesktop confirm DESKTOP_CHANGED\ndesktop check verified\n"
	if events.String() != want {
		t.Fatal("unexpected or missing desktop diagnostic fields")
	}
	entries, err := filepath.Glob(filepath.Join(root, "*", "binding.json"))
	if err != nil || len(entries) != 1 {
		t.Fatal("expected one persisted binding", err)
	}
	for _, m := range []core.Media{core.Image, core.Video} {
		if ok, err := db.HasMediaGrant(ctx, sc, m); ok || err != nil {
			t.Fatal("unexpected media grant", err)
		}
	}
}
