package workbench

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"log"
	"net/http"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

const studioVersion = "0.1.13"
const partSize = 2 << 20

func InstalledVersion() string { return studioVersion }

func studioRoutes(db *core.Store, sc core.Scope, local http.Handler) http.Handler {
	return studioWithRecovery(db, sc, local, desktopSocket(), nil)
}

func studioWithRecovery(db *core.Store, sc core.Scope, local http.Handler, socket string, recovery *desktopRecovery) http.Handler {
	mux := http.NewServeMux()
	desktopControllerRoutes(mux, sc, socket, db, log.Default(), recovery)
	files := map[string]string{}
	for name, mime := range map[string]string{"index.html": "text/html", "app.js": "text/javascript", "app.css": "text/css"} {
		data, err := assets.ReadFile(name)
		if err != nil {
			panic(err)
		}
		files[name] = fmt.Sprintf("%x", sha256.Sum256(data))
		mux.HandleFunc("GET /internal/dashboard/"+name, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", mime+"; charset=utf-8")
			w.Write(data)
		})
	}
	index, _ := json.Marshal(map[string]any{"schemaVersion": 1, "files": files})
	declaration, _ := json.Marshal(map[string]any{
		"schemaVersion": 1, "appId": "muse", "appVersion": studioVersion,
		"dashboard": map[string]any{
			"entryRef": "dashboard/index.html", "artifactDigest": fmt.Sprintf("sha256:%x", sha256.Sum256(index)),
			"adapter": "wujie", "sdkMajor": 1, "minimumSdkVersion": "1.2.0",
			"requiredCapabilities": []string{"app.request"}, "optionalCapabilities": []string{},
			"appApiPolicyRef": "muse-management-v1", "keepAlive": false,
		},
	})
	for path, data := range map[string][]byte{"/internal/dashboard-index": index, "/internal/dashboard-declaration": declaration} {
		mux.HandleFunc("GET "+path, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			w.Write(data)
		})
	}
	mux.HandleFunc("GET /v1/works", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		catalog, err := db.Catalog(r.Context(), sc)
		if err != nil {
			w.WriteHeader(503)
			return
		}
		json.NewEncoder(w).Encode(catalog)
	})
	mux.HandleFunc("POST /v1/media", func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		fail := func(status int, code string) {
			w.WriteHeader(status)
			json.NewEncoder(w).Encode(map[string]string{"code": code})
		}
		var q struct {
			ID     string `json:"id"`
			Slot   *int   `json:"slot"`
			Offset *int   `json:"offset"`
		}
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 1024))
		dec.DisallowUnknownFields()
		if r.URL.RawQuery != "" || dec.Decode(&q) != nil || dec.Decode(new(any)) != io.EOF || q.ID == "" || q.Slot == nil || *q.Slot < 0 || q.Offset == nil || *q.Offset < 0 || *q.Offset%partSize != 0 {
			fail(400, "INVALID_REQUEST")
			return
		}
		meta, data, err := db.WorkOriginal(r.Context(), sc, q.ID, *q.Slot)
		if err != nil || *q.Offset >= len(data) {
			fail(404, "MEDIA_UNAVAILABLE")
			return
		}
		end := min(len(data), *q.Offset+partSize)
		json.NewEncoder(w).Encode(map[string]any{"mime": meta.MIME, "size": meta.Size, "sha256": meta.SHA256, "offset": *q.Offset, "data": data[*q.Offset:end]})
	})
	mux.Handle("/", local)
	return mux
}
