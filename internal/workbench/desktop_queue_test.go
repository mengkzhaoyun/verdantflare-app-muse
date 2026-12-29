package workbench

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

type writerCloser struct{ io.Writer }

func (writerCloser) Close() error { return nil }

type desktopProcess struct {
	io.ReadCloser
	io.WriteCloser
}

func (p desktopProcess) Close() error {
	p.WriteCloser.Close()
	return p.ReadCloser.Close()
}

func TestManagedDesktopQueue(t *testing.T) {
	testManagedDesktopQueue(t, false)
}

func TestManagedDesktopQueueRecovery(t *testing.T) {
	if os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" || os.Getenv("MUSE_TEST_DEPS") == "" || os.Getenv("MUSE_DOMAIN_CHECKOUT") == "" {
		t.Skip("requires offline browser, local originals and both task stores")
	}
	testManagedDesktopQueue(t, true)
}

func testManagedDesktopQueue(t *testing.T, recoverMissing bool) {
	for _, media := range []core.Media{core.Image, core.Video} {
		t.Run(string(media), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 90*time.Second)
			defer cancel()
			db, err := core.Open(ctx, filepath.Join(t.TempDir(), "orders.db"))
			check(t, err)
			defer db.Close()
			sc := core.Scope{Org: "org", User: "owner", Project: "project"}
			key := func() string { return rand.Text() + rand.Text() }
			c := Credentials{"station", key(), key(), key()}
			ib, vb := key(), key()
			token, budget, selector := c.Image, ib, "engine"
			if media == core.Video {
				token, budget, selector = c.Video, vb, "route"
			}
			// Same synthetic profile as the offline Chromium fixture.
			const proof = "2183e51b628725b7f9e177be0575704c03cf625a6a8002ade381f7bb1bb2bb66"
			identity, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
			account := fmt.Sprintf("muse_%x", sha256.Sum256(identity))
			model := "muse-" + string(media) + "-2"
			params, _ := json.Marshal(map[string]string{selector: "muse", "project_id": sc.Project, "model": model, "prompt": "test prompt"})
			body, _ := json.Marshal(map[string]any{"schema_version": 1, "domain_task_id": "task-composer", "idempotency_key": "composer", "channel_account_id": account, "model_id": model, "operation": "generate", "input_sha256": fmt.Sprintf("%x", sha256.Sum256(params))})
			var task channel.ProjectTask
			task.Scope.Org, task.Scope.User, task.Scope.Project = sc.Org, sc.User, sc.Project
			task.Media, task.Kind, task.Purpose = media, "text", "generate"
			check(t, json.Unmarshal(body, &task.Intent))
			mode := "normal"
			work := t.TempDir()
			if os.Getenv("MUSE_DOMAIN_CHECKOUT") != "" && os.Getenv("MUSE_BROWSER_TEST") == "1" {
				mode = "stored"
				prepare := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../core/testdata/stored.py", string(media), work)
				prepare.Stderr = os.Stderr
				prepare.Stdin = strings.NewReader(account + "\n")
				snapshot, e := prepare.Output()
				check(t, e)
				if bytes.Contains(snapshot, []byte("prompt")) {
					t.Fatal("prompt exposed in private lookup")
				}
				task = channel.ProjectTask{}
				check(t, json.Unmarshal(snapshot, &task))
				body, e = json.Marshal(task.Intent)
				check(t, e)
			}
			enabled, opens := false, 0
			stopOnOpen, changeGrant := false, false
			var onOpen func()
			projectAllowed := true
			var rejected bytes.Buffer
			var process *exec.Cmd
			var readerConfig []byte
			declaration := channel.DesktopDeclaration{ID: "test." + string(media), Media: media, Model: model, Operation: string(media) + ".generate", State: "enabled"}
			registration := channel.DesktopRegistration{Channel: "muse", LeaseValid: true, Capabilities: []channel.DesktopDeclaration{declaration}}
			host := channel.DesktopHost{
				Registration: func(channel.Principal) channel.DesktopRegistration {
					if changeGrant {
						changeGrant = false
						check(t, db.SetGrant(ctx, sc.Org, account, media, false))
						check(t, db.SetGrant(ctx, sc.Org, account, media, true))
					}
					return registration
				},
				Account: account,
				Allowed: func(p channel.Principal, m, op string) bool {
					return enabled && p.Media == media && m == model && op == string(media)+".generate"
				},
				Lookup: func(_ context.Context, p channel.Principal, id string) (channel.ProjectTask, error) {
					if !projectAllowed || p.Scope != sc || p.Media != media || id != task.Intent.Task {
						return channel.ProjectTask{}, core.ErrAccess
					}
					return task, nil
				},
				Open: func(ctx context.Context, r core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
					if stopOnOpen {
						onOpen()
						payload, _ := json.Marshal([]string{proof, "check"})
						return desktopProcess{io.NopCloser(bytes.NewReader(append(payload, '\n'))), writerCloser{&rejected}}, nil, nil, nil
					}
					opens++
					if os.Getenv("MUSE_BROWSER_TEST") != "1" {
						return nil, nil, nil, core.ErrBusy
					}
					process = exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../core/testdata/composer.py", string(r.Media), mode, work, r.DomainTask)
					if recoverMissing {
						process.Args = append(process.Args, "recover")
						process.Env = append(os.Environ(), "TEST_INPUT_READER="+string(readerConfig))
						pipe := openTestSender(t, ctx, sc, account, r, process)
						return pipe, nil, nil, nil
					}
					process.Stderr = os.Stderr
					out, e := process.StdoutPipe()
					check(t, e)
					in, e := process.StdinPipe()
					check(t, e)
					check(t, process.Start())
					_, e = io.WriteString(in, account+"\n")
					check(t, e)
					return desktopProcess{out, in}, nil, nil, nil
				},
			}
			defer func() {
				if process != nil && process.Process != nil && process.ProcessState == nil {
					cancel()
					process.Wait()
				}
			}()
			if _, err := channel.NewDesktopQueue(ctx, db, sc, proof, host); err != core.ErrAccess {
				t.Fatal("unbound queue")
			}
			check(t, db.BindDesktopAccount(ctx, sc, proof))
			if _, err := channel.NewDesktopQueue(ctx, db, sc, strings.Repeat("2", 64), host); err != core.ErrAccess {
				t.Fatal("unverified owner")
			}
			q, err := channel.NewDesktopQueue(ctx, db, sc, proof, host)
			check(t, err)
			_, api, err := ManagedWithDesktop(db, sc, c, ib, vb, q)
			check(t, err)
			request := func(method, path, credential string, payload []byte, status int) string {
				t.Helper()
				req := httptest.NewRequest(method, path, bytes.NewReader(payload))
				req.Header.Set("Authorization", "Bearer "+credential)
				req.Header.Set("X-Caller-Id", string(media)+"-mcp")
				req.Header.Set("X-Organization-Id", sc.Org)
				req.Header.Set("X-User-Id", sc.User)
				req.Header.Set("X-Project-Id", sc.Project)
				rr := httptest.NewRecorder()
				api.ServeHTTP(rr, req)
				if rr.Code != status || strings.Contains(rr.Body.String(), proof) || strings.Contains(rr.Body.String(), account) {
					t.Fatalf("unexpected response %d", rr.Code)
				}
				return rr.Body.String()
			}
			quote := []byte(fmt.Sprintf(`{"action":"quote","operation":"%s.generate","model_id":"%s","spec":{},"count":1}`, media, model))
			directory := func(want string) {
				t.Helper()
				raw := request("GET", "/v1/capabilities", token, nil, 200)
				var doc struct{ Capabilities []channel.DesktopEntry }
				check(t, json.Unmarshal([]byte(raw), &doc))
				if doc.Capabilities == nil {
					t.Fatal("null catalog")
				}
				if want == "" {
					if len(doc.Capabilities) != 0 {
						t.Fatal("unexpected catalog entry")
					}
					return
				}
				if len(doc.Capabilities) != 1 || doc.Capabilities[0].Model != model || doc.Capabilities[0].State != want {
					t.Fatal("wrong catalog state")
				}
			}
			request("GET", "/v1/capabilities", budget, nil, 403)
			directory("")
			request("POST", "/v1/calls", budget, body, 403)
			request("POST", "/v1/calls", token, body, 503)
			enabled = true
			request("POST", "/v1/calls", token, body, 403)
			request("POST", "/v1/budget", budget, quote, 422)
			check(t, db.SetGrant(ctx, sc.Org, account, media, true))
			directory("catalog_only")
			if os.Getenv("MUSE_DOMAIN_CHECKOUT") != "" {
				server := httptest.NewServer(api)
				defer server.Close()
				input, e := json.Marshal(map[string]string{"media": string(media), "origin": server.URL, "token": token})
				check(t, e)
				cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/desktop_catalog.py")
				cmd.Stdin = bytes.NewReader(input)
				cmd.Stderr = os.Stderr
				check(t, cmd.Run())
			}
			registration.LeaseValid = false
			directory("")
			request("POST", "/v1/budget", budget, quote, 422)
			request("POST", "/v1/calls", token, body, 503)
			registration.LeaseValid = true
			for _, state := range []string{"disabled", "catalog_only"} {
				registration.Capabilities[0].State = state
				directory(state)
				request("POST", "/v1/budget", budget, quote, 422)
				request("POST", "/v1/calls", token, body, 503)
			}
			registration.Capabilities[0] = declaration
			registration.Capabilities[0].Model = "muse-video-2-ext"
			directory("")
			registration.Capabilities = []channel.DesktopDeclaration{declaration, declaration}
			directory("")
			registration.Capabilities = []channel.DesktopDeclaration{declaration}
			changeGrant = true
			directory("")
			changeGrant = true
			request("POST", "/v1/budget", budget, quote, 422)
			directory("catalog_only")
			if !strings.Contains(request("POST", "/v1/budget", budget, quote, 200), `"status":"unknown"`) {
				t.Fatal("incorrectly priced")
			}
			changeGrant = true
			request("POST", "/v1/calls", token, body, 403)
			pending, e := db.Pending(ctx, sc)
			check(t, e)
			if len(pending) != 0 {
				t.Fatal("stale admission created an order")
			}
			if mode == "stored" {
				var posts atomic.Int32
				server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method == http.MethodPost {
						posts.Add(1)
					}
					api.ServeHTTP(w, r)
				}))
				input, e := json.Marshal(map[string]string{"origin": server.URL, "token": token, "account": account, "task": task.Intent.Task})
				check(t, e)
				defer server.Close()
				for range 2 {
					cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../core/testdata/stored.py", string(media), work, "dispatch")
					cmd.Stdin = bytes.NewReader(input)
					cmd.Stderr = os.Stderr
					check(t, cmd.Run())
				}
				server.Close()
				if posts.Load() != 1 {
					t.Fatal("managed host must submit once across restarts")
				}
			}
			queued := request("POST", "/v1/calls", token, body, 200)
			if !strings.Contains(queued, `"state":"queued"`) || queued != request("POST", "/v1/calls", token, body, 200) {
				t.Fatal("duplicate submission")
			}
			original := task.Intent.Digest
			task.Intent.Digest = strings.Repeat("a", 64)
			if err = q.DispatchNext(ctx); err != core.ErrConflict {
				t.Fatal("mutated task", err)
			}
			task.Intent.Digest = original
			enabled = false
			if err = q.DispatchNext(ctx); err != core.ErrAccess || opens != 0 {
				t.Fatal("unexpected handoff", err)
			}
			stopOnOpen = true
			for _, change := range []func(){
				func() { enabled = false },
				func() { projectAllowed = false },
				func() { task.Intent.Digest = strings.Repeat("a", 64) },
				func() { task.Scope.User = "other" },
			} {
				enabled, projectAllowed = true, true
				task.Intent.Digest, task.Scope.User = original, sc.User
				onOpen = change
				if err = q.DispatchNext(ctx); err != core.ErrAccess || rejected.Len() != 0 {
					t.Fatal("changed authorization or task acknowledged", err)
				}
			}
			task.Scope.User = sc.User
			if recoverMissing {
				projectToken, inputToken := key(), key()
				var accesses atomic.Int32
				project := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					var body map[string]any
					if r.Method != "POST" || r.URL.RequestURI() != "/internal/v1/project/open" || r.Header.Get("Authorization") != "Bearer "+projectToken || r.Header.Get("X-Organization-Id") != sc.Org || r.Header.Get("X-User-Id") != sc.User || json.NewDecoder(r.Body).Decode(&body) != nil || body["project_id"] != sc.Project || body["require_write"] != true {
						w.WriteHeader(403)
						return
					}
					accesses.Add(1)
					w.Header().Set("Content-Type", "application/json")
					io.WriteString(w, "{}")
				}))
				defer project.Close()
				origin, stopReader := startDomainReader(t, ctx, media, work, account, inputToken, project.URL, projectToken, "input")
				defer stopReader()
				readerConfig, err = json.Marshal(map[string]string{"origin": origin, "token": inputToken})
				check(t, err)
				defer func() {
					if accesses.Load() < 4 {
						t.Error("input permission not rechecked")
					}
				}()
			}
			enabled, stopOnOpen = true, false
			err = q.DispatchNext(ctx)
			if os.Getenv("MUSE_BROWSER_TEST") == "1" {
				check(t, err)
				check(t, process.Wait())
				if !strings.Contains(request("GET", "/v1/calls/by-idempotency/composer", token, nil, 200), `"state":"running"`) {
					t.Fatal("missing receipt")
				}
				if q.DispatchNext(ctx) != core.ErrBusy || opens != 1 {
					t.Fatal("duplicate browser")
				}
				if root := os.Getenv("MUSE_LOCAL_FIXTURES"); root != "" {
					enabled = false
					call, e := db.ByKey(ctx, sc, "composer")
					check(t, e)
					file, mime := "I5-iceland.webp", "image/webp"
					if media == core.Video {
						file, mime = "V4-iceland-original.mp4", "video/mp4"
					}
					data, e := os.ReadFile(filepath.Join(root, file))
					check(t, e)
					trace := core.WebsiteTrace{Thread: "thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: call.Job}
					reader := &offlineOriginal{data: data, mime: mime}
					collect := func() error { return q.Collect(ctx, media, task.Intent.Task, call.Key, reader) }
					reader.seen = core.DesktopEvidence{Proof: strings.Repeat("1", 64), Trace: trace}
					if collect() != core.ErrAccess {
						t.Fatal("foreign owner")
					}
					reader.seen.Proof = proof
					reader.seen.Trace.Message = trace.Execution
					if collect() != core.ErrConflict || reader.fetches != 0 {
						t.Fatal("wrong message")
					}
					reader.seen.Trace = trace
					reader.replace = true
					if collect() != core.ErrConflict || reader.fetches != 1 {
						t.Fatal("wrong execution")
					}
					intent, err := db.TextRecoveryIntent(ctx, sc, call.ID)
					check(t, err)
					if intent.DomainTask != task.Intent.Task || intent.Media != media || intent.State != core.Incomplete {
						t.Fatal("wrong incomplete recovery intent")
					}
					path := "/v1/calls/" + call.ID + "/result"
					request("GET", path, token, nil, 409)
					q, e = channel.NewDesktopQueue(ctx, db, sc, proof, host)
					check(t, e)
					reads := 0
					open := func(ctx context.Context, job core.WebsiteJob) (io.ReadWriteCloser, error) {
						reads++
						if job.Job != trace.Job || job.Account != account || job.Media != media {
							return nil, core.ErrConflict
						}
						process = exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", string(media))
						process.Stderr = os.Stderr
						out, e := process.StdoutPipe()
						check(t, e)
						in, e := process.StdinPipe()
						check(t, e)
						check(t, process.Start())
						return desktopProcess{out, in}, nil
					}
					profile := ""
					if recoverMissing {
						profile = filepath.Join(work, "desktop")
						projectToken, readToken := key(), key()
						var checks atomic.Int32
						project := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							var body map[string]any
							if r.Method != "POST" || r.URL.RequestURI() != "/internal/v1/project/open" || r.Header.Get("Authorization") != "Bearer "+projectToken || r.Header.Get("X-Organization-Id") != sc.Org || r.Header.Get("X-User-Id") != sc.User || json.NewDecoder(r.Body).Decode(&body) != nil || body["project_id"] != sc.Project || body["require_write"] != true {
								w.WriteHeader(403)
								return
							}
							w.Header().Set("Content-Type", "application/json")
							if checks.Add(1) == 2 {
								w.WriteHeader(403)
								return
							}
							io.WriteString(w, "{}")
						}))
						defer project.Close()
						origin, stopReader := startDomainReader(t, ctx, media, work, account, readToken, project.URL, projectToken, "lookup")
						defer stopReader()
						host.Lookup, e = channel.NewTextLookup(sc, account, map[core.Media]channel.TextReaderBinding{media: {Origin: origin, Token: readToken}})
						check(t, e)
						defer func() {
							if checks.Load() < 6 {
								t.Error("missing project rechecks", checks.Load())
							}
						}()
					} else {
						check(t, q.CollectStream(ctx, media, task.Intent.Task, call.Key, open))
						check(t, process.Wait())
					}
					reads += checkRecoveryRoute(t, db, sc, c, host, proof, call, profile)
					check(t, q.CollectStream(ctx, media, task.Intent.Task, call.Key, open))
					if opens != 1 || reads != 1 || reader.lookups != 3 || reader.fetches != 1 || request("GET", path, token, nil, 200) != string(data) {
						t.Fatal("original not recovered exactly once")
					}
					enabled = true
				}
			} else if err != core.ErrBusy || opens != 1 {
				t.Fatal("unexpected open", err)
			}
			check(t, db.SetGrant(ctx, sc.Org, account, media, false))
			directory("")
			request("POST", "/v1/calls", token, body, 403)
			request("POST", "/v1/budget", budget, quote, 422)
			check(t, db.SetGrant(ctx, sc.Org, account, media, true))
			request("GET", "/v1/calls/by-idempotency/composer", token, nil, 404)
			request("POST", "/v1/calls", token, body, 404)
		})
	}
}

