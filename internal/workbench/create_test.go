package workbench

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"sync/atomic"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestManagedCreate(t *testing.T) {
	if os.Getenv("MUSE_DOMAIN_CHECKOUT") == "" || os.Getenv("MUSE_TEST_DEPS") == "" {
		t.Skip("requires local MCP services and dependencies")
	}
	for _, media := range []core.Media{core.Image, core.Video} {
		t.Run(string(media), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 90*time.Second)
			defer cancel()
			work := t.TempDir()
			db, err := core.Open(ctx, filepath.Join(work, "calls.db"))
			check(t, err)
			defer db.Close()
			sc := core.Scope{Org: "org", User: "owner", Project: "project"}
			key := func() string { return rand.Text() + rand.Text() }
			c := Credentials{"station", key(), key(), key()}
			token := c.Image
			if media == core.Video {
				token = c.Video
			}
			proof := fmt.Sprintf("%x", sha256.Sum256([]byte(key())))
			identity, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
			account := fmt.Sprintf("muse_%x", sha256.Sum256(identity))
			check(t, db.BindDesktopAccount(ctx, sc, proof))
			check(t, db.SetGrant(ctx, sc.Org, account, media, true))
			run := func(ctx context.Context, mode string, cfg map[string]string, out any) error {
				raw, _ := json.Marshal(cfg)
				cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/create.py", string(media), work, mode)
				cmd.Stdin = bytes.NewReader(raw)
				cmd.Stderr = os.Stderr
				data, e := cmd.Output()
				if e != nil {
					return e
				}
				if bytes.Contains(data, []byte("private lake")) {
					return core.ErrInvalid
				}
				return json.Unmarshal(data, out)
			}
			model := "muse-" + string(media) + "-2"
			op := string(media) + ".generate"
			host := channel.DesktopHost{Account: account, Registration: func(channel.Principal) channel.DesktopRegistration {
				return channel.DesktopRegistration{Channel: "muse", LeaseValid: true, Capabilities: []channel.DesktopDeclaration{{ID: "test." + string(media), Media: media, Model: model, Operation: op, State: "enabled"}}}
			}, Allowed: func(p channel.Principal, m, o string) bool {
				return p.Scope == sc && p.Media == media && m == model && o == op
			},
				Lookup: func(ctx context.Context, p channel.Principal, id string) (channel.ProjectTask, error) {
					var task channel.ProjectTask
					if p.Scope != sc || p.Media != media {
						return task, core.ErrAccess
					}
					e := run(ctx, "lookup", map[string]string{"task": id, "account": account}, &task)
					return task, e
				}, Open: func(context.Context, core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
					t.Error("creation launched a browser")
					return nil, nil, nil, core.ErrAccess
				}}
			q, err := channel.NewDesktopQueue(ctx, db, sc, proof, host)
			check(t, err)
			_, api, err := ManagedWithDesktop(db, sc, c, key(), key(), q)
			check(t, err)
			var posts atomic.Int32
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					posts.Add(1)
				}
				api.ServeHTTP(w, r)
			}))
			defer server.Close()
			var first string
			for range 2 {
				var task string
				check(t, run(ctx, "create", map[string]string{"origin": server.URL, "token": token, "account": account}, &task))
				if task == "" || first != "" && task != first {
					t.Fatal("changed domain task")
				}
				first = task
			}
			pending, err := db.Pending(ctx, sc)
			check(t, err)
			if len(pending) != 1 || posts.Load() != 1 {
				t.Fatal("unexpected admissions", len(pending), posts.Load())
			}
		})
	}
}
