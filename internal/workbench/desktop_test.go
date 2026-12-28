package workbench

import (
	"encoding/json"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func TestDesktopControl(t *testing.T) {
	socket := filepath.Join(t.TempDir(), "m.sock")
	listener, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	const rev = "abcdefff-0000-4000-8000-000000000001"
	const sid = "abcdefff-0000-4000-8000-000000000002"
	controller := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		data, _ := io.ReadAll(r.Body)
		var q map[string]string
		if r.Header.Get("Authorization") != "" || r.Header.Get("Cookie") != "" || json.Unmarshal(data, &q) != nil || len(q) != 3 || len(q["scope"]) != 64 {
			t.Error("identity exposure")
		}
		switch r.URL.Path {
		case "/status", "/open":
			json.NewEncoder(w).Encode(map[string]any{"open": true, "state": "login", "session_id": sid, "revision": rev, "private": "secret"})
		case "/close":
			w.WriteHeader(409)
		default:
			t.Errorf("unexpected action %s", r.URL.Path)
		}
	})}
	go controller.Serve(listener)
	defer controller.Close()
	mux := http.NewServeMux()
	desktopRoutes(mux, core.Scope{Org: "org", Project: "project", User: "owner"}, socket, nil)
	for _, tc := range []struct {
		method, path, body string
		status             int
	}{
		{"GET", "", "", 200},
		{"POST", "/open", `{"revision":"` + rev + `","session_id":""}`, 200},
		{"POST", "/open", `{"revision":"` + rev + `","proxy":"external"}`, 400},
		{"POST", "/close", `{"revision":"` + rev + `","session_id":"` + sid + `"}`, 409},
		{"POST", "/check", `{}`, 400}, {"GET", "?proxy=other", "", 400},
	} {
		req := httptest.NewRequest(tc.method, "/v1/desktop"+tc.path, strings.NewReader(tc.body))
		req.Header.Set("Authorization", "Bearer client-secret")
		req.Header.Set("Cookie", "foo=value")
		rr := httptest.NewRecorder()
		mux.ServeHTTP(rr, req)
		if rr.Code != tc.status || strings.Contains(rr.Body.String(), "secret") {
			t.Fatalf("%s %d", tc.path, rr.Code)
		}
	}
}

func TestDesktopVerifiedAccount(t *testing.T) {
	ctx := t.Context()
	db, err := core.Open(ctx, filepath.Join(t.TempDir(), "ledger.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	socket := filepath.Join(t.TempDir(), "control.sock")
	l, err := net.Listen("unix", socket)
	if err != nil {
		t.Fatal(err)
	}
	const sid = "abcdefff-0000-4000-8000-000000000002"
	const rev = "abcdefff-0000-4000-8000-000000000001"
	proof := strings.Repeat("b", 64)
	controller := &http.Server{Handler: http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		json.NewEncoder(w).Encode(map[string]any{"open": true, "proxy": true, "state": "verified", "session_id": sid, "revision": rev, "email": "Sample+owner@example.invalid", "account_proof": proof, "checked_at": 1})
	})}
	go controller.Serve(l)
	defer controller.Close()
	sc := core.Scope{Org: "org", Project: "project", User: "user"}
	mux := http.NewServeMux()
	desktopRoutes(mux, sc, socket, db)
	call := func(method, path, body string, status int, state string) {
		t.Helper()
		rr := httptest.NewRecorder()
		mux.ServeHTTP(rr, httptest.NewRequest(method, "/v1/desktop"+path, strings.NewReader(body)))
		if strings.Contains(rr.Body.String(), "Sample+owner@example.invalid") != (state == "verified") ||
			rr.Header().Get("Cache-Control") != "private, no-store" {
			t.Fatal("unexpected email disclosure or caching policy")
		}
		if rr.Code != status || strings.Contains(rr.Body.String(), "account_proof") || strings.Contains(rr.Body.String(), proof) || !strings.Contains(rr.Body.String(), state) {
			t.Fatal("unexpected desktop response", rr.Code)
		}
	}
	call("GET", "", "", 200, "mismatch")
	call("POST", "/check", `{"revision":"`+rev+`","session_id":"`+sid+`"}`, 409, "DESKTOP_CHANGED")
	call("POST", "/confirm", `{"revision":"`+sid+`","session_id":"`+rev+`"}`, 409, "DESKTOP_CHANGED")
	if db.CheckDesktopAccount(ctx, sc, proof) != core.ErrAccess {
		t.Fatal("invalid request registered")
	}
	call("POST", "/confirm", `{"revision":"`+sid+`","session_id":"`+sid+`"}`, 200, "verified")
	call("GET", "", "", 200, "verified")
	if err := db.CheckDesktopAccount(ctx, sc, proof); err != nil {
		t.Fatal(err)
	}
}
