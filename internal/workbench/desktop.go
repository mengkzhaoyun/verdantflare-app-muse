package workbench

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"regexp"
	"sync/atomic"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func desktopSocket() string {
	if os.Getenv("MUSE_DESKTOP") == "enabled" {
		return "/run/muse/control.sock"
	}
	return ""
}

var sessionID = regexp.MustCompile("^[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}$")

type desktopState struct {
	Open     bool   `json:"open"`
	Session  string `json:"session_id"`
	Revision string `json:"revision"`
	State    string `json:"state"`
	Proxy    bool   `json:"proxy"`
	Reason   string `json:"reason,omitempty"`
	Email    string `json:"email,omitempty"`
	Checked  int64  `json:"checked_at,omitempty"`
}

// Only the already authenticated Studio management mux can reach the local
// browser controller. Never forward request headers, URLs or arbitrary bodies.
func desktopRoutes(mux *http.ServeMux, sc core.Scope, socket string, db *core.Store) {
	desktopRoutesWithLog(mux, sc, socket, db, log.Default())
}

func desktopRoutesWithLog(mux *http.ServeMux, sc core.Scope, socket string, db *core.Store, logger *log.Logger) {
	desktopControllerRoutes(mux, sc, socket, db, logger, nil)
}

func desktopControllerRoutes(mux *http.ServeMux, sc core.Scope, socket string, db *core.Store, logger *log.Logger, recovery *desktopRecovery) {
	if socket == "" {
		return
	}
	client, scope := desktopClient(sc, socket)
	if recovery != nil {
		mux.Handle("POST /internal/muse/recover-text", recovery.handler(client, scope, false))
		if recovery.collect != nil {
			mux.Handle("POST /internal/muse/collect", recovery.collectionHandler(client, scope, db, sc))
		}
		if recovery.frame != nil {
			mux.Handle("POST /internal/muse/recover-frame", recovery.handler(client, scope, true))
		}
	}
	// Only remember a successful registration or lookup for this installation.
	// Browser verification can survive a failed ledger write or gateway restart.
	var acknowledged atomic.Pointer[string]
	for path, act := range map[string]string{"GET /v1/desktop": "status", "POST /v1/desktop/open": "open", "POST /v1/desktop/check": "check", "POST /v1/desktop/confirm": "confirm", "POST /v1/desktop/close": "close"} {
		mux.HandleFunc(path, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Cache-Control", "private, no-store")
			// Only fixed route names and allowlisted outcomes. Never log the
			// request, controller payload, account identity or underlying error.
			outcome := "interrupted"
			if act == "check" || act == "confirm" {
				defer func() { logger.Printf("desktop %s %s", act, outcome) }()
			}
			fail := func(status int, code string) {
				outcome = code
				w.WriteHeader(status)
				json.NewEncoder(w).Encode(map[string]string{"code": code})
			}
			if r.URL.RawQuery != "" || r.Method == "HEAD" {
				fail(400, "INVALID_REQUEST")
				return
			}
			var q struct {
				Revision string `json:"revision"`
				Session  string `json:"session_id"`
			}
			if act != "status" {
				decoder := json.NewDecoder(http.MaxBytesReader(w, r.Body, 512))
				decoder.DisallowUnknownFields()
				if decoder.Decode(&q) != nil || decoder.Decode(new(any)) != io.EOF || !sessionID.MatchString(q.Revision) ||
					(act == "open" && q.Session != "") || (act != "open" && !sessionID.MatchString(q.Session)) {
					fail(400, "INVALID_REQUEST")
					return
				}
			}
			if recovery != nil && (recovery.attach != nil || recovery.registration != nil || recovery.frame != nil) && (act == "check" || act == "confirm") {
				if !recovery.busy.TryLock() {
					fail(409, "DESKTOP_CHANGED")
					return
				}
				defer recovery.busy.Unlock()
				recovery.session.Store(nil)
			}
			data, _ := json.Marshal(map[string]string{"scope": scope, "revision": q.Revision, "session_id": q.Session})
			req, err := http.NewRequestWithContext(r.Context(), "POST", "http://controller/"+act, bytes.NewReader(data))
			if err != nil {
				fail(503, "DESKTOP_UNAVAILABLE")
				return
			}
			res, err := client.Do(req)
			if err != nil {
				fail(503, "DESKTOP_UNAVAILABLE")
				return
			}
			defer res.Body.Close()
			if res.StatusCode == 409 {
				fail(409, "DESKTOP_CHANGED")
				return
			}
			if res.StatusCode == 403 {
				fail(403, "DASHBOARD_DENIED")
				return
			}
			var reply struct {
				desktopState
				Proof          string `json:"account_proof"`
				VerificationID string `json:"verification_id"`
			}
			st := &reply.desktopState
			dec := json.NewDecoder(io.LimitReader(res.Body, 2048))
			if res.StatusCode != 200 || dec.Decode(&reply) != nil || dec.Decode(new(any)) != io.EOF || !sessionID.MatchString(st.Revision) ||
				(st.Open && !sessionID.MatchString(st.Session)) || (!st.Open && st.Session != "") {
				fail(503, "DESKTOP_UNAVAILABLE")
				return
			}
			switch st.Reason {
			case "settings", "tabs", "source", "center", "overview", "email", "loading":
			default:
				st.Reason = ""
			}
			switch st.State {
			case "idle", "login", "verify", "confirm", "verified", "mismatch", "offline", "unavailable":
			default:
				fail(503, "DESKTOP_UNAVAILABLE")
				return
			}
			if st.State == "verified" {
				if !st.Open || !st.Proxy || st.Checked <= 0 || db == nil {
					fail(503, "DESKTOP_UNAVAILABLE")
					return
				}
				var bindErr error
				switch {
				case act == "status":
					bindErr = db.CheckDesktopAccount(r.Context(), sc, reply.Proof)
				case (act == "check" || act == "confirm") && st.Session == q.Session && st.Revision != q.Revision:
					bindErr = db.BindDesktopAccount(r.Context(), sc, reply.Proof)
				default:
					fail(409, "DESKTOP_CHANGED")
					return
				}
				if bindErr == core.ErrAccess {
					st.State = "mismatch"
					st.Checked = 0
				} else if bindErr != nil {
					fail(503, "DESKTOP_UNAVAILABLE")
					outcome = "ledger_failed"
					return
				} else if sessionID.MatchString(reply.VerificationID) {
					id := reply.VerificationID
					acknowledged.Store(&id)
					if recovery != nil && (act == "check" || act == "confirm") {
						recovery.verified(r.Context(), db, sc, id, reply.Proof, socket)
					}
				}
			}
			if st.State == "idle" && st.Checked > 0 {
				if id := acknowledged.Load(); id == nil || *id != reply.VerificationID {
					st.Checked = 0
				}
			}
			if st.State != "confirm" && st.State != "verified" && st.State != "idle" {
				st.Email = ""
			}
			outcome = st.State
			json.NewEncoder(w).Encode(st)
		})
	}
}

func desktopClient(sc core.Scope, socket string) (*http.Client, string) {
	transport := &http.Transport{DisableKeepAlives: true, DialContext: func(ctx context.Context, _, _ string) (net.Conn, error) {
		return (&net.Dialer{}).DialContext(ctx, "unix", socket)
	}}
	client := &http.Client{Transport: transport, Timeout: 20 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	identity, _ := json.Marshal([]string{sc.Org, sc.User, sc.Project})
	scope := fmt.Sprintf("%x", sha256.Sum256(identity))
	return client, scope
}
