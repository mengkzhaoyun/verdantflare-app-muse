package channel

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"net/http"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
)

func must(t *testing.T, err error) {
	t.Helper()
	if err != nil {
		t.Fatal(err)
	}
}
func digest(data []byte) string { v := sha256.Sum256(data); return hex.EncodeToString(v[:]) }
func testHost(t *testing.T, path string) Handler {
	store, err := core.Open(t.Context(), path)
	must(t, err)
	t.Cleanup(func() { store.Close() })
	for _, m := range []core.Media{core.Image, core.Video} {
		must(t, store.SetGrant(t.Context(), "org", "account", m, true))
	}
	return Handler{Store: store, Authenticate: func(r *http.Request) (Principal, error) {
		p := Principal{core.Scope{Org: "org", Project: "p", User: "u"}, core.Image}
		switch r.Header.Get("X-Test") {
		case "image":
		case "video":
			p.Media = core.Video
		case "other-project":
			p.Scope.Project = "q"
		case "other-org":
			p.Scope.Org = "other"
		case "other-user":
			p.Scope.User = "other"
		default:
			return Principal{}, errors.New("denied")
		}
		return p, nil
	}}
}
func allow(Principal, core.Request) bool { return true }
func call(t *testing.T, h http.Handler, who, path, body string, want int) *httptest.ResponseRecorder {
	t.Helper()
	method := "GET"
	if body != "" {
		method = "POST"
	}
	req := httptest.NewRequest(method, path, strings.NewReader(body))
	req.Header.Set("X-Test", who)
	w := httptest.NewRecorder()
	h.ServeHTTP(w, req)
	if w.Code != want || w.Header().Get("Cache-Control") != "no-store" || w.Header().Get("X-Schema-Version") != "1" {
		t.Fatalf("want %d got %d", want, w.Code)
	}
	return w
}
func payload(t *testing.T, key string) string {
	b, e := json.Marshal(intent{1, key, key, "account", "fixture", "generate", digest([]byte("sample"))})
	must(t, e)
	return string(b)
}
func TestClosedAndStrict(t *testing.T) {
	h := testHost(t, filepath.Join(t.TempDir(), "db"))
	good := payload(t, "key")
	call(t, Handler{}.Routes(), "image", "/v1/calls", good, 503)
	call(t, h.Routes(), "image", "/v1/calls", good, 503)
	h.Admit = allow
	api := h.Routes()
	call(t, api, "", "/v1/calls", good, 403)
	for _, suffix := range []string{`"budget_limit":0`, `"points":"0"`, `"approved":true`, `"project_id":"q"`, `"media":"video"`, `"schema_version":1`, `"MODEL_ID":"other"`, `"prompt":"secret"`, `"url":"https://example.invalid"`} {
		call(t, api, "image", "/v1/calls", good[:len(good)-1]+","+suffix+"}", 400)
	}
	for _, bad := range []string{good + "{}", strings.Repeat(" ", 8193) + good, "null", "{", strings.Replace(good, "version\":1", "version\":2", 1)} {
		call(t, api, "image", "/v1/calls", bad, 400)
	}
	call(t, api, "video", "/v1/calls", strings.Replace(good, "generate", "edit", 1), 400)
	call(t, api, "image", "/v1/calls/by-idempotency/key", "", 404)
}
func TestLookupAndDelivery(t *testing.T) {
	ctx := t.Context()
	path := filepath.Join(t.TempDir(), "db")
	h := testHost(t, path)
	h.Admit = allow
	api := h.Routes()
	in := payload(t, "result")
	post := call(t, api, "image", "/v1/calls", in, 200)
	var c receipt
	must(t, json.Unmarshal(post.Body.Bytes(), &c))
	if c.ID == "" || c.State != core.Queued || c.Accepted != nil {
		t.Fatal(c)
	}
	if call(t, api, "image", "/v1/calls", in, 200).Body.String() != post.Body.String() {
		t.Fatal("duplicate order")
	}
	for _, values := range [][]string{{in}, {in, in}, {""}} {
		req := httptest.NewRequest("GET", "/v1/calls/by-idempotency/result", nil)
		req.Header.Set("X-Test", "image")
		for _, value := range values {
			req.Header.Add("X-Muse-Expected-Intent", value)
		}
		w := httptest.NewRecorder()
		api.ServeHTTP(w, req)
		verified := w.Header().Get("X-Muse-Verified-Intent-SHA256")
		if len(values) == 1 && values[0] == in {
			if w.Code != 200 || verified != digest([]byte(in)) {
				t.Fatal("missing intent confirmation")
			}
		} else if w.Code < 400 || verified != "" {
			t.Fatal("ambiguous or empty intent confirmed")
		}
	}
	call(t, api, "image", "/v1/calls", strings.Replace(in, "fixture", "changed", 1), 409)
	url := "/v1/calls/" + c.ID
	for _, who := range []string{"other-user", "other-org", "other-project", "video"} {
		for _, p := range []string{url, url + "/result", "/v1/calls/by-idempotency/result"} {
			call(t, api, who, p, "", 404)
		}
	}
	call(t, api, "image", url+"/result", "", 409)
	req := core.Request{Scope: core.Scope{Org: "org", Project: "p", User: "u"}, Media: core.Image, Model: "fixture", Operation: "generate", Key: "result", DomainTask: "result", Account: "account", InputHash: digest([]byte("sample"))}
	order, err := h.Store.Claim(ctx, req)
	must(t, err)
	b := order.Binding(req.Scope)
	must(t, h.Store.RecordReceipt(ctx, b, "local", ""))
	body := []byte("original")
	must(t, h.Store.Manifest(ctx, b, "local", []core.Original{{MIME: "image/webp", Size: int64(len(body)), SHA256: digest(body)}}))
	must(t, h.Store.Deliver(ctx, b, "local", 0, body))
	must(t, h.Store.Close())
	// A new host can retrieve existing calls while new admission is disabled.
	api = testHost(t, path).Routes()
	w := call(t, api, "image", "/v1/calls/by-idempotency/result", "", 200)
	var got receipt
	must(t, json.Unmarshal(w.Body.Bytes(), &got))
	if got.ID != order.ID || got.State != core.Succeeded || got.Accepted == nil || !*got.Accepted {
		t.Fatal(got)
	}
	call(t, api, "video", url+"/result", "", 404)
	call(t, api, "image", url+"/result?output_index=0&output_index=1", "", 400)
	call(t, api, "image", url+"/result?output_index=2", "", 404)
	w = call(t, api, "image", url+"/result?output_index=0", "", 200)
	if w.Body.String() != string(body) || w.Header().Get("X-Content-SHA256") != digest(body) || w.Header().Get("X-Call-ID") != c.ID {
		t.Fatal("bad result")
	}
}

