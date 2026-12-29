package workbench

import (
	"bytes"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestBoundMediaAdministration(t *testing.T) {
	ctx := t.Context()
	root := t.TempDir()
	socket, _ := desktopFixture(t, root, "normal")
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	path := filepath.Join(root, "orders.db")
	db, err := core.Open(ctx, path)
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	mux := http.NewServeMux()
	desktopRoutes(mux, sc, socket, db)
	var st desktopState
	call := func(action, want string) {
		t.Helper()
		method, url := "GET", "/v1/desktop"
		if action != "" {
			method = "POST"
			url += "/" + action
		}
		body, _ := json.Marshal(map[string]string{"revision": st.Revision, "session_id": st.Session})
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, httptest.NewRequest(method, url, bytes.NewReader(body)))
		st = desktopState{}
		if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &st) != nil || st.State != want {
			t.Fatalf("%s: %d %s", action, w.Code, st.State)
		}
	}
	key := "muse_" + strings.Repeat("a", 64)
	if db.SetBoundGrant(ctx, sc, key, core.Image, true) != core.ErrAccess {
		t.Fatal("created unbound account")
	}
	call("", "idle")
	call("open", "login")
	call("check", "confirm")
	if manageMediaGrant(ctx, db, sc, key, core.Image, "enable", socket) == nil {
		t.Fatal("unconfirmed")
	}
	reader, err := core.OpenBindingReader(path)
	if err != nil {
		t.Fatal(err)
	}
	defer reader.Close()
	resolve := func(configured string) (string, error) {
		return verifiedInstallationAccount(ctx, reader, sc, configured, socket)
	}
	if got, err := resolve(""); err == nil || got != "" {
		t.Fatal("candidate exported")
	}
	call("confirm", "verified")
	if manageMediaGrant(ctx, db, sc, key, core.Image, "enable", socket) == nil {
		t.Fatal("wrong installation account")
	}
	if got, err := resolve(key); err == nil || got != "" {
		t.Fatal("installation conflict")
	}
	key, err = resolve("")
	if err != nil || len(key) != 69 || !strings.HasPrefix(key, "muse_") {
		t.Fatal("initial installation")
	}
	if got, err := resolve(key); err != nil || got != key {
		t.Fatal("installation changed")
	}
	if reader.SetBoundGrant(ctx, sc, key, core.Image, true) == nil {
		t.Fatal("writable installation reader")
	}
	if manageMediaGrant(ctx, db, sc, "", core.Image, "enable", socket) == nil {
		t.Fatal("implicit installation")
	}
	grant := func(m core.Media, action string) error { return manageMediaGrant(ctx, db, sc, key, m, action, socket) }
	epoch := func(m core.Media) int64 {
		v, err := db.MediaGrantEpoch(ctx, sc, key, m)
		if err != nil {
			t.Fatal(err)
		}
		return v
	}
	// A desktop status response may still carry a cached proof when the
	// persistent binding has gone missing since the last user check.
	_, scope := desktopClient(sc, socket)
	binding := filepath.Join(root, scope, "binding.json")
	if err := os.Rename(binding, binding+".saved"); err != nil {
		t.Fatal(err)
	}
	if got, err := resolve(""); err == nil || got != "" {
		t.Error("exported stale installation account")
	}
	for _, media := range []core.Media{core.Image, core.Video} {
		if grant(media, "enable") == nil || epoch(media) != 0 {
			t.Error("granted from stale status", media)
		}
	}
	if err := os.Rename(binding+".saved", binding); err != nil {
		t.Fatal(err)
	}
	if grant("both", "enable") == nil || grant(core.Video, "on") == nil || epoch(core.Image) != 0 || epoch(core.Video) != 0 {
		t.Fatal("implicit grant")
	}
	if grant(core.Image, "enable") != nil || grant(core.Image, "enable") != nil || epoch(core.Image) != 1 || epoch(core.Video) != 0 {
		t.Fatal("image isolation")
	}
	if grant(core.Video, "enable") != nil || epoch(core.Video) != 1 {
		t.Fatal("video grant")
	}
	r := core.Request{Scope: sc, Media: core.Image, Account: key, Model: "muse-image-2", Operation: "generate", Key: "image1", DomainTask: "image1", InputHash: strings.Repeat("b", 64)}
	if _, err := db.Enqueue(ctx, r); err != nil {
		t.Fatal(err)
	}
	call("close", "idle")
	if got, err := resolve(key); err == nil || got != "" {
		t.Fatal("idle owner exported")
	}
	if manageMediaGrant(ctx, db, sc, key, core.Image, "revoke", "") != nil || epoch(core.Image) != 0 || epoch(core.Video) != 1 {
		t.Fatal("offline revoke")
	}
	if grant(core.Image, "enable") == nil {
		t.Fatal("stale verification")
	}
	call("open", "login")
	call("check", "verified")
	if epoch(core.Image) != 0 || grant(core.Image, "enable") != nil || epoch(core.Image) != 3 {
		t.Fatal("regrant")
	}
	order, err := db.ByKey(ctx, sc, r.Key)
	if err != nil || order.State != core.Cancelled {
		t.Fatal("replayed revoked order")
	}
}
