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
	desktopRoutes(mux, core.Scope{Org: "org", Project: "project", User: "owner"}, socket)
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
