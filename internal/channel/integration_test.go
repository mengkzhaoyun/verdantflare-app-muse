package channel

import (
	"bytes"
	"crypto/rand"
	"encoding/json"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
)

// This optional acceptance test exercises both domain clients over real loopback
// HTTP. It never starts a provider or shares a real account with the clients.
func TestDomainLoopback(t *testing.T) {
	checkout := os.Getenv("MUSE_DOMAIN_CHECKOUT")
	samples := os.Getenv("MUSE_LOCAL_FIXTURES")
	if checkout == "" || samples == "" {
		t.Skip("requires local MCP checkouts and original fixtures")
	}
	ctx := t.Context()
	db := filepath.Join(t.TempDir(), "orders.db")
	h := testHost(t, db)
	tokens := map[string]string{"image": rand.Text(), "video": rand.Text()}
	scope := core.Scope{Org: "org", Project: "p", User: "u"}
	h.Authenticate = func(r *http.Request) (Principal, error) {
		for domain, token := range tokens {
			if r.Header.Get("Authorization") == "Bearer "+token {
				return Principal{scope, core.Media(domain)}, nil
			}
		}
		return Principal{}, errors.New("test access denied")
	}
	input := map[string]core.Request{}
	// Pull committed requests from the authorized host, never from test SQL.
	admitted := make(chan core.Request, 8)
	h.Admit = func(p Principal, r core.Request) bool {
		if r.Account != "account" || r.Model != "muse-"+string(p.Media)+"-2" {
			return false
		}
		admitted <- r
		return true
	}
	srv := httptest.NewServer(h.Routes())
	defer srv.Close()
	run := func(phase string) {
		data, e := json.Marshal(map[string]any{"tokens": tokens, "url": srv.URL, "phase": phase, "root": checkout, "fixtures": samples})
		must(t, e)
		cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/domains.py")
		cmd.Stdin = bytes.NewReader(data)
		out, e := cmd.CombinedOutput()
		if e != nil {
			t.Fatalf("domain phase %s failed: %v %s", phase, e, out)
		}
		t.Logf("%s", out)
	}
	run("queue")
	// Restart with a fresh store and no admission callback. Recovery must
	// work even if the host has closed new submissions.
	srv.Close()
	must(t, h.Store.Close())
	store, err := core.Open(ctx, db)
	must(t, err)
	defer store.Close()
	h.Store, h.Admit = store, nil
	srv = httptest.NewServer(h.Routes())
	defer srv.Close()
	run("recover")
	for len(admitted) > 0 {
		r := <-admitted
		if _, ok := input[string(r.Media)]; !ok {
			input[string(r.Media)] = r
		}
	}
	pending, e := h.Store.Pending(ctx, scope)
	must(t, e)
	if len(pending) != 2 || len(input) != 2 {
		t.Fatal("expected exactly two orders")
	}
	for _, f := range []struct{ domain, name, mime string }{{"image", "I3-lake.webp", "image/webp"}, {"video", "V2-lake.mp4", "video/mp4"}} {
		r := input[f.domain]
		c, err := h.Store.Claim(ctx, r)
		must(t, err)
		b := c.Binding(scope)
		job := "fixture-" + f.domain
		must(t, h.Store.RecordReceipt(ctx, b, job, ""))
		data, err := os.ReadFile(filepath.Join(samples, f.name))
		must(t, err)
		must(t, h.Store.Manifest(ctx, b, job, []core.Original{{MIME: f.mime, Size: int64(len(data)), SHA256: digest(data)}}))
		must(t, h.Store.CollectionFailed(ctx, b, job))
		must(t, h.Store.Restore(ctx, b, job, 0, data))
	}
	run("read")
	if len(admitted) != 0 {
		t.Fatal("read issued a new submission")
	}
}
