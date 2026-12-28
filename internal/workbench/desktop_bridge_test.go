package workbench

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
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
from unittest.mock import Mock
sys.path.insert(0, "../../clients/browser")
from muse_desktop import Controller
viewer = Mock()
viewer.running.return_value = True
viewer.address.return_value = "Owner+Test@example.invalid"
def start():
    return Controller(Path(sys.argv[1]), viewer, lambda: True)
controller = start()
for line in sys.stdin:
    action, data = json.loads(line)
    if action == "restart":
        controller = start()
        action = "status"
    code, result = controller.handle(action, data)
    print(code, json.dumps(result), flush=True)
`

func TestDesktopConfirmationAcrossServices(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 30*time.Second)
	defer cancel()
	root := t.TempDir()
	cmd := exec.CommandContext(ctx, "python", "-B", "-c", controllerFixture, root)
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
	defer func() {
		in.Close()
		if err := cmd.Wait(); err != nil {
			t.Error(err)
		}
	}()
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
	defer srv.Close()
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
	routes := func() *http.ServeMux {
		mux := http.NewServeMux()
		desktopRoutes(mux, sc, socket, db)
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
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}
	call("confirm", "unavailable")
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
	mu.Lock()
	restart = true
	mu.Unlock()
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
