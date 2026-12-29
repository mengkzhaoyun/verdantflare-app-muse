package workbench

import (
	"net/http"
	"strings"
)

// SplitOrderTransport preserves the existing probes and quotation routes while
// reserving the calls API for the dedicated TLS listener.
func SplitOrderTransport(execution http.Handler) (http.Handler, http.Handler) {
	status := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/health", "/ready", "/v1/budget", "/v1/capabilities":
			execution.ServeHTTP(w, r)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	})
	orders := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.TLS == nil || (r.URL.Path != "/v1/calls" && !strings.HasPrefix(r.URL.Path, "/v1/calls/")) {
			w.WriteHeader(http.StatusNotFound)
			return
		}
		execution.ServeHTTP(w, r)
	})
	return status, orders
}
