package workbench

import (
	"crypto/sha256"
	"fmt"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func check(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func seed(t *testing.T, s *core.Store, sc core.Scope, m core.Media, key string, data []byte, source ...core.ImageSource) string {
	t.Helper()
	return seedWithInput(t, s, sc, m, key, data, data, source...)
}

func seedWithInput(t *testing.T, s *core.Store, sc core.Scope, m core.Media, key string, input, data []byte, source ...core.ImageSource) string {
	t.Helper()
	ctx := t.Context()
	check(t, s.SetGrant(ctx, sc.Org, "local", m, true))
	hash := fmt.Sprintf("%x", sha256.Sum256(data))
	req := core.Request{Scope: sc, Key: key, DomainTask: key, Account: "local", Model: "fixture", Operation: "generate", Media: m, InputHash: fmt.Sprintf("%x", sha256.Sum256(input))}
	if len(source) > 0 {
		req.Source = &source[0]
		if m == core.Image {
			req.Operation = "edit"
		}
	}
	_, err := s.Enqueue(ctx, req)
	check(t, err)
	c, err := s.Claim(ctx, req)
	check(t, err)
	b := c.Binding(sc)
	check(t, s.RecordReceipt(ctx, b, key, ""))
	mime := "image/webp"
	if m == core.Video {
		mime = "video/mp4"
	}
	check(t, s.Manifest(ctx, b, key, []core.Original{{MIME: mime, Size: int64(len(data)), SHA256: hash}}))
	check(t, s.Deliver(ctx, b, key, 0, data))
	return c.ID
}
func TestLocalWorkbench(t *testing.T) {
	ctx := t.Context()
	path := filepath.Join(t.TempDir(), "ledger.db")
	s, e := core.Open(ctx, path)
	check(t, e)
	sc := core.Scope{Org: "org", Project: "project", User: "owner"}
	id := seed(t, s, sc, core.Video, "testvideo", []byte("0123456789"))
	image := seed(t, s, sc, core.Image, "testimage", []byte("original"))
	source := core.ImageSource{ID: image, Slot: 0, SHA256: fmt.Sprintf("%x", sha256.Sum256([]byte("original")))}
	derived := seed(t, s, sc, core.Video, "derived", []byte("clip"), source)
	check(t, s.Close())
	s, e = core.Open(ctx, path)
	check(t, e)
	defer s.Close()
	secret := strings.Repeat("x", 32)
	probe := func(scope core.Scope, path string, status int) string {
		t.Helper()
		req := httptest.NewRequest("GET", path, nil)
		req.SetBasicAuth(scope.User, secret)
		if strings.HasPrefix(path, "/original/") {
			req.Header.Set("Range", "bytes=1-3")
		}
		out := httptest.NewRecorder()
		Handler(s, scope, secret).ServeHTTP(out, req)
		if out.Code != status {
			t.Fatalf("%s status=%d", path, out.Code)
		}
		return out.Body.String()
	}
	api := Handler(s, sc, secret)
	for _, path := range []string{"/", "/works", "/original/" + id + "/0"} {
		out := httptest.NewRecorder()
		api.ServeHTTP(out, httptest.NewRequest("GET", path, nil))
		if out.Code != 401 {
			t.Fatal("unprotected", path)
		}
	}
	out := httptest.NewRecorder()
	req := httptest.NewRequest("POST", "/v1/calls", nil)
	req.SetBasicAuth(sc.User, secret)
	api.ServeHTTP(out, req)
	if out.Code != 405 {
		t.Fatal("unexpected admission", out.Code)
	}
	for _, path := range []string{"/", "/app.js", "/app.css"} {
		if strings.Contains(probe(sc, path, 200), ".gdrive") {
			t.Fatal("prototype dependency")
		}
	}
	for _, other := range []core.Scope{{Org: "other", User: sc.User, Project: sc.Project}, {Org: sc.Org, Project: "other", User: sc.User}, {Org: sc.Org, Project: sc.Project, User: "other"}} {
		if strings.Contains(probe(other, "/works", 200), id) {
			t.Fatal("scope leak")
		}
		probe(other, "/original/"+id+"/0", 404)
	}
	if !strings.Contains(probe(sc, "/works", 200), image) || probe(sc, "/original/"+id+"/0", 206) != "123" {
		t.Fatal("original or catalog mismatch")
	}
	probe(sc, "/original/"+id+"/1", 404)
	catalog := probe(sc, "/works", 200)
	if !strings.Contains(catalog, source.SHA256) || !strings.Contains(catalog, derived) {
		t.Fatal("missing source")
	}
	check(t, s.SetGrant(ctx, sc.Org, "local", core.Image, false))
	catalog = probe(sc, "/works", 200)
	if strings.Contains(catalog, image) || strings.Contains(catalog, source.SHA256) || !strings.Contains(catalog, derived) {
		t.Fatal("unexpected source visibility")
	}
	probe(sc, "/original/"+image+"/0", 404)
	probe(sc, "/original/"+derived+"/0", 206)
	check(t, s.SetGrant(ctx, sc.Org, "local", core.Image, true))
	image = seed(t, s, sc, core.Image, "newimage", []byte("replacement"))
	check(t, s.SetGrant(ctx, sc.Org, "local", core.Video, false))
	if strings.Contains(probe(sc, "/works", 200), id) {
		t.Fatal("revoked")
	}
	probe(sc, "/original/"+id+"/0", 404)
	probe(sc, "/original/"+image+"/0", 206)
	check(t, s.SetGrant(ctx, sc.Org, "local", core.Video, true))
	probe(sc, "/original/"+id+"/0", 404)
}
