package workbench

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"sync"
	"sync/atomic"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// Recovery is deliberately independent of submission and catalog registration.
type RecoveryConfig struct {
	Account string
	Readers map[core.Media]channel.TextReaderBinding
}

type recoverySession struct {
	verification string
	recover      func(context.Context, string) error
	requests     map[string]bool
}

type desktopRecovery struct {
	account string
	lookup  func(context.Context, channel.Principal, string) (channel.ProjectTask, error)
	session atomic.Pointer[recoverySession]
	busy    sync.Mutex
}

// ManagedWithRecovery enables only the private Studio management operation.
// There is no route on the MCP execution listener or the local workbench.
func ManagedWithRecovery(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string, cfg RecoveryConfig) (http.Handler, http.Handler, error) {
	socket := desktopSocket()
	if socket == "" {
		return nil, nil, core.ErrInvalid
	}
	for _, binding := range cfg.Readers {
		for _, key := range []string{c.Management, c.Image, c.Video, imageBudget, videoBudget} {
			if binding.Token == key {
				return nil, nil, core.ErrInvalid
			}
		}
	}
	lookup, err := channel.NewTextLookup(sc, cfg.Account, cfg.Readers)
	if err != nil {
		return nil, nil, err
	}
	return managedHandlers(db, sc, c, imageBudget, videoBudget, nil, socket, &desktopRecovery{account: cfg.Account, lookup: lookup})
}

func (d *desktopRecovery) verified(ctx context.Context, db *core.Store, sc core.Scope, id, proof, socket string) {
	q, err := channel.NewTextRecovery(ctx, db, sc, d.account, proof, socket, d.lookup)
	if err != nil {
		d.session.Store(nil)
		return
	}
	d.session.Store(&recoverySession{verification: id, recover: q.Recover, requests: make(map[string]bool)})
}

func (s *recoverySession) claim(request string) bool {
	// The desktop lock serializes claims. A new verification discards this set.
	if s.requests[request] {
		return false
	}
	s.requests[request] = true
	return true
}

var recoveryID = regexp.MustCompile("^[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}$")

func (d *desktopRecovery) handler(client *http.Client, scope string) http.Handler {
	payload, _ := json.Marshal(map[string]string{"scope": scope})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		request := single(r, "X-Request-Id")
		var args []string
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 512))
		if r.URL.RawQuery != "" || single(r, "Content-Type") != "application/json" || !recoveryID.MatchString(request) ||
			dec.Decode(&args) != nil || dec.Decode(new(any)) != io.EOF || len(args) != 2 || !recoveryID.MatchString(args[0]) || !sessionID.MatchString(args[1]) {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		s := d.session.Load()
		if s == nil || !d.busy.TryLock() {
			w.WriteHeader(http.StatusConflict)
			return
		}
		defer d.busy.Unlock()
		req, err := http.NewRequestWithContext(r.Context(), "POST", "http://controller/status", bytes.NewReader(payload))
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		res, err := client.Do(req)
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		defer res.Body.Close()
		var current struct {
			desktopState
			VerificationID string `json:"verification_id"`
		}
		raw, err := io.ReadAll(io.LimitReader(res.Body, 2049))
		if err != nil || len(raw) > 2048 || res.StatusCode != 200 || json.Unmarshal(raw, &current) != nil ||
			current.Open || current.Session != "" || current.State != "idle" || current.Checked <= 0 || !current.Proxy ||
			current.Revision != args[1] || current.VerificationID != s.verification || d.session.Load() != s || !s.claim(request) {
			w.WriteHeader(http.StatusConflict)
			return
		}
		if err = s.recover(r.Context(), args[0]); err != nil {
			w.WriteHeader(http.StatusConflict)
			return
		}
		// Status and original availability are read through existing order APIs.
		w.WriteHeader(http.StatusNoContent)
	})
}
