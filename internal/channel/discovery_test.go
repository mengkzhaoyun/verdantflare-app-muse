package channel

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestDiscoverySnapshot(t *testing.T) {
	const prefix = "/verdantflare/channels/v1/scope/muse/"
	const version = "0.1.13"
	for _, test := range []string{"valid", "disabled", "stale", "future", "wrong-lease", "wrong-id", "expired", "conflict", "old", "wrong-url", "service", "version", "duplicate", "truncated", "foreign", "redirect", "invalid-token", "empty"} {
		t.Run(test, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != "POST" {
					t.Error("unexpected method")
					return
				}
				enc := json.NewEncoder(w)
				if r.URL.Path == "/v3/auth/authenticate" {
					var cfg map[string]string
					if json.NewDecoder(r.Body).Decode(&cfg) != nil || cfg["name"] != "reader" || cfg["password"] != "secret" || r.Header.Get("Authorization") != "" {
						t.Error("auth")
					}
					if test == "redirect" {
						http.Redirect(w, r, "/unexpected", 307)
						return
					}
					if test == "invalid-token" {
						enc.Encode(map[string]string{"token": "bad token"})
						return
					}
					enc.Encode(map[string]string{"token": "private"})
					return
				}
				if r.Header.Get("Authorization") != "private" {
					t.Error("missing authorization")
				}
				switch r.URL.Path {
				case "/v3/kv/range":
					var q struct {
						Key   []byte
						End   []byte `json:"range_end"`
						Limit int
					}
					if json.NewDecoder(r.Body).Decode(&q) != nil || string(q.Key) != prefix || string(q.End) != strings.TrimSuffix(prefix, "/")+"0" || q.Limit != 512 {
						t.Error("wrong range")
					}
					status := map[string]any{"state": "enabled", "observed_at": time.Now().UTC()}
					entry := map[string]any{"schema_version": 1, "service_identity": "muse", "execution_url": museOrigin, "generation": 2, "version": version,
						"capabilities": []DesktopDeclaration{{ID: "image.generate.muse-image-2", Media: core.Image, Model: "muse-image-2", Operation: "image.generate", State: "enabled"}}}
					lease := "27"
					switch test {
					case "disabled":
						status["state"] = "disabled"
					case "stale":
						status["observed_at"] = time.Now().Add(-5 * time.Minute)
					case "future":
						status["observed_at"] = time.Now().Add(time.Hour)
					case "wrong-lease":
						lease = "28"
					case "wrong-url":
						entry["execution_url"] = museOrigin + "/other"
					case "service":
						entry["service_identity"] = "other"
					case "version":
						entry["version"] = "0.0.1"
					case "empty":
						entry["capabilities"] = []any{}
					}
					var kv []map[string]any
					add := func(k, l string, obj any) {
						v, _ := json.Marshal(obj)
						kv = append(kv, map[string]any{"key": []byte(k), "value": v, "lease": l})
					}
					add(prefix+"status", "27", status)
					add(prefix+"instances/current", lease, entry)
					switch test {
					case "conflict":
						add(prefix+"instances/second", lease, entry)
					case "old":
						entry["generation"] = 3
						add(prefix+"instances/new", "29", entry)
					case "duplicate":
						add(prefix+"status", "27", status)
					case "foreign":
						add("/other/status", "27", status)
					case "valid":
						entry["generation"] = 1
						add(prefix+"instances/old", "26", entry)
					}
					enc.Encode(map[string]any{"kvs": kv, "more": test == "truncated"})
				case "/v3/lease/timetolive":
					var q map[string]string
					if json.NewDecoder(r.Body).Decode(&q) != nil || q["ID"] != "27" {
						t.Error("lease")
					}
					resp := map[string]string{"ID": "27", "TTL": "20"}
					if test == "expired" {
						resp["TTL"] = "0"
					}
					if test == "wrong-id" {
						resp["ID"] = "15"
					}
					enc.Encode(resp)
				default:
					t.Error("unexpected registry request")
				}
			}))
			defer server.Close()
			d := Discovery{Endpoint: server.URL, ScopeID: "scope", Username: "reader", Password: "secret"}
			result := d.read(t.Context(), privateClient(), version)
			if result.LeaseValid != (test == "valid" || test == "empty") || (test == "valid" && len(result.Capabilities) != 1) || (test != "valid" && len(result.Capabilities) != 0) {
				t.Fatal("unexpected registration", result)
			}
		})
	}
}

func TestDiscoveryBinding(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	d := Discovery{ScopeID: "scope", Username: "reader", Password: "secret"}
	for _, origin := range []string{"http://localhost:2379", "http://" + registryHost + "/", "https://user@" + registryHost} {
		d.Endpoint = origin
		if _, err := d.Registration(sc, "version"); err == nil {
			t.Fatal("untrusted origin")
		}
	}
	d.Endpoint = "https://" + registryHost
	read, err := d.Registration(sc, "version")
	if err != nil || read(Principal{Media: core.Image}).LeaseValid {
		t.Fatal("scope")
	}
	d.ScopeID = "../other"
	if _, err = d.Registration(sc, "version"); err == nil {
		t.Fatal("invalid scope")
	}
}
