// Package channel implements the private Muse order API. It starts no server
// and has no path to the provider. Identity and admission belong to the host.
package channel

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strconv"
	"strings"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

type Principal struct {
	Scope core.Scope
	Media core.Media
}
type Handler struct {
	// RequireCurrentGrant restricts managed reads without changing internal
	// recovery of provider receipts for completed or cancelled orders.
	RequireCurrentGrant bool
	Store               *core.Store
	Authenticate        func(*http.Request) (Principal, error)
	// EnabledModel reports the host catalog, independently of order admission.
	EnabledModel func(Principal, string, string) bool
	desktop      *DesktopQueue
	// Admit is unset in production until the channel is ready.
	Admit func(Principal, core.Request) bool
	// ResolveInput handles mixed-domain hosts. Never combine it with legacy resolvers.
	ResolveInput func(context.Context, core.Request) (*core.ImageSource, *core.ProjectInput, error)
	// ResolveSource checks the authorized domain record, including its input
	// digest. A nil result is only for a task with no local source image.
	ResolveSource func(context.Context, core.Request) (*core.ImageSource, error)
	// ResolveImport checks the same principal and digest against a private domain snapshot.
	ResolveImport func(context.Context, core.Request) (*core.ProjectInput, error)
}

type intent struct {
	Version   int    `json:"schema_version"`
	Task      string `json:"domain_task_id"`
	Key       string `json:"idempotency_key"`
	Account   string `json:"channel_account_id"`
	Model     string `json:"model_id"`
	Operation string `json:"operation"`
	Digest    string `json:"input_sha256"`
}
type receipt struct {
	Version  int        `json:"schema_version"`
	Media    core.Media `json:"media"`
	ID       string     `json:"call_id"`
	Accepted *bool      `json:"accepted"`
	State    core.State `json:"state"`
	Reason   string     `json:"reason_code"`
	Job      string     `json:"provider_job_id,omitempty"`
}

func respond(w http.ResponseWriter, status int, body any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	_ = json.NewEncoder(w).Encode(body)
}
func fail(w http.ResponseWriter, status int, code string) {
	respond(w, status, map[string]any{"schema_version": 1, "error": map[string]string{"code": code}})
}
func failure(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, core.ErrAccess):
		fail(w, 403, "authorization_required")
	case errors.Is(err, core.ErrMissing):
		fail(w, 404, "not_found")
	case errors.Is(err, core.ErrInvalid):
		fail(w, 400, "invalid_argument")
	case errors.Is(err, core.ErrConflict):
		fail(w, 409, "idempotency_conflict")
	case errors.Is(err, core.ErrState):
		fail(w, 409, "invalid_state")
	case errors.Is(err, core.ErrIntegrity):
		fail(w, 409, "integrity_failed")
	default:
		fail(w, 500, "storage_error")
	}
}
func send(w http.ResponseWriter, c core.Call) {
	respond(w, 200, receipt{1, c.Media, c.ID, c.Accepted, c.State, c.Reason, c.Job})
}

func (h Handler) Routes() http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/budget", h.budget)
	mux.HandleFunc("POST /v1/calls", h.create)
	mux.HandleFunc("GET /v1/calls/{id}", h.get)
	mux.HandleFunc("GET /v1/calls/{id}/{part}", func(w http.ResponseWriter, r *http.Request) {
		switch {
		case r.PathValue("id") == "by-idempotency":
			h.byKey(w, r)
		case r.PathValue("part") == "result":
			h.result(w, r)
		default:
			failure(w, core.ErrMissing)
		}
	})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("X-Schema-Version", "1")
		if h.Authenticate == nil || h.Store == nil {
			fail(w, 503, "channel_unavailable")
			return
		}
		mux.ServeHTTP(w, r)
	})
}