func TestSourceAdmissionAndRecovery(t *testing.T) {
	ctx := t.Context()
	h := testHost(t, filepath.Join(t.TempDir(), "orders.db"))
	scope := core.Scope{Org: "org", Project: "p", User: "u"}
	req := core.Request{Scope: scope, Key: "parent", DomainTask: "parent", Media: core.Image, Account: "account", Operation: "generate", Model: "fixture", InputHash: digest([]byte("input"))}
	_, e := h.Store.Enqueue(ctx, req)
	must(t, e)
	c, e := h.Store.Claim(ctx, req)
	must(t, e)
	b := c.Binding(scope)
	data := []byte("base")
	must(t, h.Store.RecordReceipt(ctx, b, "base-job", ""))
	must(t, h.Store.Manifest(ctx, b, "base-job", []core.Original{{MIME: "image/webp", Size: int64(len(data)), SHA256: digest(data)}}))
	must(t, h.Store.Deliver(ctx, b, "base-job", 0, data))
	edit := strings.Replace(payload(t, "child"), "generate", "edit", 1)
	const path = "/v1/calls"
	h.Admit = allow
	call(t, h.Routes(), "image", path, edit, 404)
	call(t, h.Routes(), "image", path, edit[:len(edit)-1]+`,"source":{}}`, 400)
	h.ResolveSource = func(context.Context, core.Request) (*core.ImageSource, error) { return nil, core.ErrAccess }
	call(t, h.Routes(), "image", path, edit, 403)
	if _, err := h.Store.ByKey(ctx, scope, "child"); !errors.Is(err, core.ErrMissing) {
		t.Fatal("failed resolution wrote an order")
	}
	ref := core.ImageSource{ID: c.ID, Slot: 0, SHA256: digest(data)}
	h.ResolveSource = func(context.Context, core.Request) (*core.ImageSource, error) { return &ref, nil }
	first := call(t, h.Routes(), "image", path, edit, 200)
	if strings.Contains(first.Body.String(), ref.ID) || strings.Contains(first.Body.String(), ref.SHA256) {
		t.Fatal("source leaked on wire")
	}
	if next := call(t, h.Routes(), "image", path, edit, 200); next.Body.String() != first.Body.String() {
		t.Fatal("duplicate")
	}
	ref.Slot = 1
	call(t, h.Routes(), "image", path, edit, 409)
	h.Admit = nil
	h.ResolveSource = func(context.Context, core.Request) (*core.ImageSource, error) {
		t.Fatal("unexpected resolution")
		return nil, nil
	}
	call(t, h.Routes(), "image", path, edit, 503)
	for _, expected := range []string{edit, payload(t, "parent"), strings.Replace(edit, "fixture", "another", 1)} {
		r := httptest.NewRequest("GET", path+"/by-idempotency/child", nil)
		r.Header.Set("X-Test", "image")
		r.Header.Set("X-Muse-Expected-Intent", expected)
		w := httptest.NewRecorder()
		h.Routes().ServeHTTP(w, r)
		if expected == edit {
			if w.Code != 200 || w.Body.String() != first.Body.String() || w.Header().Get("X-Muse-Verified-Intent-SHA256") != digest([]byte(expected)) {
				t.Fatal("failed to verify original")
			}
		} else if w.Code != 409 || w.Header().Get("X-Muse-Verified-Intent-SHA256") != "" {
			t.Fatal("verified mismatched request")
		}
	}
}
