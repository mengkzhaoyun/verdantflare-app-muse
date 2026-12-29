package workbench

import (
	"bufio"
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
			projectToken := key()
			var projectCalls, denyAt atomic.Int32
			project := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				if r.Method != "POST" || r.URL.RequestURI() != "/internal/v1/project/open" ||
					r.Header.Get("Authorization") != "Bearer "+projectToken || r.Header.Get("X-Organization-Id") != sc.Org ||
					r.Header.Get("X-Request-Id") == "" || json.NewDecoder(r.Body).Decode(&body) != nil ||
					len(body) != 2 || body["project_id"] != sc.Project || body["require_write"] != true {
					t.Error("wrong project service identity or permission")
					w.WriteHeader(403)
					return
				}
				if r.Header.Get("X-User-Id") != sc.User || projectCalls.Add(1) == denyAt.Load() {
					w.WriteHeader(403)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				io.WriteString(w, "{}")
			}))
			defer project.Close()
			run := func(ctx context.Context, mode string, cfg map[string]string, out any) error {
				cfg["project_url"], cfg["project_token"] = project.URL, projectToken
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
			readToken := key()
			origin, stopReader := startDomainReader(t, ctx, media, work, account, readToken, project.URL, projectToken, "lookup")
			defer stopReader()
			bindings := map[core.Media]channel.TextReaderBinding{media: {Origin: origin, Token: readToken}}
			lookup, err := channel.NewTextLookup(sc, account, bindings)
			check(t, err)
			bindings[media] = channel.TextReaderBinding{Origin: origin, Token: token}
			wrong, err := channel.NewTextLookup(sc, account, bindings)
			check(t, err)
			model := "muse-" + string(media) + "-2"
			op := string(media) + ".generate"
			host := channel.DesktopHost{Account: account, Registration: func(channel.Principal) channel.DesktopRegistration {
				return channel.DesktopRegistration{Channel: "muse", LeaseValid: true, Capabilities: []channel.DesktopDeclaration{{ID: "test." + string(media), Media: media, Model: model, Operation: op, State: "enabled"}}}
			}, Allowed: func(p channel.Principal, m, o string) bool {
				return p.Scope == sc && p.Media == media && m == model && o == op
			},
				Lookup: lookup, Open: func(context.Context, core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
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
			p := channel.Principal{Scope: sc, Media: media}
			if _, err = wrong(ctx, p, first); err == nil {
				t.Fatal("execution credential read task")
			}
			before := projectCalls.Load()
			if before == 0 {
				t.Fatal("no project checks on creation")
			}
			denyAt.Store(before + 2)
			if _, err = lookup(ctx, p, first); err == nil || projectCalls.Load() != before+2 {
				t.Fatal("revocation during lookup ignored")
			}
			task, err := lookup(ctx, p, first)
			check(t, err)
			if task.Intent.Task != first || task.Intent.Key != "my-task" {
				t.Fatal("wrong task")
			}
			inputToken := key()
			inputURL, stopInput := startDomainReader(t, ctx, media, work, account, inputToken, project.URL, projectToken, "input")
			defer stopInput()
			input := func(credential, digest string, want int) {
				t.Helper()
				fields := []string{"input-v1", sc.Org, sc.User, sc.Project, string(media), account, first, task.Intent.Key, digest}
				payload, _ := json.Marshal(fields)
				req, e := http.NewRequestWithContext(ctx, "POST", inputURL+"/internal/muse/text-input", bytes.NewReader(payload))
				check(t, e)
				req.Header.Set("Authorization", "Bearer "+credential)
				req.Header.Set("Content-Type", "application/json")
				res, e := http.DefaultClient.Do(req)
				check(t, e)
				defer res.Body.Close()
				data, e := io.ReadAll(res.Body)
				check(t, e)
				if res.StatusCode != want || res.Header.Get("Cache-Control") != "no-store" || (want == 403 && len(data) != 0) {
					t.Fatalf("input response status=%d size=%d expected=%d", res.StatusCode, len(data), want)
				}
				if want == 200 && (!bytes.Contains(data, []byte("private lake")) || bytes.Contains(data, []byte("channel_authority"))) {
					t.Fatal("wrong input response")
				}
			}
			input(token, task.Intent.Digest, 403)
			input(readToken, task.Intent.Digest, 403)
			input(inputToken, fmt.Sprintf("%064d", 0), 403)
			denyAt.Store(projectCalls.Load() + 2)
			input(inputToken, task.Intent.Digest, 403)
			input(inputToken, task.Intent.Digest, 200)
			var cancelled bool
			check(t, run(ctx, "cancel", map[string]string{"account": account, "task": first}, &cancelled))
			if !cancelled {
				t.Fatal("cancel failed")
			}
			input(inputToken, task.Intent.Digest, 403)
			if _, err = lookup(ctx, p, first); err != nil {
				t.Fatal("cancellation hid history")
			}
			p.Scope.User = "other"
			if _, err = lookup(ctx, p, first); err == nil {
				t.Fatal("other owner read task")
			}
			pending, err := db.Pending(ctx, sc)
			check(t, err)
			if len(pending) != 1 || posts.Load() != 1 {
				t.Fatal("unexpected admissions", len(pending), posts.Load())
			}
		})
	}
}

func startDomainReader(t *testing.T, ctx context.Context, media core.Media, work, account, readToken, projectURL, projectToken, mode string) (string, func()) {
	t.Helper()
	reader := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/create.py", string(media), work, mode)
	reader.Stderr = os.Stderr
	in, err := reader.StdinPipe()
	check(t, err)
	out, err := reader.StdoutPipe()
	check(t, err)
	check(t, reader.Start())
	closeReader := func() {
		in.Close()
		if e := reader.Wait(); e != nil {
			t.Error("reader failed", e)
		}
	}
	check(t, json.NewEncoder(in).Encode(map[string]string{"account": account, "token": readToken, "project_url": projectURL, "project_token": projectToken}))
	lines := bufio.NewScanner(out)
	if !lines.Scan() {
		closeReader()
		t.Fatal("lookup unavailable")
	}
	origin := lines.Text()
	return origin, closeReader
}
