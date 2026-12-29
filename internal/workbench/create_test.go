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
	"net"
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

func TestManagedCreate(t *testing.T) { testManagedCreate(t, "") }
func TestManagedImageCollection(t *testing.T) {
	if os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
		t.Skip("offline image required")
	}
	testManagedCreate(t, core.Image)
}
func TestManagedTextVideoCreate(t *testing.T) {
	if os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
		t.Skip("offline browser and video required")
	}
	testManagedCreate(t, "text-video")
}
func TestManagedFrameCreate(t *testing.T) {
	if os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
		t.Skip("offline frame and browser required")
	}
	testManagedCreate(t, core.Video)
}
func TestManagedStationChain(t *testing.T) {
	if os.Getenv("MUSE_TEST_MANAGED_STATION") != "1" || os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
		t.Skip("requires isolated Station, browser and archived fixtures")
	}
	testManagedCreate(t, "chain")
}
func testManagedCreate(t *testing.T, target core.Media) {
	chain := target == "chain"
	var imageWork, sharedDB, imageVersion string
	if chain {
		imageWork = t.TempDir()
		sharedDB = filepath.Join(t.TempDir(), "calls.db")
	}
	if os.Getenv("MUSE_DOMAIN_CHECKOUT") == "" || os.Getenv("MUSE_TEST_DEPS") == "" {
		t.Skip("requires local MCP services and dependencies")
	}
	for _, media := range []core.Media{core.Image, core.Video} {
		collect := target
		if chain {
			collect = media
		}
		withFrame := collect == core.Video
		if target == "text-video" {
			collect = core.Video
		}
		if collect != "" && media != collect {
			continue
		}
		t.Run(string(media), func(t *testing.T) {
			managed := chain
			ctx, cancel := context.WithTimeout(t.Context(), 360*time.Second)
			defer cancel()
			work := t.TempDir()
			orderDB := filepath.Join(work, "calls.db")
			idem := "my-task"
			if chain {
				orderDB = sharedDB
				if media == core.Image {
					work = imageWork
					idem = "image-source"
				}
			}
			db, err := core.Open(ctx, orderDB)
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
			if collect != "" {
				sc = core.Scope{Org: "11111111-1111-7111-8111-111111111111", User: "22222222-2222-7222-8222-222222222222", Project: "33333333-3333-7333-8333-333333333333"}
				ids, _ := json.Marshal([]string{sc.Org, sc.User, sc.Project})
				t.Setenv("TEST_FRAME_SCOPE", string(ids))
				if !managed {
					t.Setenv("MUSE_TEST_STATION_URL", "")
				} else if os.Getenv("MUSE_TEST_STATION_URL") == "" {
					t.Fatal("isolated Station required")
				}
				proof = "2183e51b628725b7f9e177be0575704c03cf625a6a8002ade381f7bb1bb2bb66"
			}
			identity, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
			account := fmt.Sprintf("muse_%x", sha256.Sum256(identity))
			check(t, db.BindDesktopAccount(ctx, sc, proof))
			check(t, db.SetGrant(ctx, sc.Org, account, media, true))
			var parent core.ImageSource
			if chain && withFrame {
				base, e := db.ByKey(ctx, sc, "image-source")
				check(t, e)
				original, _, e := db.WorkOriginal(ctx, sc, base.ID, 0)
				check(t, e)
				if imageVersion == "" || base.Media != core.Image || base.Account != account {
					t.Fatal("missing registered parent")
				}
				parent = core.ImageSource{ID: base.ID, SHA256: original.SHA256}
			} else if withFrame {
				data, e := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), "I5-iceland.webp"))
				check(t, e)
				digest := fmt.Sprintf("%x", sha256.Sum256(data))
				check(t, db.SetGrant(ctx, sc.Org, account, core.Image, true))
				r := core.Request{Scope: sc, Key: "image-source", DomainTask: "imgtask-1111111111114111", Account: account, Model: "muse-image-2", Media: core.Image, Operation: "generate", InputHash: digest}
				_, e = db.Enqueue(ctx, r)
				check(t, e)
				base, e := db.Claim(ctx, r)
				check(t, e)
				bind := base.Binding(sc)
				check(t, db.RecordReceipt(ctx, bind, "parent-job", ""))
				check(t, db.Manifest(ctx, bind, "parent-job", []core.Original{{MIME: "image/webp", Size: int64(len(data)), SHA256: digest}}))
				check(t, db.Deliver(ctx, bind, "parent-job", 0, data))
				parent = core.ImageSource{ID: base.ID, SHA256: digest}
			}
			projectToken := key()
			var projectCalls, denyAt atomic.Int32
			var reading atomic.Bool
			project := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				var body map[string]any
				quote := r.URL.RequestURI() == "/internal/v1/project/budget_access" && os.Getenv("MUSE_TEST_SKILL_CREATE") == "1"
				if r.Method != "POST" || (!quote && r.URL.RequestURI() != "/internal/v1/project/open") ||
					r.Header.Get("Authorization") != "Bearer "+projectToken || r.Header.Get("X-Organization-Id") != sc.Org ||
					r.Header.Get("X-Request-Id") == "" || json.NewDecoder(r.Body).Decode(&body) != nil ||
					body["project_id"] != sc.Project ||
					(reading.Load() && len(body) != 1) ||
					(!reading.Load() && (len(body) != 2 || body["require_write"] != true)) {
					t.Error("wrong project service identity or permission")
					w.WriteHeader(403)
					return
				}
				if r.Header.Get("X-User-Id") != sc.User || projectCalls.Add(1) == denyAt.Load() {
					w.WriteHeader(403)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				if quote {
					w.Header().Set("X-Request-Id", r.Header.Get("X-Request-Id"))
					io.WriteString(w, `{"tool":"project.open","estimated_at":"2026-12-30T00:00:00Z","status":"free","basis":{"operation":"open","count":1,"require_write":true},"items":[],"points":null,"reason":null}`)
					return
				}
				io.WriteString(w, "{}")
			}))
			defer project.Close()
			var frameOrigin string
			frameToken := key()
			if withFrame {
				var stopFrame func()
				dir := t.TempDir()
				if chain {
					dir = imageWork
				}
				frameOrigin, stopFrame = startDomainReader(t, ctx, core.Image, dir, account, frameToken, project.URL, projectToken, "frame", map[string]string{"call": parent.ID, "digest": parent.SHA256, "version": imageVersion})
				defer stopFrame()
			}
			run := func(ctx context.Context, mode string, cfg map[string]string, out any) error {
				cfg["project_url"], cfg["project_token"] = project.URL, projectToken
				cfg["idem"], cfg["version"] = idem, imageVersion
				if withFrame {
					cfg["frame"], cfg["frame_token"] = frameOrigin, frameToken
				}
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
			history, err := channel.NewTextLookup(sc, account, bindings)
			check(t, err)
			lookup, err := channel.NewSubmissionLookup(sc, account, bindings)
			check(t, err)
			bindings[media] = channel.TextReaderBinding{Origin: origin, Token: token}
			wrong, err := channel.NewTextLookup(sc, account, bindings)
			check(t, err)
			model := "muse-" + string(media) + "-2"
			op := string(media) + ".generate"
			bindings[media] = channel.TextReaderBinding{Origin: origin, Token: readToken}
			cfg := SubmissionConfig{RecoveryConfig: RecoveryConfig{Account: account, Readers: bindings}, Registration: func(channel.Principal) channel.DesktopRegistration {
				return channel.DesktopRegistration{Channel: "muse", LeaseValid: true, Capabilities: []channel.DesktopDeclaration{{ID: "test." + string(media), Media: media, Model: model, Operation: op, State: "enabled"}}}
			}, controllerPolicy: true,
			}
			if withFrame {
				cfg.Frame = channel.TextReaderBinding{Origin: frameOrigin, Token: frameToken}
			}
			socket, state, verify := testController(t, sc, c, proof)
			state.Store("adapter")
			ui, api, step, err := managedSubmission(db, sc, c, key(), key(), cfg, socket)
			check(t, err)
			if step(ctx) != core.ErrAccess {
				t.Fatal("worker active before check")
			}
			verify(ui)
			var readerConfig []byte
			var posts atomic.Int32
			secureOrders := chain && os.Getenv("MUSE_TEST_DOMAIN_TLS") == "1"
			if secureOrders {
				_, api = SplitOrderTransport(api)
			}
			server := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method == http.MethodPost {
					posts.Add(1)
				}
				api.ServeHTTP(w, r)
			}))
			if secureOrders {
				server.StartTLS()
				trustOrderServer(t, server)
			} else {
				server.Start()
			}
			defer server.Close()
			var first string
			for n := range 2 {
				var task string
				mode := "create"
				if os.Getenv("MUSE_TEST_SKILL_CREATE") == "1" && (chain || target == "text-video") {
					mode = "skill-create"
					if n == 1 {
						mode = "skill-read"
						reading.Store(true)
					}
				}
				before := projectCalls.Load()
				check(t, run(ctx, mode, map[string]string{"origin": server.URL, "token": token, "account": account}, &task))
				if mode == "skill-read" && projectCalls.Load() != before+2 {
					t.Fatal("expected two authorized status reads", projectCalls.Load()-before)
				}
				reading.Store(false)
				if task == "" || first != "" && task != first {
					t.Fatal("changed domain task")
				}
				first = task
			}
			register := func(call core.Call, resume bool) string {
				args := map[string]string{"origin": server.URL, "token": token, "account": account, "task": first}
				var fixed string
				if !resume && !managed {
					check(t, run(ctx, "register", args, &fixed))
					return fixed
				}
				secret := key()
				out := make(chan string, 1)
				var origin string
				if managed {
					args["secret"] = secret
					var stop func()
					origin, stop = startDomainReader(t, ctx, media, work, account, token, project.URL, projectToken, "notify", args)
					defer stop()
				} else {
					target := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						if r.Method != "POST" || r.URL.RequestURI() != "/internal/muse/collect" {
							w.WriteHeader(400)
							return
						}
						body, e := io.ReadAll(r.Body)
						if e != nil {
							w.WriteHeader(400)
							return
						}
						headers, _ := json.Marshal(r.Header)
						args["headers"], args["payload"], args["secret"] = string(headers), string(body), secret
						var version string
						if run(ctx, "register", args, &version) != nil {
							w.WriteHeader(409)
							return
						}
						out <- version
						w.Header().Set("Cache-Control", "no-store")
						w.WriteHeader(204)
					}))
					defer target.Close()
					origin = target.URL
				}
				config := cfg.RecoveryConfig
				config.Collectors = map[core.Media]channel.TextReaderBinding{media: {Origin: origin, Token: token}}
				if _, _, e := managedRecovery(db, sc, c, "", "", config, socket); e == nil {
					t.Fatal("execution token reused")
				}
				config.Collectors[media] = channel.TextReaderBinding{Origin: origin, Token: secret}
				desk, execAPI, e := managedRecovery(db, sc, c, "", "", config, socket)
				check(t, e)
				post := func(h http.Handler, id, slot string) int {
					data, _ := json.Marshal([]string{call.ID, "abcdefff-0000-4000-8000-000000000002", slot})
					req := httptest.NewRequestWithContext(ctx, "POST", "/internal/muse/collect", bytes.NewReader(data))
					for k, v := range map[string]string{"X-Station-Id": c.Station, "X-User-Id": sc.User, "X-Organization-Id": sc.Org, "X-Project-Id": sc.Project, "X-Request-Id": id, "Authorization": "Bearer " + c.Management, "Content-Type": "application/json"} {
						req.Header.Set(k, v)
					}
					rr := httptest.NewRecorder()
					h.ServeHTTP(rr, req)
					return rr.Code
				}
				if post(desk, "early", "0") != 409 || post(execAPI, "wrong-port", "0") == 204 {
					t.Fatal("collection bypassed management")
				}
				verify(desk)
				if managed {
					if post(desk, "lost", "0") != 409 {
						t.Fatal("upload response loss or durable replay not enforced")
					}
					rid := "commit"
					if resume {
						if post(desk, "commit", "0") != 409 {
							t.Fatal("replayed committed notification")
						}
						rid = "resume"
					}
					if post(desk, rid, "0") != 204 {
						t.Fatal("station registration failed", rid)
					}
					reading.Store(true)
					check(t, run(ctx, "station-result", args, &fixed))
					reading.Store(false)
					return fixed
				}
				if post(desk, "bad", "00") != 400 || post(desk, "absent", "1") != 409 || post(desk, "final", "0") != 204 || post(desk, "final", "0") != 409 {
					t.Fatal("collection request")
				}
				return <-out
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
			if task.Intent.Task != first || task.Intent.Key != idem {
				t.Fatal("wrong task")
			}
			if collect == core.Image && !chain {
				req, e := db.RecoverRequest(ctx, core.Request{Scope: sc, Key: task.Intent.Key, DomainTask: first, Account: account, Media: media, Model: model, Operation: "generate", InputHash: task.Intent.Digest})
				check(t, e)
				call, e := db.Claim(ctx, req)
				check(t, e)
				data, e := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), "I5-iceland.webp"))
				check(t, e)
				job := "call_11111111111111111111111111111111"
				bind := call.Binding(sc)
				check(t, db.RecordReceipt(ctx, bind, job, ""))
				check(t, db.Manifest(ctx, bind, job, []core.Original{{MIME: "image/webp", Size: int64(len(data)), SHA256: fmt.Sprintf("%x", sha256.Sum256(data))}}))
				check(t, db.Deliver(ctx, bind, job, 0, data))
				var version string
				for range 2 {
					fixed := register(call, version != "")
					if fixed == "" || version != "" && version != fixed || posts.Load() != 1 {
						t.Fatal("duplicate or changed image")
					}
					version = fixed
				}
				return
			}
			if withFrame {
				if task.Frame == nil || task.Frame.SHA256 != parent.SHA256 {
					t.Fatal("unbound source")
				}
				if _, err = history(ctx, p, first); err == nil {
					t.Fatal("frame downgraded to text")
				}
			}
			inputToken := key()
			inputURL, stopInput := startDomainReader(t, ctx, media, work, account, inputToken, project.URL, projectToken, "input")
			defer stopInput()
			input := func(credential, digest string, want int, frame ...string) {
				t.Helper()
				fields := []string{"input-v1", sc.Org, sc.User, sc.Project, string(media), account, first, task.Intent.Key, digest}
				if len(frame) == 1 {
					fields[0] = "frame-input-v1"
					fields = append(fields, frame[0])
				}
				payload, _ := json.Marshal(fields)
				req, e := http.NewRequestWithContext(ctx, "POST", inputURL+"/internal/muse/text-input", bytes.NewReader(payload))
				check(t, e)
				req.Header.Set("Authorization", "Bearer "+credential)
				req.Header.Set("Content-Type", "application/json")
				res, e := testInputClient(t).Do(req)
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
			if withFrame {
				input(inputToken, task.Intent.Digest, 403)
				input(inputToken, task.Intent.Digest, 403, fmt.Sprintf("%064d", 0))
				denyAt.Store(projectCalls.Load() + 2)
				input(inputToken, task.Intent.Digest, 403, parent.SHA256)
				input(inputToken, task.Intent.Digest, 200, parent.SHA256)
			} else if collect != "" {
				if task.Frame != nil {
					t.Fatal("unexpected frame on text order")
				}
				input(inputToken, task.Intent.Digest, 200)
			}
			if collect != "" {
				readerConfig, err = json.Marshal(map[string]string{"origin": inputURL, "token": inputToken})
				check(t, err)
				revocation := int32(1)
				if withFrame {
					revocation = 3
				}
				denyAt.Store(projectCalls.Load() + revocation)
				if step(ctx) != core.ErrAccess {
					t.Fatal("revoked task dispatched")
				}
				denyAt.Store(0)
				for _, bad := range []string{"busy", "stale", "offline", "missing", "idle", "unsupported", "duplicate"} {
					state.Store(bad)
					if step(ctx) != core.ErrAccess {
						t.Fatal("invalid controller state", bad)
					}
				}
				state.Store("adapter")
				listener, e := net.Listen("unix", filepath.Join(filepath.Dir(socket), "submit.sock"))
				check(t, e)
				defer listener.Close()
				check(t, listener.(*net.UnixListener).SetDeadline(time.Now().Add(30*time.Second)))
				done := make(chan error, 1)
				go func() { done <- step(ctx) }()
				conn, e := listener.Accept()
				check(t, e)
				defer conn.Close()
				check(t, conn.SetDeadline(time.Now().Add(time.Minute)))
				process := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../core/testdata/composer.py", string(media), "stored", work, first, "recover")
				mode := "TEST_TEXT_CREATE=1"
				if withFrame {
					mode = "TEST_FRAME_CREATE=1"
				}
				process.Env = append(os.Environ(), "TEST_INPUT_READER="+string(readerConfig), mode, "MUSE_LOCAL_FIXTURES=")
				process.Stdin, process.Stdout, process.Stderr = conn, conn, os.Stderr
				process.WaitDelay = 3 * time.Second
				e = process.Run()
				conn.Close()
				check(t, <-done)
				check(t, e)
				call, e := db.ByKey(ctx, sc, task.Intent.Key)
				check(t, e)
				if call.State != core.Running || call.Job == "" || step(ctx) != core.ErrBusy || posts.Load() != 1 {
					t.Fatal("missing receipt or duplicate submission")
				}
				checkOriginalRecovery(t, withFrame, ctx, db, sc, c, cfg.RecoveryConfig, socket, verify, call, work, &projectCalls, &denyAt)
				var version string
				for range 2 {
					fixed := register(call, version != "")
					if fixed == "" || version != "" && version != fixed {
						t.Fatal("changed original version")
					}
					version = fixed
					if managed {
						continue
					}
					reading.Store(true)
					var result string
					check(t, run(ctx, "result", map[string]string{"origin": server.URL, "token": token, "account": account, "task": first}, &result))
					reading.Store(false)
					if result != fixed {
						t.Fatal("wrong MCP version")
					}
				}
				if chain && media == core.Image {
					imageVersion = version
				}
				if posts.Load() != 1 {
					t.Fatal("recovery resubmitted")
				}
				return
			}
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

func startDomainReader(t *testing.T, ctx context.Context, media core.Media, work, account, readToken, projectURL, projectToken, mode string, seed ...map[string]string) (string, func()) {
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
	cfg := map[string]string{"account": account, "token": readToken, "project_url": projectURL, "project_token": projectToken}
	if len(seed) == 1 {
		for k, v := range seed[0] {
			cfg[k] = v
		}
	}
	check(t, json.NewEncoder(in).Encode(cfg))
	lines := bufio.NewScanner(out)
	if !lines.Scan() {
		closeReader()
		t.Fatal("lookup unavailable")
	}
	origin := lines.Text()
	if os.Getenv("MUSE_TEST_DOMAIN_TLS") == "1" {
		return proxyReader(t, media, mode, origin, closeReader)
	}
	return origin, closeReader
}

func checkOriginalRecovery(t *testing.T, withFrame bool, ctx context.Context, db *core.Store, sc core.Scope, c Credentials, cfg RecoveryConfig, socket string, verify func(http.Handler), call core.Call, work string, calls, deny *atomic.Int32) {
	t.Helper()
	ui, api, e := managedRecovery(db, sc, c, "", "", cfg, socket)
	check(t, e)
	post := func(h http.Handler, kind, id string) int {
		body, _ := json.Marshal([]string{call.ID, "abcdefff-0000-4000-8000-000000000002"})
		req := httptest.NewRequestWithContext(ctx, "POST", "/internal/muse/recover-"+kind, bytes.NewReader(body))
		for k, v := range map[string]string{"X-Station-Id": c.Station, "X-User-Id": sc.User, "X-Organization-Id": sc.Org, "X-Project-Id": sc.Project, "X-Request-Id": id, "Authorization": "Bearer " + c.Management, "Content-Type": "application/json"} {
			req.Header.Set(k, v)
		}
		rr := httptest.NewRecorder()
		h.ServeHTTP(rr, req)
		return rr.Code
	}
	kind, wrong, finalChecks := "text", "frame", int32(2)
	if withFrame {
		kind, wrong, finalChecks = "frame", "text", 4
	}
	if post(ui, kind, "early") != 409 {
		t.Fatal("unverified recovery")
	}
	verify(ui)
	wrongStatus := post(ui, wrong, "wrong-type")
	if post(api, kind, "wrong-port") == 204 || (withFrame && wrongStatus != 409) || (!withFrame && wrongStatus != http.StatusMethodNotAllowed) {
		t.Fatal("recovery boundary", kind, wrongStatus)
	}
	deny.Store(calls.Load() + 1)
	if post(ui, kind, "revoked") != 409 || calls.Load() != deny.Load() {
		t.Fatal("project revocation")
	}
	deny.Store(0)
	ln, e := net.Listen("unix", filepath.Join(filepath.Dir(socket), "original.sock"))
	check(t, e)
	defer ln.Close()
	for _, id := range []string{"withdraw", "read"} {
		check(t, ln.(*net.UnixListener).SetDeadline(time.Now().Add(25*time.Second)))
		done := make(chan int, 1)
		go func() { done <- post(ui, kind, id) }()
		conn, e := ln.Accept()
		check(t, e)
		defer conn.Close()
		check(t, conn.SetDeadline(time.Now().Add(time.Minute)))
		process := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", "recover", string(call.Media), filepath.Join(work, "desktop"))
		process.Stdin, process.Stdout, process.Stderr = conn, conn, os.Stderr
		process.WaitDelay = 3 * time.Second
		before := calls.Load()
		if id == "withdraw" {
			deny.Store(before + finalChecks - 1)
		}
		e = process.Run()
		conn.Close()
		check(t, e)
		code := <-done
		if id == "withdraw" {
			if code != 409 || calls.Load() != deny.Load() {
				t.Fatal("final project authorization not enforced", code, calls.Load()-before)
			}
			if _, data, err := db.WorkOriginal(ctx, sc, call.ID, 0); err == nil || len(data) != 0 {
				t.Fatal("revoked original delivered")
			}
			deny.Store(0)
		} else if code != 204 || calls.Load()-before < finalChecks {
			t.Fatal("original recovery", code, calls.Load()-before)
		}
	}
	check(t, ln.Close())
	if post(ui, kind, "read") != 409 || post(ui, kind, "already-delivered") != 204 {
		t.Fatal("duplicate recovery")
	}
	_, got, e := db.WorkOriginal(ctx, sc, call.ID, 0)
	check(t, e)
	name := "V4-iceland-original.mp4"
	if call.Media == core.Image {
		name = "I5-iceland.webp"
	}
	want, e := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), name))
	check(t, e)
	if !bytes.Equal(got, want) {
		t.Fatal("different original")
	}
}
