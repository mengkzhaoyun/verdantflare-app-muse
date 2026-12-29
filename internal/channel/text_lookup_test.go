package channel

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestInvalidDomainTrust(t *testing.T) {
	bad := filepath.Join(t.TempDir(), "invalid.pem")
	if err := os.WriteFile(bad, []byte("not a certificate"), 0600); err != nil {
		t.Fatal(err)
	}
	for _, path := range []string{"relative.pem", bad, bad + ".missing"} {
		t.Setenv("MUSE_DOMAIN_CA_FILE", path)
		if client, err := domainClient(); client != nil || err != core.ErrInvalid {
			t.Fatal("accepted invalid internal trust")
		}
		if privateClient().Transport.(*http.Transport).TLSClientConfig != nil {
			t.Fatal("discovery changed trust")
		}
	}
}

func TestTextLookupIsolation(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	key := strings.Repeat("x", 32)
	for _, origin := range []string{"http://remote", "https://user@host", "https://host/path", "http://127.0.0.1:65536", "https://host?x"} {
		if _, err := NewTextLookup(sc, "account", map[core.Media]TextReaderBinding{core.Image: {origin, key}}); err == nil {
			t.Fatal("invalid origin")
		}
	}
	if _, err := NewTextLookup(sc, "account", map[core.Media]TextReaderBinding{core.Image: {"https://images", key}, core.Video: {"https://videos", key}}); err == nil {
		t.Fatal("shared credential")
	}
	for _, fault := range []string{"redirect", "wrong-user", "wrong-task", "extra", "oversize", "malformed"} {
		t.Run(fault, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.URL.Path != "/internal/muse/text-intent" {
					t.Error("followed redirect")
					return
				}
				var echo []string
				if json.NewDecoder(r.Body).Decode(&echo) != nil || len(echo) != 7 {
					t.Error("bad request")
					return
				}
				w.Header().Set("Content-Type", "application/json")
				in := intent{1, "task", "key", "account", "muse-image-2", "generate", strings.Repeat("a", 64)}
				switch fault {
				case "redirect":
					http.Redirect(w, r, "/other", http.StatusTemporaryRedirect)
					return
				case "wrong-user":
					echo[2] = "other"
				case "wrong-task":
					in.Task = "other"
				case "extra":
					json.NewEncoder(w).Encode([]any{echo, in, "extra"})
					return
				case "oversize":
					w.Write([]byte(strings.Repeat(" ", 8192)))
				case "malformed":
					in.Digest = "x"
				}
				json.NewEncoder(w).Encode([]any{echo, in})
			}))
			defer server.Close()
			lookup, err := NewTextLookup(sc, "account", map[core.Media]TextReaderBinding{core.Image: {server.URL, key}})
			if err != nil {
				t.Fatal(err)
			}
			if _, err = lookup(t.Context(), Principal{sc, core.Image}, "task"); err == nil {
				t.Fatal("bad response accepted")
			}
		})
	}
}

func TestProjectImageLookup(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	actor := Principal{sc, core.Image}
	key := strings.Repeat("i", 32)
	revision := "00000000-0000-4000-8000-000000000001"
	base := "vfa1_00000000-0000-7000-8000-000000000001"
	ref := "vfa1_00000000-0000-7000-8000-000000000002"
	digest := strings.Repeat("b", 64)
	for _, tc := range []struct {
		name, op string
		pins     []string
		ok       bool
	}{
		{"edit with reference", "edit", []string{"edit", revision, base, digest, ref, digest}, true},
		{"missing base", "edit", []string{}, false},
		{"no references", "generate", []string{"reference", revision}, false},
		{"wrong operation", "generate", []string{"edit", revision, base, digest}, false},
		{"wrong revision", "edit", []string{"edit", "latest", base, digest}, false},
		{"truncated", "edit", []string{"edit", revision, base, digest, ref}, false},
		{"wrong digest", "generate", []string{"reference", revision, ref, "bad"}, false},
		{"wrong version", "edit", []string{"edit", revision, "bad", digest}, false},
		{"null", "generate", nil, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var echo []string
				if r.Header.Get("Authorization") != "Bearer "+key || json.NewDecoder(r.Body).Decode(&echo) != nil || len(echo) != 7 || echo[0] != "image-v1" || echo[3] != sc.Project {
					t.Error("unexpected identity")
					return
				}
				w.Header().Set("Content-Type", "application/json")
				json.NewEncoder(w).Encode([]any{echo, intent{1, "task", "key", "account", "muse-image-2", tc.op, digest}, tc.pins})
			}))
			defer srv.Close()
			lookup, err := NewProjectImageLookup(sc, "account", TextReaderBinding{srv.URL, key})
			must(t, err)
			for _, p := range []Principal{{sc, core.Video}, {core.Scope{Org: sc.Org, User: sc.User, Project: "other"}, core.Image}} {
				if _, e := lookup(t.Context(), p, "task"); e != core.ErrAccess {
					t.Fatal("incorrect principal")
				}
			}
			got, e := lookup(t.Context(), actor, "task")
			if (e == nil) != tc.ok {
				t.Fatalf("unexpected result: %v", e)
			}
			if tc.ok && (got.Artifact != base || len(got.References) != 1 || got.References[0].Artifact != ref) {
				t.Fatal("wrong attachment roles")
			}
		})
	}
}
