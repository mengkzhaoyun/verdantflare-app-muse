package core

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestDesktopOriginalSocket(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		t.Run(string(media), func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 60*time.Second)
			defer cancel()
			db, err := Open(ctx, filepath.Join(t.TempDir(), "ledger.db"))
			must(t, err)
			defer db.Close()
			r := request(media, "socket")
			r.Model = "muse-" + string(media) + "-2"
			const proof = "2183e51b628725b7f9e177be0575704c03cf625a6a8002ade381f7bb1bb2bb66"
			r.Account, err = desktopAccount(r.Scope, proof)
			must(t, err)
			must(t, db.BindDesktopAccount(ctx, r.Scope, proof))
			must(t, db.SetGrant(ctx, r.Org, r.Account, media, true))
			fixture := queuedSession(t, db, r)
			call, err := db.Claim(ctx, r)
			must(t, err)
			trace := WebsiteTrace{"thread", "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", "call_" + strings.Repeat("1", 32)}
			name := "I5-iceland.webp"
			if media == Video {
				trace.Job = "00000000-0000-4000-8000-000000000003"
				name = "V4-iceland-original.mp4"
			}
			binding := call.Binding(r.Scope)
			must(t, db.pinWebsiteReceipt(ctx, binding, r, WebsiteAcceptance{WebsiteIntent: fixture.ready.WebsiteIntent, Job: trace.Job}, trace))
			must(t, db.RecordReceipt(ctx, binding, trace.Job, ""))
			dir := t.TempDir()
			path := filepath.Join(dir, "original.sock")
			controller := filepath.Join(dir, "control.sock")
			expect(t, db.CollectBoundOriginal(ctx, r, controller, nil), ErrInvalid)
			collect := func() error {
				return db.CollectBoundOriginal(ctx, r, controller, func(context.Context) error { return nil })
			}
			ln, err := net.Listen("unix", path)
			must(t, err)
			defer ln.Close()
			done := make(chan error, 1)
			serve := func(fn func(net.Conn) error) {
				conn, err := ln.Accept()
				if err == nil {
					defer conn.Close()
					conn.SetDeadline(time.Now().Add(50 * time.Second))
					err = fn(conn)
				}
				done <- err
			}
			for _, badPhase := range []string{"locate-v1", "verify-v1"} {
				go serve(func(conn net.Conn) error {
					line, err := bufio.NewReader(conn).ReadBytes('\n')
					if err != nil {
						return err
					}
					if bytes.Contains(line, []byte(proof)) || bytes.Contains(line, []byte(r.Account)) || bytes.Contains(line, []byte("test prompt")) {
						return errors.New("private data")
					}
					for _, phase := range []string{"locate-v1", "verify-v1"} {
						token := ""
						if phase == "verify-v1" {
							token = proof
						}
						event := []string{phase, string(media), token, trace.Thread, trace.Message, trace.Execution, trace.Job}
						if phase == badPhase {
							event[4], event[5] = event[5], event[4]
						}
						if err = json.NewEncoder(conn).Encode(event); err != nil {
							return err
						}
						var ack [1]byte
						n, err := conn.Read(ack[:])
						if phase == badPhase {
							if n != 0 || err == nil {
								return errors.New("wrong trace approved")
							}
							return nil
						}
						if n != 1 || ack[0] != 1 || err != nil {
							return errors.New("valid locator rejected")
						}
					}
					return errors.New("missing rejection")
				})
				expect(t, collect(), ErrConflict)
				must(t, <-done)
			}
			if os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
				return
			}
			go serve(func(conn net.Conn) error {
				cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", "socket", string(media))
				cmd.Stdin = conn
				cmd.Stdout = conn
				cmd.Stderr = os.Stderr
				cmd.WaitDelay = 3 * time.Second
				return cmd.Run()
			})
			must(t, collect())
			must(t, <-done)
			original, err := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), name))
			must(t, err)
			_, body, err := db.Read(ctx, r.Scope, call.ID, 0)
			must(t, err)
			if !bytes.Equal(body, original) {
				t.Fatal("original changed")
			}
			ln.Close()
			must(t, collect())
		})
	}
}
