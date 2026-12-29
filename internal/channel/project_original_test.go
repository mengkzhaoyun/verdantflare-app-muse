package channel

import (
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestOriginalReaderRejectsPartialSet(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	sum := sha256.Sum256([]byte("base"))
	digest := hex.EncodeToString(sum[:])
	id := "vfa1_00000000-0000-7000-8000-000000000001"
	ref := "vfa1_00000000-0000-7000-8000-000000000002"
	req := core.Request{Scope: sc, Account: "account", DomainTask: "task", Key: "key", Media: core.Image, Model: "muse-image-2", Operation: "edit", InputHash: digest,
		Import: &core.ProjectInput{Revision: "00000000-0000-4000-8000-000000000001", Artifact: id, SHA256: digest, References: []core.Reference{{Artifact: ref, SHA256: digest}}}}
	for _, fault := range []string{"denied", "digest", "cache", "encoding", "type", "truncated", "oversize", "redirect"} {
		t.Run(fault, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var fields []string
				if r.Method != "POST" || r.URL.Path != "/internal/muse/project-original" || json.NewDecoder(r.Body).Decode(&fields) != nil || len(fields) != 14 || fields[9] != "edit" {
					t.Error("bad request")
					return
				}
				w.Header().Set("Content-Type", "application/octet-stream")
				w.Header().Set("Cache-Control", "no-store")
				if fields[11] == "0" && fields[12] == id {
					w.Write([]byte("base"))
					return
				}
				if fields[11] != "1" || fields[12] != ref {
					t.Error("wrong order")
				}
				switch fault {
				case "denied":
					w.WriteHeader(403)
					return
				case "digest":
					w.Write([]byte("fake"))
					return
				case "cache":
					w.Header().Del("Cache-Control")
				case "encoding":
					w.Header().Set("Content-Encoding", "gzip")
				case "type":
					w.Header().Set("Content-Type", "application/json")
				case "truncated":
					w.Header().Set("Content-Length", "5")
				case "oversize":
					w.Header().Set("Content-Length", "268435457")
				case "redirect":
					http.Redirect(w, r, "/redirect", 307)
					return
				}
				w.Write([]byte("base"))
			}))
			defer server.Close()
			read, err := NewProjectOriginalReader(sc, "account", TextReaderBinding{server.URL, strings.Repeat("o", 32)})
			must(t, err)
			if data, refs, e := read(t.Context(), req); e == nil || data != nil || refs != nil {
				t.Fatal("released partial image set")
			}
		})
	}
}
