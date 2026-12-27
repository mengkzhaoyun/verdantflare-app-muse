package workbench

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestStudioReadOnly(t *testing.T) {
	sc := core.Scope{Org: "org", User: "user", Project: "project"}
	db, e := core.Open(t.Context(), filepath.Join(t.TempDir(), "data.db"))
	check(t, e)
	defer db.Close()
	data := bytes.Repeat([]byte("0123456789"), 450000)
	id := seed(t, db, sc, core.Video, "film", data)
	key := func() string { return rand.Text() + rand.Text() }
	c := Credentials{"station", key(), key(), key()}
	ui, _, e := Managed(db, sc, c)
	check(t, e)
	// Studio forwards a denied request only when it carries a JSON error code.
	for _, endpoint := range []struct{ method, path string }{
		{"GET", "/v1/works"}, {"POST", "/v1/media"},
	} {
		req := httptest.NewRequest(endpoint.method, endpoint.path, nil)
		req.Header.Set("Authorization", "Bearer "+c.Management)
		req.Header.Set("X-Station-Id", c.Station)
		req.Header.Set("X-User-Id", "other")
		req.Header.Set("X-Request-Id", "denied")
		req.Header.Set("X-Organization-Id", sc.Org)
		rr := httptest.NewRecorder()
		ui.ServeHTTP(rr, req)
		if rr.Code != 403 || rr.Header().Get("Content-Type") != "application/json" ||
			rr.Header().Get("Cache-Control") != "no-store" ||
			strings.TrimSpace(rr.Body.String()) != `{"code":"DASHBOARD_DENIED"}` {
			t.Fatalf("%s: invalid Studio denial response", endpoint.path)
		}
	}
	read := func(path, body string, status int) []byte {
		t.Helper()
		method := "GET"
		if body != "" {
			method = "POST"
		}
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+c.Management)
		req.Header.Set("X-Station-Id", c.Station)
		req.Header.Set("X-User-Id", sc.User)
		req.Header.Set("X-Request-Id", "request")
		req.Header.Set("X-Organization-Id", sc.Org)
		rr := httptest.NewRecorder()
		ui.ServeHTTP(rr, req)
		if rr.Code != status || rr.Body.Len() >= 4<<20 {
			t.Fatalf("%s: %d %d", path, rr.Code, rr.Body.Len())
		}
		return rr.Body.Bytes()
	}
	version, e := os.ReadFile("../../VERSION")
	check(t, e)
	var dec struct {
		AppID, AppVersion string
		Dashboard         struct{ ArtifactDigest string }
	}
	check(t, json.Unmarshal(read("/internal/dashboard-declaration", "", 200), &dec))
	index := read("/internal/dashboard-index", "", 200)
	if dec.AppID != "muse" || dec.AppVersion != strings.TrimSpace(string(version)) || dec.Dashboard.ArtifactDigest != fmt.Sprintf("sha256:%x", sha256.Sum256(index)) {
		t.Fatal("declaration mismatch")
	}
	var manifest struct{ Files map[string]string }
	check(t, json.Unmarshal(index, &manifest))
	if len(manifest.Files) != 3 {
		t.Fatal("unexpected asset count")
	}
	for name, hash := range manifest.Files {
		b := read("/internal/dashboard/"+name, "", 200)
		if fmt.Sprintf("%x", sha256.Sum256(b)) != hash {
			t.Fatal("asset mismatch")
		}
	}
	read("/internal/dashboard/unknown", "", 404)
	if !bytes.Contains(read("/v1/works", "", 200), []byte(id)) {
		t.Fatal("missing film")
	}
	part := func(offset int) string { return fmt.Sprintf(`{"id":"%s","slot":0,"offset":%d}`, id, offset) }
	read("/v1/media", part(1), 400)
	read("/v1/media", strings.Replace(part(0), "{", `{"user":"other",`, 1), 400)
	var got []byte
	for offset := 0; offset < len(data); offset += partSize {
		var p struct {
			Data         []byte
			Offset, Size int
			MIME, SHA256 string
		}
		check(t, json.Unmarshal(read("/v1/media", part(offset), 200), &p))
		if p.Offset != offset || p.Size != len(data) || p.MIME != "video/mp4" || p.SHA256 != fmt.Sprintf("%x", sha256.Sum256(data)) {
			t.Fatal("part mismatch")
		}
		got = append(got, p.Data...)
	}
	if !bytes.Equal(got, data) {
		t.Fatal("original mismatch")
	}
	check(t, db.SetGrant(t.Context(), sc.Org, "local", core.Video, false))
	read("/v1/media", part(partSize), 404)
}