type offlineOriginal struct {
	seen             core.DesktopEvidence
	mime             string
	data             []byte
	replace          bool
	lookups, fetches int
}

func (o *offlineOriginal) InspectOriginals(_ context.Context, job core.WebsiteJob) (core.DesktopEvidence, core.WebsiteReceipt, error) {
	o.lookups++
	meta := core.Original{MIME: o.mime, Size: int64(len(o.data)), SHA256: fmt.Sprintf("%x", sha256.Sum256(o.data))}
	return o.seen, core.WebsiteReceipt{WebsiteJob: job, State: core.Succeeded, Outputs: []core.Original{meta}}, nil
}
func (o *offlineOriginal) ReadOriginal(_ context.Context, _ core.WebsiteJob, slot int) (core.DesktopEvidence, int, []byte, error) {
	o.fetches++
	seen := o.seen
	if o.replace {
		seen.Trace.Execution = seen.Trace.Message
	}
	return seen, slot, o.data, nil
}

func openTestSender(t *testing.T, ctx context.Context, sc core.Scope, account string, r core.Request, process *exec.Cmd) io.ReadWriteCloser {
	t.Helper()
	dir, e := os.MkdirTemp("", "send-")
	check(t, e)
	t.Cleanup(func() { os.RemoveAll(dir) })
	ln, e := net.Listen("unix", filepath.Join(dir, "submit.sock"))
	check(t, e)
	defer ln.Close()
	sender := desktopSender{scope: sc, account: account, controller: filepath.Join(dir, "control.sock"),
		verification: "abcdefff-0000-4000-8000-000000000003", revision: "abcdefff-0000-4000-8000-000000000002"}
	pipe, _, _, e := sender.open(ctx, r)
	check(t, e)
	t.Cleanup(func() { pipe.Close() })
	conn, e := ln.Accept()
	check(t, e)
	t.Cleanup(func() { conn.Close() })
	check(t, conn.SetDeadline(time.Now().Add(time.Minute)))
	process.Stdin, process.Stdout, process.Stderr = conn, conn, os.Stderr
	process.WaitDelay = 3 * time.Second
	check(t, process.Start())
	return pipe
}
