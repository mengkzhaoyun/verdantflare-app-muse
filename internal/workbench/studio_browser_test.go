package workbench

import (
	"bufio"
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"net/http/httptest"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// The page can request the next test step only through the child process.
// The managed HTTP service exposes no grant control.
func TestStudioBrowserRevocation(t *testing.T) {
	fixtures := os.Getenv("MUSE_LOCAL_FIXTURES")
	if fixtures == "" || os.Getenv("MUSE_BROWSER_TEST") != "1" {
		t.Skip("requires Playwright and archived originals")
	}
	for _, scenario := range []string{"image", "video", "late-video", "regrant", "midstream"} {
		t.Run(scenario, func(t *testing.T) {
			first := core.Media(scenario)
			if scenario == "regrant" {
				first = core.Image
			} else if scenario == "late-video" || scenario == "midstream" {
				first = core.Video
			}
			ctx, cancel := context.WithTimeout(t.Context(), 60*time.Second)
			defer cancel()
			db, e := core.Open(ctx, filepath.Join(t.TempDir(), "orders.db"))
			check(t, e)
			defer db.Close()
			sc := core.Scope{Org: "org", User: "user", Project: "project"}
			ids := map[core.Media]string{}
			photo, e := os.ReadFile(filepath.Join(fixtures, "I5-iceland.webp"))
			check(t, e)
			film, e := os.ReadFile(filepath.Join(fixtures, "V4-iceland-original.mp4"))
			check(t, e)
			ids[core.Image] = seed(t, db, sc, core.Image, "image", photo)
			source := core.ImageSource{ID: ids[core.Image], Slot: 0, SHA256: fmt.Sprintf("%x", sha256.Sum256(photo))}
			ids[core.Video] = seed(t, db, sc, core.Video, "video", film, source)
			key := func() string { return rand.Text() + rand.Text() }
			c := Credentials{"station", key(), key(), key()}
			ui, _, e := Managed(db, sc, c)
			check(t, e)
			srv := httptest.NewServer(ui)
			defer srv.Close()
			cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/studio_browser.py")
			in, e := cmd.StdinPipe()
			check(t, e)
			out, e := cmd.StdoutPipe()
			check(t, e)
			var stderr bytes.Buffer
			cmd.Stderr = &stderr
			check(t, cmd.Start())
			defer func() {
				in.Close()
				cancel()
				if cmd.ProcessState == nil {
					_ = cmd.Wait()
				}
			}()
			check(t, json.NewEncoder(in).Encode(map[string]any{"origin": srv.URL, "secret": c.Management, "ids": ids, "first": first, "late": scenario == "late-video", "regrant": scenario == "regrant", "midstream": scenario == "midstream"}))
			second := core.Video
			if first == core.Video {
				second = core.Image
			}
			lines := bufio.NewScanner(out)
			for _, domain := range []core.Media{first, second} {
				if !lines.Scan() || lines.Text() != string(domain) {
					in.Close()
					cancel()
					_ = cmd.Wait()
					t.Fatalf("expected revoke %s: %s", domain, stderr.String())
				}
				check(t, db.SetGrant(ctx, sc.Org, "local", domain, false))
				reply := "done"
				if scenario == "regrant" && domain == core.Image {
					// Reuse the exact original bytes under a new grant and call ID.
					reply = seed(t, db, sc, core.Image, "replacement", photo)
					if reply == ids[core.Image] {
						t.Fatal("old image task reused")
					}
				}
				_, e = fmt.Fprintln(in, reply)
				check(t, e)
			}
			in.Close()
			if e = cmd.Wait(); e != nil {
				t.Fatalf("browser verification: %v %s", e, stderr.String())
			}
		})
	}
}
