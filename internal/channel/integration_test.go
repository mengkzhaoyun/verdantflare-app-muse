package channel

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"testing"
)

// The website is the only simulated provider in this loopback. Keep physical
// fixture bytes distinct from the immutable manifest when simulating truncation.
type offlineWebsite struct {
	intent         core.WebsiteIntent
	job            core.WebsiteJob
	manifest       []core.Original
	bodies         [][]byte
	expectedSource string
	expectedRefs   []core.Reference
	sends, reads   int
}

func newOfflineWebsite(r core.Request, id, job, mime string, parts ...[]byte) *offlineWebsite {
	w := &offlineWebsite{
		intent: core.WebsiteIntent{Org: r.Org, User: r.User, Account: r.Account, CallID: id, Media: r.Media, Model: r.Model, Operation: r.Operation, InputHash: r.InputHash},
		job:    core.WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: r.Media, Job: job},
		bodies: parts,
	}
	for _, part := range parts {
		w.manifest = append(w.manifest, core.Original{MIME: mime, Size: int64(len(part)), SHA256: digest(part)})
	}
	if r.Source != nil {
		w.expectedSource = r.Source.SHA256
	}
	if r.Import != nil {
		w.expectedSource = r.Import.SHA256
		w.expectedRefs = append([]core.Reference(nil), r.Import.References...)
	}
	return w
}

func (w *offlineWebsite) Inspect(context.Context) (core.WebsiteReadiness, error) {
	return core.WebsiteReadiness{WebsiteIntent: w.intent, SignedIn: true, Permitted: true}, nil
}
func (w *offlineWebsite) Submit(_ context.Context, i core.WebsiteIntent, base []byte, refs []core.ReferenceData, _ core.PinReceipt) (core.WebsiteAcceptance, error) {
	w.sends++
	var source string
	if len(base) > 0 {
		source = digest(base)
	}
	var ordered []core.Reference
	for _, ref := range refs {
		ordered = append(ordered, core.Reference{Artifact: ref.Artifact, SHA256: digest(ref.Data)})
	}
	if i != w.intent || source != w.expectedSource || !reflect.DeepEqual(ordered, w.expectedRefs) || w.sends != 1 {
		return core.WebsiteAcceptance{}, core.ErrConflict
	}
	return core.WebsiteAcceptance{WebsiteIntent: i, Job: w.job.Job}, nil
}
func (w *offlineWebsite) Lookup(_ context.Context, j core.WebsiteJob) (core.WebsiteReceipt, error) {
	if j != w.job {
		return core.WebsiteReceipt{}, core.ErrConflict
	}
	return core.WebsiteReceipt{WebsiteJob: w.job, State: core.Succeeded, Outputs: w.manifest}, nil
}
func (w *offlineWebsite) Fetch(_ context.Context, j core.WebsiteJob, slot int) (core.WebsiteJob, int, []byte, error) {
	w.reads++
	if j != w.job || slot < 0 || slot >= len(w.bodies) {
		return core.WebsiteJob{}, 0, nil, core.ErrConflict
	}
	return w.job, slot, w.bodies[slot], nil
}

// Drop only the final answer after the independent sender receipt is durable.
type interruptedWebsite struct {
	*offlineWebsite
	trace core.WebsiteTrace
}

func (w interruptedWebsite) Submit(ctx context.Context, i core.WebsiteIntent, base []byte, refs []core.ReferenceData, pin core.PinReceipt) (core.WebsiteAcceptance, error) {
	result, err := w.offlineWebsite.Submit(ctx, i, base, refs, pin)
	if err != nil {
		return core.WebsiteAcceptance{}, err
	}
	if err = pin(result, w.trace); err != nil {
		return core.WebsiteAcceptance{}, err
	}
	return core.WebsiteAcceptance{}, io.EOF
}

// This optional acceptance test exercises both domain clients over real loopback
// HTTP. It never starts a provider or shares a real account with the clients.
func TestDomainLoopback(t *testing.T) {
	checkout := os.Getenv("MUSE_DOMAIN_CHECKOUT")
	samples := os.Getenv("MUSE_LOCAL_FIXTURES")
	if checkout == "" || samples == "" {
		t.Skip("requires local MCP checkouts and original fixtures")
	}
	for _, fault := range []string{"timeout", "proxy", "gzip"} {
		t.Run(fault, func(t *testing.T) {
			runDomainLoopback(t, checkout, samples, fault)
		})
	}
}

