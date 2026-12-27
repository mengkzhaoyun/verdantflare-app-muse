package workbench

import (
	"bufio"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"runtime"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// Exercise the executable from the extracted package, with no provider,
// no production credentials, and a fresh process for each identity.
func testBinary(t *testing.T, dir string) string {
	t.Helper()
	binary := os.Getenv("MUSE_TEST_WORKBENCH_BIN")
	if binary == "" {
		binary = filepath.Join(dir, "workbench.exe")
		build := exec.CommandContext(t.Context(), "go", "build", "-mod=readonly", "-trimpath", "-o", binary, "../../cmd/muse")
		if out, err := build.CombinedOutput(); err != nil {
			t.Fatalf("build: %v: %s", err, out)
		}
	}
	return binary
}

func TestWorkbenchProcessRestart(t *testing.T) {
	dir := t.TempDir()
	binary := testBinary(t, dir)
	db := filepath.Join(dir, "ledger.db")
	owner := core.Scope{Org: "org", Project: "project", User: "owner"}
	s, err := core.Open(t.Context(), db)
	check(t, err)
	defer s.Close()
	original := []byte("fixture image")
	photo := seed(t, s, owner, core.Image, "photo", original)
	source := core.ImageSource{ID: photo, SHA256: fmt.Sprintf("%x", sha256.Sum256(original))}
	clip := seed(t, s, owner, core.Video, "clip", []byte("fixture clip"), source)
	photoPath, clipPath := "/original/"+photo+"/0", "/original/"+clip+"/0"
	type probe func(string, int) []byte
	run := func(sc core.Scope, verify func(core.Catalog, probe)) {
		t.Helper()
		ctx, cancel := context.WithTimeout(t.Context(), 25*time.Second)
		defer cancel()
		secret := rand.Text() + rand.Text()
		cmd := exec.CommandContext(ctx, binary)
		cmd.Dir = dir
		cmd.Env = []string{"MUSE_ORG=" + sc.Org, "MUSE_PROJECT=" + sc.Project, "MUSE_USER=" + sc.User,
			"MUSE_DB=" + db, "MUSE_LOCAL_SECRET=" + secret, "MUSE_PORT=0"}
		if runtime.GOOS == "windows" {
			cmd.Env = append(cmd.Env, "SystemRoot="+os.Getenv("SystemRoot"))
		}
		logs, e := cmd.StderrPipe()
		check(t, e)
		check(t, cmd.Start())
		defer func() { cancel(); _ = cmd.Wait() }()
		line, e := bufio.NewReader(logs).ReadString('\n')
		check(t, e)
		base := regexp.MustCompile(`http://127\.0\.0\.1:[0-9]+$`).FindString(line[:len(line)-1])
		if base == "" {
			t.Fatal("missing loopback listener")
		}
		client := http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
		defer client.CloseIdleConnections()
		get := func(path string, status int) []byte {
			t.Helper()
			req, e := http.NewRequestWithContext(ctx, http.MethodGet, base+path, nil)
			check(t, e)
			if status != 401 {
				req.SetBasicAuth(sc.User, secret)
			}
			if status == 206 {
				req.Header.Set("Range", "bytes=0-6")
			}
			res, e := client.Do(req)
			check(t, e)
			defer res.Body.Close()
			if res.StatusCode != status || res.Header.Get("Cache-Control") != "no-store" {
				t.Fatalf("unexpected reply: %d, expected %d", res.StatusCode, status)
			}
			body, e := io.ReadAll(res.Body)
			check(t, e)
			return body
		}
		get(photoPath, 401)
		var catalog core.Catalog
		check(t, json.Unmarshal(get("/works", 200), &catalog))
		verify(catalog, get)
	}
	visible := func(c core.Catalog, get probe) {
		if len(c.Works) != 2 || c.Works[0].ID != clip || c.Works[0].Source == nil || *c.Works[0].Source != source || c.Works[1].ID != photo {
			t.Fatal("missing fixed source or original order")
		}
		if string(get(photoPath, 200)) != string(original) || string(get(clipPath, 200)) != "fixture clip" {
			t.Fatal("changed original")
		}
	}
	hidden := func(c core.Catalog, get probe) {
		if len(c.Works) != 0 {
			t.Fatal("unexpected catalog access")
		}
		get(photoPath, 404)
		get(clipPath, 404)
	}
	run(owner, visible)
	run(owner, visible)
	other := owner
	other.User = "other"
	run(other, hidden)
	check(t, s.SetGrant(t.Context(), owner.Org, "local", core.Image, false))
	run(owner, func(c core.Catalog, get probe) {
		if len(c.Works) != 1 || c.Works[0].ID != clip || c.Works[0].Source != nil {
			t.Fatal("source visible after image revocation")
		}
		get(photoPath, 404)
		if string(get(clipPath, 206)) != "fixture" {
			t.Fatal("range mismatch")
		}
	})
	check(t, s.SetGrant(t.Context(), owner.Org, "local", core.Image, true))
	check(t, s.SetGrant(t.Context(), owner.Org, "local", core.Video, false))
	run(owner, hidden)
	check(t, s.SetGrant(t.Context(), owner.Org, "local", core.Video, true))
	run(owner, hidden)
}
