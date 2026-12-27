// Package workbench serves the single-user loopback UI. It does not admit orders.
package workbench

import (
	"bytes"
	"crypto/subtle"
	"embed"
	"encoding/json"
	"net/http"
	"strconv"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

//go:embed index.html app.js app.css
var assets embed.FS

func views(store *core.Store, scope core.Scope) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("GET /works", func(w http.ResponseWriter, r *http.Request) {
		catalog, err := store.Catalog(r.Context(), scope)
		if err != nil {
			http.Error(w, "unavailable", 503)
			return
		}
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(catalog)
	})
	mux.HandleFunc("GET /original/{id}/{slot}", func(w http.ResponseWriter, r *http.Request) {
		slot, err := strconv.Atoi(r.PathValue("slot"))
		if err != nil || slot < 0 {
			http.NotFound(w, r)
			return
		}
		id := r.PathValue("id")
		meta, data, err := store.WorkOriginal(r.Context(), scope, id, slot)
		if err != nil {
			http.NotFound(w, r)
			return
		}
		w.Header().Set("Content-Type", meta.MIME)
		w.Header().Set("X-Content-SHA256", meta.SHA256)
		http.ServeContent(w, r, "", time.Time{}, bytes.NewReader(data))
	})
	mux.Handle("GET /", http.FileServerFS(assets))
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		w.Header().Set("X-Content-Type-Options", "nosniff")
		w.Header().Set("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
		mux.ServeHTTP(w, r)
	})
}

func Handler(store *core.Store, scope core.Scope, secret string) http.Handler {
	ui := views(store, scope)
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		name, password, ok := r.BasicAuth()
		if !ok || name != scope.User || len(secret) < 32 || subtle.ConstantTimeCompare([]byte(secret), []byte(password)) != 1 {
			w.Header().Set("WWW-Authenticate", `Basic realm="Muse"`)
			http.Error(w, "unauthorized", 401)
			return
		}
		ui.ServeHTTP(w, r)
	})
}