func runDomainLoopback(t *testing.T, checkout, samples, fault string) {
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
		data, e := json.Marshal(map[string]any{"tokens": tokens, "url": srv.URL, "phase": phase, "root": checkout, "fixtures": samples, "fault": fault, "work": filepath.Dir(db)})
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
	fixtures := []struct{ domain, name, mime string }{{"image", "I3-lake.webp", "image/webp"}, {"video", "V2-lake.mp4", "video/mp4"}}
	failed := make(map[string]core.Call)
	websites := map[string]*offlineWebsite{}
	for _, f := range fixtures {
		r := input[f.domain]
		c, err := h.Store.ByKey(ctx, scope, r.Key)
		must(t, err)
		data, err := os.ReadFile(filepath.Join(samples, f.name))
		must(t, err)
		job := "fixture-" + f.domain
		if fault == "timeout" {
			job = map[string]string{"image": "call_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "video": "00000000-0000-4000-8000-000000000003"}[f.domain]
		}
		web := newOfflineWebsite(r, c.ID, job, f.mime, data)
		web.bodies[0] = data[:len(data)/2]
		websites[f.domain] = web
		if fault == "timeout" {
			trace := core.WebsiteTrace{Thread: "current", Job: job,
				Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002"}
			sender := interruptedWebsite{web, trace}
			if err := h.Store.DispatchWebsite(ctx, r, nil, nil, sender); !errors.Is(err, io.EOF) {
				t.Fatal("expected lost website response", err)
			}
			if h.Store.DispatchWebsite(ctx, r, nil, nil, sender) == nil || web.sends != 1 {
				t.Fatal("resubmitted unknown order")
			}
			binding := c.Binding(scope)
			wrong := trace
			wrong.Execution = trace.Message
			if !errors.Is(h.Store.ReconcileReceipt(ctx, binding, wrong), core.ErrConflict) {
				t.Fatal("conflicting execution accepted")
			}
			run(f.domain + "-unknown")
			must(t, h.Store.ReconcileReceipt(ctx, binding, trace))
			run(f.domain + "-running")
			if web.reads != 0 || web.sends != 1 {
				t.Fatal("status triggered website activity")
			}
		} else {
			must(t, h.Store.DispatchWebsite(ctx, r, nil, nil, web))
		}
		if err := h.Store.RecoverOriginals(ctx, r, web); !errors.Is(err, core.ErrIntegrity) {
			t.Fatalf("truncated %s delivery: %v", f.domain, err)
		}
		failed[f.domain] = c
	}
	run("incomplete")
	srv.Close()
	must(t, store.Close())
	reopened, err := core.Open(ctx, db)
	must(t, err)
	defer reopened.Close()
	h.Store = reopened
	srv = httptest.NewServer(h.Routes())
	defer srv.Close()
	for _, f := range fixtures {
		c, err := h.Store.ByKey(ctx, scope, input[f.domain].Key)
		must(t, err)
		if c.ID != failed[f.domain].ID || c.State != core.Incomplete || c.Job != websites[f.domain].job.Job {
			t.Fatalf("missing original lost its binding after restart: %s", f.domain)
		}
		missing, err := h.Store.Missing(ctx, scope, c.ID)
		must(t, err)
		if len(missing) != 1 || missing[0] != 0 {
			t.Fatal("expected only output 0 to need recovery")
		}
		data, err := os.ReadFile(filepath.Join(samples, f.name))
		must(t, err)
		web := websites[f.domain]
		web.bodies[0] = data
		must(t, h.Store.RecoverOriginals(ctx, input[f.domain], web))
		must(t, h.Store.RecoverOriginals(ctx, input[f.domain], web))
		if web.reads != 2 || web.sends != 1 {
			t.Fatal("unexpected website retry")
		}
	}
	run("read")
	if len(admitted) != 0 {
		t.Fatal("read issued a new submission")
	}
}
