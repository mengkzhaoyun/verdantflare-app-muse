package workbench

import (
	"crypto/rand"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestBudgetIdentityIsReadOnly(t *testing.T) {
	db, err := core.Open(t.Context(), filepath.Join(t.TempDir(), "data.db"))
	check(t, err)
	defer db.Close()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	key := func() string { return rand.Text() + rand.Text() }
	c := Credentials{"station", key(), key(), key()}
	token := key()
	_, api, err := ManagedWithBudget(db, sc, c, token, key())
	check(t, err)
	for _, tc := range []struct {
		path, caller, secret string
		status               int
	}{
		{"/v1/budget", "image-mcp", token, 200},
		{"/v1/budget", "video-mcp", token, 403},
		{"/v1/budget", "image-mcp", c.Image, 403},
		{"/v1/calls", "image-mcp", token, 403},
		{"/v1/capabilities", "image-mcp", token, 403},
	} {
		r := httptest.NewRequest("POST", tc.path, strings.NewReader(`{"action":"list","operation":"image.generate"}`))
		if tc.path == "/v1/capabilities" {
			r.Method = "GET"
		}
		r.Header.Set("X-Organization-Id", sc.Org)
		r.Header.Set("X-Project-Id", sc.Project)
		r.Header.Set("X-User-Id", sc.User)
		r.Header.Set("X-Caller-Id", tc.caller)
		r.Header.Set("Authorization", "Bearer "+tc.secret)
		w := httptest.NewRecorder()
		api.ServeHTTP(w, r)
		if w.Code != tc.status {
			t.Fatalf("%s status %d", tc.path, w.Code)
		}
	}
}