func (h Handler) principal(w http.ResponseWriter, r *http.Request) (Principal, bool) {
	p, err := h.Authenticate(r)
	if err != nil || p.Scope.Org == "" || p.Scope.Project == "" || p.Scope.User == "" || (p.Media != core.Image && p.Media != core.Video) {
		fail(w, 403, "authorization_required")
		return Principal{}, false
	}
	return p, true
}

// Accept exactly the closed, flat wire schema. Do not let duplicate keys or
// case-insensitive aliases shadow a previous business field.
func decode(r io.Reader) (intent, error) {
	var i intent
	b, err := io.ReadAll(io.LimitReader(r, 8193))
	if err != nil || len(b) > 8192 {
		return i, core.ErrInvalid
	}
	d := json.NewDecoder(bytes.NewReader(b))
	t, err := d.Token()
	if err != nil || t != json.Delim('{') {
		return i, core.ErrInvalid
	}
	fields := map[string]any{"schema_version": &i.Version, "domain_task_id": &i.Task, "idempotency_key": &i.Key,
		"channel_account_id": &i.Account, "model_id": &i.Model, "operation": &i.Operation, "input_sha256": &i.Digest}
	for d.More() {
		k, err := d.Token()
		if err != nil {
			return i, core.ErrInvalid
		}
		key, ok := k.(string)
		dst := fields[key]
		if !ok || dst == nil || d.Decode(dst) != nil {
			return i, core.ErrInvalid
		}
		delete(fields, key)
	}
	if t, err = d.Token(); err != nil || t != json.Delim('}') || len(fields) != 0 || i.Version != 1 || d.Decode(new(any)) != io.EOF {
		return i, core.ErrInvalid
	}
	return i, nil
}

func (in intent) request(p Principal) core.Request {
	return core.Request{Scope: p.Scope, Key: in.Key, DomainTask: in.Task, Account: in.Account,
		Model: in.Model, Operation: in.Operation, Media: p.Media, InputHash: in.Digest}
}

