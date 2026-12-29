package workbench

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// Only the test catalog can list a model. Production admissions stay closed.
func TestDomainBudgetLoopback(t *testing.T) {
	root := os.Getenv("MUSE_DOMAIN_CHECKOUT")
	if root == "" {
		t.Skip("requires both local MCP checkouts")
	}
	sc := core.Scope{Org: "org", Project: "project", User: "member"}
	key := func() string { return rand.Text() + rand.Text() }
	c := Credentials{Station: "station", Management: key(), Image: key(), Video: key()}
	image, video := key(), key()
	path := filepath.Join(t.TempDir(), "budget.db")
	for _, phase := range []string{"closed", "image", "video", "both", "swapped", "wrong-project", "revoked-after-list", "none", "restored"} {
		t.Run(phase, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 60*time.Second)
			defer cancel()
			must := func(err error) {
				t.Helper()
				if err != nil {
					t.Fatal(err)
				}
			}
			db, err := core.Open(ctx, path)
			must(err)
			defer db.Close()
			enabled := []string{}
			denied := phase == "swapped" || phase == "wrong-project"
			revoke := phase == "revoked-after-list"
			for _, media := range []core.Media{core.Image, core.Video} {
				on := phase != "none" && (phase != "image" && phase != "video" || phase == string(media))
				must(db.SetGrant(ctx, sc.Org, "account", media, on))
				if on && phase != "closed" && !denied && !revoke {
					enabled = append(enabled, string(media))
				}
			}
			_, api, err := ManagedWithBudget(db, sc, c, image, video)
			must(err)
			if phase != "closed" {
				h := domainHandler(db, sc, c, image, video)
				h.EnabledModel = func(p channel.Principal, model, op string) bool {
					return p.Scope == sc && model == "muse-"+string(p.Media)+"-2"
				}
				api = h.Routes()
			}
			events := make(chan string, 16)
			srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				raw, e := io.ReadAll(io.LimitReader(r.Body, 4097))
				var req struct{ Action, Operation string }
				if e != nil || r.Method != "POST" || r.URL.RequestURI() != "/v1/budget" || len(raw) > 4096 ||
					bytes.Contains(raw, []byte("private")) || bytes.Contains(raw, []byte("vfa1_")) || json.Unmarshal(raw, &req) != nil {
					t.Error("unexpected request or material")
					w.WriteHeader(400)
					return
				}
				r.Body = io.NopCloser(bytes.NewReader(raw))
				res := httptest.NewRecorder()
				api.ServeHTTP(res, r)
				want := 200
				if denied {
					want = 403
				} else if revoke && req.Action == "quote" {
					want = 422
				} else if revoke && req.Action == "list" {
					domain, _, _ := strings.Cut(req.Operation, ".")
					if err := db.SetGrant(ctx, sc.Org, "account", core.Media(domain), false); err != nil {
						t.Error("revoke failed")
					}
				}
				if res.Code != want {
					t.Errorf("unexpected HTTP status %d", res.Code)
				}
				select {
				case events <- req.Operation + "/" + req.Action:
				default:
					t.Error("too many requests")
				}
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(res.Code)
				w.Write(res.Body.Bytes())
			}))
			defer srv.Close()
			ik, vk := image, video
			if phase == "swapped" {
				ik, vk = vk, ik
			}
			input, err := json.Marshal(map[string]any{"root": root, "url": srv.URL, "image": ik, "video": vk, "enabled": enabled, "denied": denied, "wrong_project": phase == "wrong-project", "revoke": revoke})
			must(err)
			cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/budget_domains.py")
			cmd.Stdin = bytes.NewReader(input)
			for _, k := range []string{"SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "PATH", "TMP", "TEMP", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "MUSE_TEST_DEPS"} {
				if value, ok := os.LookupEnv(k); ok {
					cmd.Env = append(cmd.Env, k+"="+value)
				}
			}
			if err = cmd.Run(); err != nil {
				t.Fatalf("MCP checks failed: %v (%d HTTP events)", err, len(events))
			}
			srv.Close()
			close(events)
			var got, want []string
			for event := range events {
				got = append(got, event)
			}
			listed := map[string]bool{}
			for _, op := range []string{"image.generate", "image.edit", "video.generate", "video.generate"} {
				domain, _, _ := strings.Cut(op, ".")
				want = append(want, op+"/list")
				if slices.Contains(enabled, domain) || revoke && !listed[domain] {
					want = append(want, op+"/quote")
					listed[domain] = true
				}
			}
			if !slices.Equal(got, want) {
				t.Fatal("wrong list/quote sequence", got)
			}
			pending, err := db.Pending(ctx, sc)
			must(err)
			catalog, err := db.Catalog(ctx, sc)
			must(err)
			if len(catalog.Works) != 0 || len(pending) != 0 {
				t.Fatal("budget created an order")
			}
		})
	}
}
