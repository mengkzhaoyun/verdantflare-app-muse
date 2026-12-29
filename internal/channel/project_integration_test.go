package channel

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"encoding/pem"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/domainproxy"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"reflect"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestProjectLoopback(t *testing.T) {
	modes := []string{"edit", "reference"}
	if os.Getenv("MUSE_TEST_ICELAND") == "1" {
		modes = append(modes, "text")
	}
	for _, mode := range modes {
		t.Run(mode, func(t *testing.T) { runProjectLoopback(t, mode) })
	}
}

func runProjectLoopback(t *testing.T, mode string) {
	root, fixtures := os.Getenv("MUSE_DOMAIN_CHECKOUT"), os.Getenv("MUSE_LOCAL_FIXTURES")
	if root == "" || fixtures == "" {
		t.Skip("requires local MCP checkouts and image fixtures")
	}
	ctx := t.Context()
	work := t.TempDir()
	tasks := map[core.Media]string{}
	run := func(phase, url string, result any) {
		data, e := json.Marshal(map[string]any{"phase": phase, "root": root, "fixtures": fixtures, "work": work, "tasks": tasks, "url": url, "mode": mode})
		must(t, e)
		cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/project.py")
		cmd.Stdin = bytes.NewReader(data)
		var stderr bytes.Buffer
		cmd.Stderr = &stderr
		out, e := cmd.Output()
		if e != nil {
			t.Fatalf("%s: %v %s", phase, e, stderr.String())
		}
		must(t, json.Unmarshal(out, result))
	}
	var records map[core.Media]ProjectTask
	run("prepare", "", &tasks)
	run("lookup", "", &records)
	db := filepath.Join(work, "muse.db")
	h := testHost(t, db)
	auth := h.Authenticate
	sc := records[core.Image].Scope
	scope := core.Scope{Org: sc.Org, Project: sc.Project, User: sc.User}
	h.Authenticate = func(r *http.Request) (Principal, error) {
		p, e := auth(r)
		return Principal{scope, p.Media}, e
	}
	for _, m := range []core.Media{core.Image, core.Video} {
		if tasks[m] != records[m].Intent.Task {
			t.Fatal("task mismatch")
		}
		must(t, h.Store.SetGrant(ctx, scope.Org, "project-account", m, true))
	}
	var stops []func()
	defer func() {
		for _, stop := range stops {
			stop()
		}
	}()
	startReader := func(phase string) string { return startProjectReader(t, phase, root, fixtures, work, tasks, &stops) }
	binding := TextReaderBinding{startReader("serve-image"), strings.Repeat("i", 32)}
	origin := startReader("serve-original")
	readOriginal := projectOriginalTLS(t, scope, work, origin)
	lookup, err := NewProjectImageLookup(scope, "project-account", binding)
	must(t, err)
	actor := Principal{scope, core.Image}
	got, err := lookup(ctx, actor, tasks[core.Image])
	must(t, err)
	if !reflect.DeepEqual(got, records[core.Image]) {
		t.Fatal("Image projection changed original intent or import order")
	}
	if mode != "text" {
		legacy, e := NewTextLookup(scope, "project-account", map[core.Media]TextReaderBinding{core.Image: binding})
		must(t, e)
		if _, e = legacy(ctx, actor, tasks[core.Image]); e == nil {
			t.Fatal("import accepted as text")
		}
	}
	h.Admit = allow
	h.ResolveInput = DomainResolver(func(c context.Context, p Principal, id string) (ProjectTask, error) {
		if p.Media == core.Image {
			return lookup(c, p, id)
		}
		task := records[p.Media]
		if p.Scope != scope || id != task.Intent.Task {
			return ProjectTask{}, core.ErrMissing
		}
		return task, nil
	}, nil)
	serve := func(phase string) map[core.Media]string {
		srv := httptest.NewServer(h.Routes())
		defer srv.Close()
		var ids map[core.Media]string
		run(phase, srv.URL, &ids)
		return ids
	}
	ids := serve("submit")
	records = nil
	must(t, h.Store.Close())
	h.Store, err = core.Open(ctx, db)
	must(t, err)
	defer h.Store.Close()
	h.Admit = nil
	h.ResolveInput = nil
	if got := serve("recover"); len(ids) != 2 || !reflect.DeepEqual(ids, got) {
		t.Fatal("orders changed")
	}
	run("lookup", "", &records)
	pending, err := h.Store.Pending(ctx, scope)
	must(t, err)
	if len(pending) != 2 {
		t.Fatal("wrong order count")
	}
	for _, p := range pending {
		op, name := "edit", "I3-lake.webp"
		if p.Media == core.Video {
			op, name = "generate", "I4-gold.webp"
		} else if mode == "reference" || mode == "text" {
			op = "generate"
		}
		task := records[p.Media]
		req, e := h.Store.RecoverRequest(ctx, core.Request{Scope: scope, Key: p.Key, DomainTask: p.DomainTask, Account: p.Account, Media: p.Media, Model: "muse-" + string(p.Media) + "-2", Operation: op, InputHash: task.Intent.Digest})
		must(t, e)
		var data []byte
		if mode == "text" {
			if req.Import != nil || req.Source != nil || task.Kind != "text" || ids[p.Media] != p.ID {
				t.Fatal("unexpected source for text order")
			}
		} else {
			if req.Import == nil || req.Source != nil || req.Import.Artifact != task.Artifact || ids[p.Media] != p.ID {
				t.Fatal("lost project binding")
			}
			if _, e = h.Store.Claim(ctx, req); !errors.Is(e, core.ErrIntegrity) {
				t.Fatal("unverified handoff")
			}
			if _, e = h.Store.ClaimImport(ctx, req, []byte("wrong")); !errors.Is(e, core.ErrIntegrity) {
				t.Fatal("wrong bytes accepted")
			}
			data, e = os.ReadFile(filepath.Join(fixtures, name))
			must(t, e)
		}
		var refs []core.ReferenceData
		if p.Media == core.Image && mode == "reference" {
			if len(req.Import.References) != 2 || req.Import.Artifact != "" {
				t.Fatal("reference role lost")
			}
			gold, err := os.ReadFile(filepath.Join(fixtures, "I4-gold.webp"))
			must(t, err)
			refs = []core.ReferenceData{{Artifact: req.Import.References[0].Artifact, Data: gold}, {Artifact: req.Import.References[1].Artifact, Data: data}}
			if _, err = h.Store.ClaimImport(ctx, req, nil, refs[1], refs[0]); !errors.Is(err, core.ErrIntegrity) {
				t.Fatal("reordered inputs accepted")
			}
			data = nil
		}
		if p.Media == core.Image && req.Import != nil {
			original, ordered, err := readOriginal(ctx, req)
			must(t, err)
			if !bytes.Equal(original, data) || !reflect.DeepEqual(ordered, refs) {
				t.Fatal("project bytes or order changed")
			}
			data, refs = original, ordered
			wrong := req
			wrong.Key = "another"
			if _, _, err = readOriginal(ctx, wrong); err == nil {
				t.Fatal("other order read original")
			}
		}
		output, mime := "I4-gold.webp", "image/webp"
		if p.Media == core.Video {
			output, mime = "V3-gold.mp4", "video/mp4"
		}
		if mode == "text" {
			output = "I5-iceland.webp"
			if p.Media == core.Video {
				output = "V2-lake.mp4"
			}
		}
		content, e := os.ReadFile(filepath.Join(fixtures, output))
		must(t, e)
		parts := [][]byte{content}
		if p.Media == core.Image && mode == "reference" {
			second, err := os.ReadFile(filepath.Join(fixtures, "I3-lake.webp"))
			must(t, err)
			parts = append(parts, second)
		}
		job := map[core.Media]string{core.Image: "call_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", core.Video: "00000000-0000-4000-8000-000000000006"}[p.Media]
		web := newOfflineWebsite(req, p.ID, job, mime, parts...)
		if len(refs) == 2 {
			if e := h.Store.DispatchWebsite(ctx, req, data, []core.ReferenceData{refs[1], refs[0]}, web); !errors.Is(e, core.ErrIntegrity) || web.sends != 0 {
				t.Fatal("reference order changed")
			}
		}
		expectedReads := len(parts)
		if mode == "edit" {
			verify := func(phase string) {
				t.Helper()
				got := serve(string(p.Media) + "-" + phase)
				if len(got) != 1 || got[p.Media] != p.ID {
					t.Fatal("changed original call", phase)
				}
				t.Log(p.Media, phase, "OK")
			}
			trace := core.WebsiteTrace{Thread: "project", Job: job,
				Message: "00000000-0000-4000-8000-000000000004", Execution: "00000000-0000-4000-8000-000000000005"}
			sender := interruptedWebsite{web, trace}
			if e := h.Store.DispatchWebsite(ctx, req, data, refs, sender); !errors.Is(e, io.EOF) {
				t.Fatal("missing interruption", e)
			}
			if h.Store.DispatchWebsite(ctx, req, data, refs, sender) == nil || web.sends != 1 {
				t.Fatal("duplicate dispatch")
			}
			verify("acceptance_unknown")
			call, e := h.Store.ByKey(ctx, scope, p.Key)
			must(t, e)
			must(t, h.Store.ReconcileReceipt(ctx, call.Binding(scope), trace))
			verify("running")
			web.bodies[0] = content[:len(content)/2]
			if e := h.Store.RecoverOriginals(ctx, req, web); !errors.Is(e, core.ErrIntegrity) {
				t.Fatal("truncated output", e)
			}
			must(t, h.Store.Close())
			h.Store, e = core.Open(ctx, db)
			must(t, e)
			defer h.Store.Close()
			verify("collection_failed")
			recovered, e := h.Store.RecoverRequest(ctx, req)
			must(t, e)
			if !reflect.DeepEqual(recovered, req) {
				t.Fatal("changed project version after restart")
			}
			missing, e := h.Store.Missing(ctx, scope, p.ID)
			must(t, e)
			if len(missing) != 1 || missing[0] != 0 {
				t.Fatal("unexpected missing slot")
			}
			web.bodies[0] = content
			expectedReads++
		} else {
			must(t, h.Store.DispatchWebsite(ctx, req, data, refs, web))
		}
		must(t, h.Store.RecoverOriginals(ctx, req, web))
		must(t, h.Store.RecoverOriginals(ctx, req, web))
		if web.sends != 1 || web.reads != expectedReads {
			t.Fatal("unexpected project handoff")
		}
	}
	if !reflect.DeepEqual(ids, serve("result")) {
		t.Fatal("result order changed")
	}
	must(t, h.Store.Close())
	h.Store, err = core.Open(ctx, db)
	must(t, err)
	defer h.Store.Close()
	if !reflect.DeepEqual(ids, serve("legacy-result")) {
		t.Fatal("result order changed on restart")
	}
	if os.Getenv("MUSE_TEST_STATION_URL") == "" {
		return
	}
	var videoTask string
	run("frame-prepare", "", &videoTask)
	tasks[core.Video] = videoTask
	var pair struct {
		Task   ProjectTask
		Source core.ImageSource
	}
	run("frame-lookup", "", &pair)
	if pair.Task.Frame == nil || pair.Task.Frame.ImageTask != tasks[core.Image] || pair.Source.ID != ids[core.Image] ||
		pair.Source.Slot != 0 || pair.Task.Intent.Task != videoTask {
		t.Fatal("unrelated image")
	}
	h.ResolveInput = DomainResolver(func(_ context.Context, p Principal, id string) (ProjectTask, error) {
		if p.Scope != scope || id != videoTask {
			return ProjectTask{}, core.ErrAccess
		}
		return pair.Task, nil
	}, func(_ context.Context, sc core.Scope, account string, frame RegisteredFrame) (core.ImageSource, error) {
		if sc != scope || account != "project-account" || frame != *pair.Task.Frame {
			return core.ImageSource{}, core.ErrAccess
		}
		return pair.Source, nil
	})
	h.Admit = allow
	frameCall := func(phase string) string {
		srv := httptest.NewServer(h.Routes())
		defer srv.Close()
		var call string
		run(phase, srv.URL, &call)
		return call
	}
	callID := frameCall("frame-submit")
	if callID == ids[core.Video] {
		t.Fatal("reused imported frame order")
	}
	h.Admit = nil
	h.ResolveInput = nil
	must(t, h.Store.Close())
	h.Store, err = core.Open(ctx, db)
	must(t, err)
	defer h.Store.Close()
	req, err := h.Store.RecoverRequest(ctx, pair.Task.Intent.request(Principal{scope, core.Video}))
	must(t, err)
	if req.Import != nil || req.Source == nil || *req.Source != pair.Source {
		t.Fatal("wrong recovered frame")
	}
	still, film := "I4-gold.webp", "V3-gold.mp4"
	if mode == "text" {
		still, film = "I5-iceland.webp", "V4-iceland-original.mp4"
	}
	original, err := os.ReadFile(filepath.Join(fixtures, still))
	must(t, err)
	clip, err := os.ReadFile(filepath.Join(fixtures, film))
	must(t, err)
	if digest(original) != pair.Task.Frame.SHA256 || pair.Task.Frame.SHA256 != req.Source.SHA256 {
		t.Fatal("wrong first frame")
	}
	web := newOfflineWebsite(req, callID, "00000000-0000-4000-8000-000000000009", "video/mp4", clip)
	expectedReads := 1
	if mode == "edit" {
		trace := core.WebsiteTrace{Thread: "registered", Job: web.job.Job,
			Message: "00000000-0000-4000-8000-000000000007", Execution: "00000000-0000-4000-8000-000000000008"}
		if e := h.Store.DispatchWebsite(ctx, req, nil, nil, interruptedWebsite{web, trace}); !errors.Is(e, io.EOF) {
			t.Fatal("expected interrupted registered video")
		}
		if frameCall("frame-acceptance_unknown") != callID {
			t.Fatal("lost registered order")
		}
		call, e := h.Store.ByKey(ctx, scope, req.Key)
		must(t, e)
		must(t, h.Store.ReconcileReceipt(ctx, call.Binding(scope), trace))
		if frameCall("frame-running") != callID {
			t.Fatal("changed registered order")
		}
		web.bodies[0] = clip[:len(clip)/2]
		if e := h.Store.RecoverOriginals(ctx, req, web); !errors.Is(e, core.ErrIntegrity) {
			t.Fatal("truncated registered clip")
		}
		must(t, h.Store.Close())
		h.Store, e = core.Open(ctx, db)
		must(t, e)
		defer h.Store.Close()
		if frameCall("frame-collection_failed") != callID {
			t.Fatal("lost registered order on restart")
		}
		resumed, e := h.Store.RecoverRequest(ctx, req)
		must(t, e)
		if !reflect.DeepEqual(resumed, req) {
			t.Fatal("changed registered source")
		}
		web.bodies[0] = clip
		expectedReads++
	} else {
		must(t, h.Store.DispatchWebsite(ctx, req, nil, nil, web))
	}
	must(t, h.Store.RecoverOriginals(ctx, req, web))
	must(t, h.Store.RecoverOriginals(ctx, req, web))
	if web.sends != 1 || web.reads != expectedReads {
		t.Fatal("unexpected registered video handoff")
	}
	if frameCall("frame-result") != callID {
		t.Fatal("wrong output")
	}
	must(t, h.Store.Close())
	h.Store, err = core.Open(ctx, db)
	must(t, err)
	defer h.Store.Close()
	if frameCall("frame-result") != callID {
		t.Fatal("wrong output on restart")
	}
	if mode == "text" && os.Getenv("MUSE_TEST_ATOMIC") == "1" {
		_, err := os.Stat(filepath.Join(work, "first-frame", "muted-rejected"))
		must(t, err)
		t.Log("rejected muted V4 and verified original")
	}
	t.Log("registered Image result -> original first frame -> registered Video result OK")
}

