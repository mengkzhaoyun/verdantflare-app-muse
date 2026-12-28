package workbench

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestManagedConfiguration(t *testing.T) {
	db, e := core.Open(t.Context(), filepath.Join(t.TempDir(), "data.db"))
	check(t, e)
	defer db.Close()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	key := rand.Text() + rand.Text()
	if _, _, err := Managed(db, sc, Credentials{"station", key, key, key}); err == nil {
		t.Fatal("shared credentials")
	}
	if _, _, err := Managed(db, sc, Credentials{"station", key, "", rand.Text() + rand.Text()}); err == nil {
		t.Fatal("missing credential")
	}
	_, api, e := Managed(db, sc, Credentials{"station", key, rand.Text() + rand.Text(), rand.Text() + rand.Text()})
	check(t, e)
	check(t, db.Close())
	rr := httptest.NewRecorder()
	api.ServeHTTP(rr, httptest.NewRequest("GET", "/ready", nil))
	if rr.Code != 503 {
		t.Fatal("closed ledger still ready")
	}
}

func TestManagedRestart(t *testing.T) {
	dir := t.TempDir()
	binary := testBinary(t, dir)
	file := filepath.Join(dir, "orders.db")
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	db, e := core.Open(t.Context(), file)
	check(t, e)
	defer db.Close()
	photo := seed(t, db, sc, core.Image, "photo", []byte("image original"))
	clip := seed(t, db, sc, core.Video, "film", []byte("clip original"))
	var imageID, videoID string
	fixtures := os.Getenv("MUSE_LOCAL_FIXTURES")
	if os.Getenv("MUSE_TEST_ICELAND") == "1" && fixtures != "" {
		data, err := os.ReadFile(filepath.Join(fixtures, "I5-iceland.webp"))
		check(t, err)
		imageID = seedWithInput(t, db, sc, core.Image, "image", []byte(`{"fixture":"image"}`), data)
		data, err = os.ReadFile(filepath.Join(fixtures, "V4-iceland-original.mp4"))
		check(t, err)
		videoID = seedWithInput(t, db, sc, core.Video, "video", []byte(`{"fixture":"video"}`), data)
	}
	check(t, db.Close())
	run := func(revoked bool) {
		ctx, cancel := context.WithTimeout(t.Context(), 25*time.Second)
		defer cancel()
		key := func() string { return rand.Text() + rand.Text() }
		mg, img, vid := key(), key(), key()
		cmd := exec.CommandContext(ctx, binary)
		cmd.Dir = dir
		cmd.Env = []string{"MUSE_MODE=managed", "MUSE_ORG=org", "MUSE_PROJECT=project", "MUSE_USER=owner", "MUSE_STATION=station", "MUSE_DB=" + file,
			"MUSE_EXECUTION_PORT=0", "MUSE_MANAGEMENT_PORT=0", "MUSE_MANAGEMENT_TOKEN=" + mg, "MUSE_IMAGE_TOKEN=" + img, "MUSE_VIDEO_TOKEN=" + vid}
		if runtime.GOOS == "windows" {
			cmd.Env = append(cmd.Env, "SystemRoot="+os.Getenv("SystemRoot"))
		}
		logs, e := cmd.StderrPipe()
		check(t, e)
		check(t, cmd.Start())
		defer func() { cancel(); _ = cmd.Wait() }()
		line, e := bufio.NewReader(logs).ReadString('\n')
		check(t, e)
		ports := regexp.MustCompile(`execution=(127\.0\.0\.1:[0-9]+) management=(127\.0\.0\.1:[0-9]+)`).FindStringSubmatch(line)
		if len(ports) != 3 {
			t.Fatal("missing managed listeners")
		}
		api, ui := "http://"+ports[1], "http://"+ports[2]
		if imageID != "" {
			payload, err := json.Marshal(map[string]any{"origin": api, "fixtures": fixtures, "image": img, "video": vid,
				"image_id": imageID, "video_id": videoID, "revoked": revoked})
			check(t, err)
			reader := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/managed_reader.py")
			reader.Stdin = bytes.NewReader(payload)
			if err := reader.Run(); err != nil {
				t.Fatalf("managed client: %v", err)
			}
			t.Logf("managed client verified both domains, previous image grant revoked=%t", revoked)
		}
		client := http.Client{Transport: &http.Transport{}, Timeout: 5 * time.Second, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
		defer client.CloseIdleConnections()
		probe := func(base, path, token, caller string, status int, overrides ...string) string {
			t.Helper()
			method, body := "GET", ""
			if path == "/v1/calls" {
				method = "POST"
				body = fmt.Sprintf(`{"schema_version":1,"domain_task_id":"new","idempotency_key":"new","channel_account_id":"local","model_id":"fixture","operation":"generate","input_sha256":"%064d"}`, 1)
			}
			req, e := http.NewRequestWithContext(ctx, method, base+path, strings.NewReader(body))
			check(t, e)
			if token != "" {
				req.Header.Set("Authorization", "Bearer "+token)
				req.Header.Set("X-Organization-Id", "org")
				req.Header.Set("X-User-Id", "owner")
				if caller == "" {
					req.Header.Set("X-Station-Id", "station")
					req.Header.Set("X-Request-Id", "request")
				} else {
					req.Header.Set("X-Project-Id", "project")
					req.Header.Set("X-Caller-Id", caller)
				}
			}
			if len(overrides) == 2 {
				req.Header.Set(overrides[0], overrides[1])
			}
			res, e := client.Do(req)
			check(t, e)
			defer res.Body.Close()
			b, e := io.ReadAll(res.Body)
			check(t, e)
			if res.StatusCode != status {
				t.Fatalf("%s got %d want %d", path, res.StatusCode, status)
			}
			return string(b)
		}
		if probe(api, "/health", "", "", 200) != `{"schema_version":1,"alive":true}` {
			t.Fatal("health disclosure")
		}
		probe(api, "/ready", "", "", 200)
		probe(ui, "/works", "", "", 403)
		probe(ui, "/works", img, "", 403)
		probe(ui, "/works", vid, "", 403)
		for _, h := range []string{"X-User-Id", "X-Organization-Id", "X-Station-Id", "X-Project-Id"} {
			probe(ui, "/works", mg, "", 403, h, "other")
		}
		probe(ui, "/works", mg, "", 403, "X-Request-Id", "")
		catalog := probe(ui, "/works", mg, "", 200)
		if !strings.Contains(catalog, clip) || strings.Contains(catalog, photo) == revoked {
			t.Fatal("catalog visibility")
		}
		const image, video = "image-mcp", "video-mcp"
		path := "/v1/calls/" + clip
		probe(api, path, mg, video, 403)
		probe(api, path, img, video, 403)
		probe(api, path, img, image, 404)
		probe(api, path, vid, video, 403, "X-Project-Id", "other")
		probe(api, path, vid, video, 403, "X-User-Id", "other")
		probe(api, path, vid, video, 403, "X-Organization-Id", "other")
		probe(api, "/v1/capabilities", "", "", 403)
		for caller, key := range map[string]string{image: img, video: vid} {
			const path = "/v1/capabilities"
			for _, header := range []string{"X-Project-Id", "X-User-Id", "X-Organization-Id"} {
				probe(api, path, key, caller, 403, header, "")
				probe(api, path, key, caller, 403, header, "other")
			}
			probe(api, path, mg, caller, 403)
			var directory struct {
				Schema       int    `json:"schema_version"`
				Channel      string `json:"channel_id"`
				Version      string
				Capabilities []json.RawMessage
			}
			check(t, json.Unmarshal([]byte(probe(api, path, key, caller, 200)), &directory))
			if directory.Schema != 1 || directory.Channel != "muse" || directory.Version != studioVersion ||
				directory.Capabilities == nil || len(directory.Capabilities) != 0 {
				t.Fatal("expected versioned, empty Muse directory")
			}
		}
		probe(api, "/v1/capabilities", img, video, 403)
		probe(api, "/v1/capabilities", vid, image, 403)
		if !strings.Contains(probe(api, "/v1/calls/by-idempotency/film", vid, video, 200), clip) {
			t.Fatal("lost order")
		}
		if probe(api, path+"/result", vid, video, 200) != "clip original" {
			t.Fatal("wrong result")
		}
		if probe(ui, "/original/"+clip+"/0", mg, "", 200) != "clip original" {
			t.Fatal("wrong preview")
		}
		if revoked {
			probe(ui, "/original/"+photo+"/0", mg, "", 404)
			probe(api, "/v1/calls/"+photo, img, image, 404)
			probe(api, "/v1/calls/by-idempotency/photo", img, image, 404)
			probe(api, "/v1/calls/"+photo+"/result", img, image, 404)
		} else {
			if probe(api, "/v1/calls/"+photo+"/result", img, image, 200) != "image original" {
				t.Fatal("wrong image")
			}
		}
		for caller, token := range map[string]string{image: img, video: vid} {
			probe(api, "/v1/calls", token, caller, 503)
			probe(api, "/v1/calls/by-idempotency/new", token, caller, 404)
		}
	}
	run(false)
	run(false)
	db, e = core.Open(t.Context(), file)
	check(t, e)
	check(t, db.SetGrant(t.Context(), "org", "local", core.Image, false))
	check(t, db.Close())
	run(true)
	db, e = core.Open(t.Context(), file)
	check(t, e)
	check(t, db.SetGrant(t.Context(), "org", "local", core.Image, true))
	check(t, db.Close())
	run(true)
}
