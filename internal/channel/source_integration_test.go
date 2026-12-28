package channel

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// TestSourceLoopback runs the actual private domain adapters against a test
// host. No provider or public submit endpoint participates.
func TestSourceLoopback(t *testing.T) {
	root, fixtures := os.Getenv("MUSE_DOMAIN_CHECKOUT"), os.Getenv("MUSE_LOCAL_FIXTURES")
	if root == "" || fixtures == "" {
		t.Skip("requires local domain checkouts and media")
	}
	ctx := t.Context()
	db := filepath.Join(t.TempDir(), "chain.db")
	host := testHost(t, db)
	scope := core.Scope{Org: "org", Project: "p", User: "u"}
	finish := func(r core.Request, name string) core.ImageSource {
		data, e := os.ReadFile(filepath.Join(fixtures, name))
		must(t, e)
		c, e := host.Store.ByKey(ctx, r.Scope, r.Key)
		must(t, e)
		mime := "image/webp"
		if r.Media == core.Video {
			mime = "video/mp4"
		}
		job := "call_" + digest([]byte(r.Key))[:32]
		if r.Media == core.Video {
			job = "00000000-0000-4000-8000-000000000007"
		}
		web := newOfflineWebsite(r, c.ID, job, mime, data)
		must(t, host.Store.DispatchWebsite(ctx, r, nil, nil, web))
		must(t, host.Store.RecoverOriginals(ctx, r, web))
		if web.sends != 1 || web.reads != 1 {
			t.Fatal("unexpected website activity")
		}
		return core.ImageSource{ID: c.ID, Slot: 0, SHA256: digest(data)}
	}
	first := core.Request{Scope: scope, Media: core.Image, Account: "account", Key: "base", DomainTask: "base", Model: "muse-image-2", Operation: "generate", InputHash: digest([]byte("fixture"))}
	_, e := host.Store.Enqueue(ctx, first)
	must(t, e)
	source := finish(first, "I3-lake.webp")
	for _, step := range []struct {
		media                    core.Media
		field, op, name, version string
	}{
		{core.Image, "engine", "edit", "I4-gold.webp", "input-red"},
		{core.Video, "route", "generate", "V3-gold.mp4", "input-gold"},
	} {
		model := "muse-" + string(step.media) + "-2"
		params := map[string]string{step.field: "muse", "model": model, "prompt": "private", "artifact_id": step.version}
		raw, e := json.Marshal(params)
		must(t, e)
		req := core.Request{Scope: scope, Media: step.media, Account: "account", Key: "key-" + string(step.media), DomainTask: "task-" + string(step.media), Model: model, Operation: step.op, InputHash: digest(raw)}
		token := rand.Text()
		host.Authenticate = func(r *http.Request) (Principal, error) {
			if r.Header.Get("Authorization") != "Bearer "+token {
				return Principal{}, core.ErrAccess
			}
			return Principal{scope, step.media}, nil
		}
		host.Admit = allow
		host.ResolveSource = func(_ context.Context, in core.Request) (*core.ImageSource, error) {
			if in != req {
				return nil, core.ErrConflict
			}
			fixed := source
			return &fixed, nil
		}
		run := func(phase string) {
			srv := httptest.NewServer(host.Routes())
			defer srv.Close()
			cfg, e := json.Marshal(map[string]any{"root": root, "fixtures": fixtures, "url": srv.URL, "phase": phase, "token": token, "domain": step.media, "name": step.name, "version": step.version})
			must(t, e)
			cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/domains.py")
			cmd.Stdin = bytes.NewReader(cfg)
			out, e := cmd.CombinedOutput()
			if e != nil {
				t.Fatalf("source %s %s: %v %s", step.media, phase, e, out)
			}
			t.Logf("%s", out)
		}
		run("bind")
		must(t, host.Store.Close())
		host.Store, e = core.Open(ctx, db)
		must(t, e)
		defer host.Store.Close()
		host.ResolveSource = nil
		host.Admit = nil
		recovered, e := host.Store.RecoverRequest(ctx, req)
		must(t, e)
		if recovered.Source == nil || *recovered.Source != source {
			t.Fatal("wrong source after restart")
		}
		completed := finish(recovered, step.name)
		run("read-bound")
		list, e := host.Store.Catalog(ctx, scope)
		must(t, e)
		if len(list.Works) == 0 || list.Works[0].ID != completed.ID || list.Works[0].Source == nil || *list.Works[0].Source != source {
			t.Fatal("workbench lost binding")
		}
		source = completed
	}
}