func startProjectReader(t *testing.T, phase, root, fixtures, work string, tasks map[core.Media]string, stops *[]func()) string {
	ctx := t.Context()
	cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/project.py")
	stdin, err := cmd.StdinPipe()
	must(t, err)
	stdout, err := cmd.StdoutPipe()
	must(t, err)
	var stderr bytes.Buffer
	cmd.Stderr = &stderr
	must(t, cmd.Start())
	*stops = append(*stops, func() {
		stdin.Close()
		if err := cmd.Wait(); err != nil {
			t.Errorf("Image reader: %v %s", err, stderr.String())
		}
	})
	must(t, json.NewEncoder(stdin).Encode(map[string]any{"phase": phase, "fixtures": fixtures, "root": root, "work": work, "tasks": tasks}))
	line, err := bufio.NewReader(stdout).ReadString('\n')
	must(t, err)
	return strings.TrimSpace(line)
}

func TestProjectImageMCP(t *testing.T) {
	root, fixtures := os.Getenv("MUSE_DOMAIN_CHECKOUT"), os.Getenv("MUSE_LOCAL_FIXTURES")
	if root == "" || fixtures == "" {
		t.Skip("requires local Image MCP and fixtures")
	}
	ctx := t.Context()
	work := t.TempDir()
	var stops []func()
	defer func() {
		for _, stop := range stops {
			stop()
		}
	}()
	origin := startProjectReader(t, "serve-image", root, fixtures, work, nil, &stops)
	sc := core.Scope{Org: "00000000-0000-7000-8000-000000000011", User: "00000000-0000-7000-8000-000000000012", Project: "00000000-0000-7000-8000-000000000013"}
	lookup, err := NewProjectImageLookup(sc, "project-account", TextReaderBinding{origin, strings.Repeat("i", 32)})
	must(t, err)
	h := testHost(t, filepath.Join(work, "muse.db"))
	must(t, h.Store.SetGrant(ctx, sc.Org, "project-account", core.Image, true))
	h.Authenticate = func(r *http.Request) (Principal, error) {
		if r.Header.Get("Authorization") != "Bearer "+strings.Repeat("m", 32) || r.Header.Get("X-User-Id") != sc.User || r.Header.Get("X-Organization-Id") != sc.Org || r.Header.Get("X-Project-Id") != sc.Project {
			return Principal{}, core.ErrAccess
		}
		return Principal{sc, core.Image}, nil
	}
	h.Admit = allow
	h.ResolveInput = DomainResolver(lookup, nil)
	readOriginal := projectOriginalTLS(t, sc, work, startProjectReader(t, "serve-original", root, fixtures, work, nil, &stops))
	var posts atomic.Int32
	routes := h.Routes()
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == "POST" {
			posts.Add(1)
		}
		routes.ServeHTTP(w, r)
	}))
	defer srv.Close()
	for n := 0; n < 2; n++ {
		cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/project.py")
		input, _ := json.Marshal(map[string]any{"phase": "create-mcp", "root": root, "work": work, "fixtures": fixtures, "url": srv.URL, "restart": n > 0})
		cmd.Stdin = bytes.NewReader(input)
		var stderr bytes.Buffer
		cmd.Stderr = &stderr
		if err := cmd.Run(); err != nil {
			t.Fatalf("MCP: %v %s", err, stderr.String())
		}
		pending, e := h.Store.Pending(ctx, sc)
		must(t, e)
		if len(pending) != 3+n || posts.Load() != int32(3+n) {
			t.Fatal("missing or duplicate orders", len(pending))
		}
		for _, item := range pending {
			task, e := lookup(ctx, Principal{sc, core.Image}, item.DomainTask)
			must(t, e)
			if task.Kind != "user_import" || task.Scope.Revision != "00000000-0000-7000-8000-000000000014" {
				t.Fatal("lost import")
			}
			if n == 1 {
				req, e := h.Store.RecoverRequest(ctx, task.Intent.request(Principal{sc, core.Image}))
				must(t, e)
				data, refs, e := readOriginal(ctx, req)
				must(t, e)
				if (len(data) > 0) != (task.Artifact != "") || len(refs) != len(task.References) {
					t.Fatal("wrong original count")
				}
			}
			switch item.Key {
			case "edit", "source-only":
				if task.Purpose != "edit" || task.Artifact == "" || len(task.References) != 0 {
					t.Fatal("lost source")
				}
			case "edit-ref":
				if task.Purpose != "edit" || task.Artifact == "" || len(task.References) != 1 || task.Artifact == task.References[0].Artifact {
					t.Fatal("lost edit reference")
				}
			case "refs":
				if task.Purpose != "reference" || task.Artifact != "" || len(task.References) != 2 || !strings.HasSuffix(task.References[0].Artifact, "2") || !strings.HasSuffix(task.References[1].Artifact, "1") {
					t.Fatal("reference order changed")
				}
			default:
				t.Fatal("unknown task")
			}
		}
	}
}

func projectOriginalTLS(t *testing.T, scope core.Scope, work, origin string) func(context.Context, core.Request) ([]byte, []core.ReferenceData, error) {
	cfg := map[string]string{"MUSE_PROXY_DOMAIN": "image", "MUSE_PROXY_PORT": "8443", "MUSE_PROXY_ORIGINAL_PORT": strings.TrimPrefix(origin, "http://127.0.0.1:")}
	proxy, err := domainproxy.New(func(key string) string { return cfg[key] })
	must(t, err)
	tls := httptest.NewTLSServer(proxy)
	t.Cleanup(tls.Close)
	trust := filepath.Join(work, "original.pem")
	must(t, os.WriteFile(trust, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: tls.Certificate().Raw}), 0600))
	prior := os.Getenv("MUSE_DOMAIN_CA_FILE")
	t.Setenv("MUSE_DOMAIN_CA_FILE", trust)
	readOriginal, err := NewProjectOriginalReader(scope, "project-account", TextReaderBinding{tls.URL, strings.Repeat("o", 32)})
	must(t, err)
	t.Setenv("MUSE_DOMAIN_CA_FILE", prior)
	return readOriginal
}