func (h Handler) create(w http.ResponseWriter, r *http.Request) {
	p, ok := h.principal(w, r)
	if !ok {
		return
	}
	in, err := decode(r.Body)
	if err != nil || r.URL.RawQuery != "" {
		failure(w, core.ErrInvalid)
		return
	}
	req := in.request(p)
	if in.Operation != "generate" && !(p.Media == core.Image && in.Operation == "edit") {
		failure(w, core.ErrInvalid)
		return
	}
	var grant int64
	if h.desktop != nil {
		grant, err = h.Store.MediaGrantEpoch(r.Context(), p.Scope, h.desktop.host.Account, p.Media)
		if err != nil {
			failure(w, err)
			return
		}
	}
	// Existing orders remain queryable when the host closes new admission.
	if h.Admit == nil || !h.Admit(p, req) {
		fail(w, 503, "channel_unavailable")
		return
	}
	if h.ResolveInput != nil {
		if h.ResolveSource != nil || h.ResolveImport != nil {
			failure(w, core.ErrConflict)
			return
		}
		req.Source, req.Import, err = h.ResolveInput(r.Context(), req)
		if err != nil {
			failure(w, err)
			return
		}
	}
	if h.ResolveSource != nil {
		req.Source, err = h.ResolveSource(r.Context(), req)
		if err != nil {
			failure(w, err)
			return
		}
	}
	if h.ResolveImport != nil {
		req.Import, err = h.ResolveImport(r.Context(), req)
		if err != nil {
			failure(w, err)
			return
		}
	}
	if req.Operation == "edit" && req.Source == nil && req.Import == nil {
		failure(w, core.ErrMissing)
		return
	}
	var c core.Call
	if h.desktop != nil {
		c, err = h.Store.EnqueueAtEpoch(r.Context(), req, grant)
	} else {
		c, err = h.Store.Enqueue(r.Context(), req)
	}
	if err != nil {
		failure(w, err)
		return
	}
	// Enqueue can return a previous call on an idempotent POST. Its grant
	// epoch must still be visible, just as it is for a GET by the same key.
	if h.RequireCurrentGrant {
		if err := h.Store.CheckVisible(r.Context(), p.Scope, c.ID, p.Media); err != nil {
			failure(w, err)
			return
		}
	}
	send(w, c)
}
func (h Handler) byKey(w http.ResponseWriter, r *http.Request) {
	p, ok := h.principal(w, r)
	if !ok {
		return
	}
	c, err := h.Store.ByKey(r.Context(), p.Scope, r.PathValue("part"))
	if err != nil {
		failure(w, err)
		return
	}
	if c.Media != p.Media {
		failure(w, core.ErrMissing)
		return
	}
	if h.RequireCurrentGrant {
		if err := h.Store.CheckVisible(r.Context(), p.Scope, c.ID, p.Media); err != nil {
			failure(w, err)
			return
		}
	}
	if expected := r.Header.Values("X-Muse-Expected-Intent"); len(expected) != 0 {
		if len(expected) != 1 {
			failure(w, core.ErrInvalid)
			return
		}
		in, err := decode(strings.NewReader(expected[0]))
		if err != nil || in.Key != c.Key {
			failure(w, core.ErrConflict)
			return
		}
		if _, err = h.Store.RecoverRequest(r.Context(), in.request(p)); err != nil {
			if errors.Is(err, core.ErrInvalid) {
				err = core.ErrConflict
			}
			failure(w, err)
			return
		}
		sum := sha256.Sum256([]byte(expected[0]))
		w.Header().Set("X-Muse-Verified-Intent-SHA256", hex.EncodeToString(sum[:]))
	}
	send(w, c)
}
func (h Handler) lookup(w http.ResponseWriter, r *http.Request) (Principal, core.Call, bool) {
	p, ok := h.principal(w, r)
	if !ok {
		return p, core.Call{}, false
	}
	c, err := h.Store.Get(r.Context(), p.Scope, r.PathValue("id"))
	if err != nil {
		failure(w, err)
		return p, c, false
	}
	if c.Media != p.Media {
		failure(w, core.ErrMissing)
		return p, c, false
	}
	if h.RequireCurrentGrant {
		if err := h.Store.CheckVisible(r.Context(), p.Scope, c.ID, p.Media); err != nil {
			failure(w, err)
			return p, core.Call{}, false
		}
	}
	return p, c, true
}
func (h Handler) get(w http.ResponseWriter, r *http.Request) {
	_, c, ok := h.lookup(w, r)
	if ok {
		send(w, c)
	}
}
func (h Handler) result(w http.ResponseWriter, r *http.Request) {
	p, c, ok := h.lookup(w, r)
	if !ok {
		return
	}
	slot := 0
	if r.URL.RawQuery != "" {
		n, e := strconv.Atoi(r.URL.Query().Get("output_index"))
		if e != nil || n < 0 || r.URL.RawQuery != "output_index="+strconv.Itoa(n) {
			failure(w, core.ErrInvalid)
			return
		}
		slot = n
	}
	if c.State != core.Succeeded && c.State != core.Incomplete {
		fail(w, 409, "result_unavailable")
		return
	}
	read := h.Store.Read
	if h.RequireCurrentGrant {
		read = h.Store.WorkOriginal
	}
	meta, body, err := read(r.Context(), p.Scope, c.ID, slot)
	if err != nil {
		failure(w, err)
		return
	}
	total, err := h.Store.OutputCount(r.Context(), p.Scope, c.ID)
	if err != nil {
		failure(w, err)
		return
	}
	w.Header().Set("X-Output-Count", strconv.Itoa(total))
	w.Header().Set("Content-Type", meta.MIME)
	w.Header().Set("Content-Length", strconv.Itoa(len(body)))
	w.Header().Set("X-Content-SHA256", meta.SHA256)
	w.Header().Set("X-Output-Index", strconv.Itoa(slot))
	w.Header().Set("X-Call-ID", c.ID)
	_, _ = w.Write(body)
}
