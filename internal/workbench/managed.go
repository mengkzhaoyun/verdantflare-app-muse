package workbench

import (
	"crypto/subtle"
	"encoding/json"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"net/http"
	"strings"
)

type Credentials struct {
	Station, Management, Image, Video string
}

func single(r *http.Request, key string) string {
	values := r.Header.Values(key)
	if len(values) != 1 {
		return ""
	}
	return values[0]
}
func bearer(r *http.Request, token string) bool {
	return subtle.ConstantTimeCompare([]byte(single(r, "Authorization")), []byte("Bearer "+token)) == 1
}

// Managed binds the installation to one personal project. Studio sends a
// station identity, while each domain service must supply the exact project.
func Managed(db *core.Store, sc core.Scope, c Credentials) (management, execution http.Handler, err error) {
	return ManagedWithBudget(db, sc, c, "", "")
}

// ManagedWithBudget optionally accepts separate, price-only domain identities.
func ManagedWithBudget(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string) (management, execution http.Handler, err error) {
	return ManagedWithDesktop(db, sc, c, imageBudget, videoBudget, nil)
}

// ManagedWithDesktop allows a private installation host to supply a validated
// desktop queue. Tokens, management routes and read permissions are unchanged.
func ManagedWithDesktop(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string, queue *channel.DesktopQueue) (management, execution http.Handler, err error) {
	return managedHandlers(db, sc, c, imageBudget, videoBudget, queue, desktopSocket(), nil)
}

func managedHandlers(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string, queue *channel.DesktopQueue, socket string, recovery *desktopRecovery) (management, execution http.Handler, err error) {
	if db == nil || strings.TrimSpace(c.Station) == "" || sc.Org == "" || sc.Project == "" || sc.User == "" {
		return nil, nil, errors.New("missing installation scope")
	}
	seen := map[string]bool{}
	for _, key := range []string{c.Management, c.Image, c.Video} {
		if len(key) < 32 || strings.ContainsAny(key, " \t\r\n") || seen[key] {
			return nil, nil, errors.New("three distinct service credentials required")
		}
		seen[key] = true
	}
	for _, key := range []string{imageBudget, videoBudget} {
		if key == "" {
			continue
		}
		if len(key) < 32 || strings.ContainsAny(key, " \t\r\n") || seen[key] {
			return nil, nil, errors.New("invalid budget credential")
		}
		seen[key] = true
	}
	ui := studioWithRecovery(db, sc, views(db, sc), socket, recovery)
	management = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if !bearer(r, c.Management) || !c.matches(sc, r) || single(r, "X-Station-Id") != c.Station || strings.TrimSpace(single(r, "X-Request-Id")) == "" {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusForbidden)
			w.Write([]byte(`{"code":"DASHBOARD_DENIED"}`))
			return
		}
		ui.ServeHTTP(w, r)
	})
	execution, err = executionRoutes(db, sc, c, imageBudget, videoBudget, queue, recovery)
	if err != nil {
		return nil, nil, err
	}
	return management, execution, nil
}

func executionRoutes(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string, queue *channel.DesktopQueue, recovery *desktopRecovery) (http.Handler, error) {
	handler := domainHandler(db, sc, c, imageBudget, videoBudget)
	if queue != nil {
		if err := queue.Attach(&handler, sc); err != nil {
			return nil, err
		}
	}
	orders := handler.Routes()
	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		w.Write([]byte(`{"schema_version":1,"alive":true}`))
	})
	mux.HandleFunc("GET /ready", func(w http.ResponseWriter, r *http.Request) {
		if err := db.Ready(r.Context()); err != nil {
			w.WriteHeader(503)
			return
		}
		w.WriteHeader(200)
	})
	mux.HandleFunc("GET /v1/capabilities", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "private, no-store")
		p, err := handler.Authenticate(r)
		if err != nil {
			http.Error(w, "forbidden", 403)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		var entries []channel.DesktopEntry
		if queue == nil && recovery != nil && recovery.registration != nil {
			entries, err = channel.ReadDirectory(r.Context(), db, sc, recovery.account, p, recovery.registration)
		} else {
			entries, err = queue.Directory(r.Context(), p)
		}
		if err != nil {
			w.WriteHeader(http.StatusServiceUnavailable)
			return
		}
		_ = json.NewEncoder(w).Encode(map[string]any{
			"schema_version": 1, "channel_id": "muse", "version": studioVersion, "channel_name": "Muse", "state": "available", "capabilities": entries,
		})
	})
	mux.Handle("/", orders)
	return mux, nil
}

func (c Credentials) matches(sc core.Scope, r *http.Request) bool {
	return single(r, "X-Organization-Id") == sc.Org && single(r, "X-User-Id") == sc.User &&
		(len(r.Header.Values("X-Station-Id")) == 0 || single(r, "X-Station-Id") == c.Station) &&
		(len(r.Header.Values("X-Project-Id")) == 0 || single(r, "X-Project-Id") == sc.Project)
}

func domainHandler(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string) channel.Handler {
	auth := func(r *http.Request) (channel.Principal, error) {
		if c.matches(sc, r) && single(r, "X-Project-Id") == sc.Project {
			imageKey, videoKey := c.Image, c.Video
			if r.URL.Path == "/v1/budget" {
				imageKey, videoKey = imageBudget, videoBudget
			}
			switch single(r, "X-Caller-Id") {
			case "image-mcp":
				if imageKey != "" && bearer(r, imageKey) {
					return channel.Principal{Scope: sc, Media: core.Image}, nil
				}
			case "video-mcp":
				if videoKey != "" && bearer(r, videoKey) {
					return channel.Principal{Scope: sc, Media: core.Video}, nil
				}
			}
		}
		return channel.Principal{}, core.ErrAccess
	}
	return channel.Handler{Store: db, Authenticate: auth, RequireCurrentGrant: true}
}
