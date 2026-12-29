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
	for _, tc := range []struct {
		media   Media
		purpose string
	}{{Image, ""}, {Video, ""}, {Image, "edit"}, {Image, "reference"}} {
		media := tc.media
		for _, pending := range []bool{false, true} {
			mode := "/accepted"
			if pending {
				mode = "/lost-confirmation"
			}
			t.Run(string(media)+tc.purpose+mode, func(t *testing.T) {
				ctx, cancel := context.WithTimeout(t.Context(), 110*time.Second)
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
				resolve := db.TextRecoveryIntent
				recoverOriginal := db.CollectBoundOriginal
				var base []byte
				var refs []ReferenceData
				if tc.purpose != "" {
					resolve = db.ProjectImageRecoveryIntent
					recoverOriginal = db.CollectBoundProjectImage
					r.Import = &ProjectInput{Revision: "00000000-0000-4000-8000-000000000004"}
					if tc.purpose == "edit" {
						base = []byte("original")
						r.Operation = "edit"
						r.Import.Artifact = "vfa1_00000000-0000-7000-8000-000000000001"
						r.Import.SHA256 = hash(base)
					}
					refs = []ReferenceData{{"vfa1_00000000-0000-7000-8000-000000000002", []byte("second")}, {"vfa1_00000000-0000-7000-8000-000000000003", []byte("third")}}
					for _, ref := range refs {
						r.Import.References = append(r.Import.References, Reference{ref.Artifact, hash(ref.Data)})
					}
				}
				fixture := queuedSession(t, db, r)
				var call Call
				if r.Import != nil {
					call, err = db.ClaimImport(ctx, r, base, refs...)
				} else {
					call, err = db.Claim(ctx, r)
				}
				must(t, err)
				trace := WebsiteTrace{"thread", "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", "call_" + strings.Repeat("1", 32)}
				name := "I5-iceland.webp"
				if media == Video {
					trace.Job = "00000000-0000-4000-8000-000000000003"
					name = "V4-iceland-original.mp4"
				}
				binding := call.Binding(r.Scope)
				_, err = resolve(ctx, r.Scope, call.ID)
				expect(t, err, ErrMissing)
				must(t, db.pinWebsiteReceipt(ctx, binding, r, WebsiteAcceptance{WebsiteIntent: fixture.ready.WebsiteIntent, Job: trace.Job}, trace))
				if r.Import != nil {
					_, e := db.TextRecoveryIntent(ctx, r.Scope, call.ID)
					expect(t, e, ErrMissing)
					changed := *r.Import
					changed.References = []Reference{r.Import.References[1], r.Import.References[0]}
					wrong := r
					wrong.Import = &changed
					expect(t, db.CollectBoundProjectImage(ctx, wrong, "invalid", func(context.Context) error { return nil }), ErrConflict)
				}
				intent, err := resolve(ctx, r.Scope, call.ID)
				must(t, err)
				if intent.State != Unknown || intent.Job != "" {
					t.Fatal("expected a pinned but unacknowledged order")
				}
				if !pending {
					must(t, db.RecordReceipt(ctx, binding, trace.Job, ""))
				}
				dir, err := os.MkdirTemp("", "muse-")
				must(t, err)
				defer os.RemoveAll(dir)
				path := filepath.Join(dir, "original.sock")
				controller := filepath.Join(dir, "control.sock")
				expect(t, recoverOriginal(ctx, r, controller, nil), ErrInvalid)
				collect := func() error {
					return recoverOriginal(ctx, r, controller, func(context.Context) error { return nil })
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
				phases := []string{"locate-v1", "verify-v1"}
				if pending {
					phases = append(phases, "confirmed-v1", "revoked", "changed-owner")
				}
				for _, badPhase := range phases {
					go serve(func(conn net.Conn) error {
						line, err := bufio.NewReader(conn).ReadBytes('\n')
						if err != nil {
							return err
						}
						if bytes.Contains(line, []byte(proof)) || bytes.Contains(line, []byte(r.Account)) || bytes.Contains(line, []byte("test prompt")) {
							return errors.New("private data")
						}
						if bytes.Contains(line, []byte("reconcile-v1")) != pending || bytes.Contains(line, []byte(trace.Job)) == pending {
							return errors.New("invalid recovery request")
						}
						for _, phase := range []string{"locate-v1", "verify-v1", "confirmed-v1"} {
							token := ""
							if phase != "locate-v1" {
								token = proof
							}
							if badPhase == "changed-owner" && phase == "confirmed-v1" {
								token = strings.Repeat("a", 64)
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
							if phase == badPhase || ((badPhase == "revoked" || badPhase == "changed-owner") && phase == "confirmed-v1") {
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
					if badPhase == "revoked" {
						checks := 0
						expect(t, recoverOriginal(ctx, r, controller, func(context.Context) error {
							checks++
							if checks == 4 {
								return ErrAccess
							}
							return nil
						}), ErrAccess)
					} else if badPhase == "changed-owner" {
						expect(t, collect(), ErrAccess)
					} else {
						expect(t, collect(), ErrConflict)
					}
					unchanged, err := db.ByKey(ctx, r.Scope, r.Key)
					must(t, err)
					if pending && (unchanged.State != Unknown || unchanged.Job != "") {
						t.Fatal("failed check accepted an order")
					}
					must(t, <-done)
				}
				if os.Getenv("MUSE_BROWSER_TEST") != "1" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" {
					return
				}
				browser := func(conn net.Conn) error {
					cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", "socket", string(media))
					cmd.Stdin = conn
					cmd.Stdout = conn
					cmd.Stderr = os.Stderr
					cmd.WaitDelay = 3 * time.Second
					return cmd.Run()
				}
				if pending {
					go serve(browser)
				}
				go serve(browser)
				must(t, collect())
				must(t, <-done)
				if pending {
					must(t, <-done)
				}
				recovered, err := db.ByKey(ctx, r.Scope, r.Key)
				must(t, err)
				if recovered.Job != trace.Job || recovered.State != Succeeded {
					t.Fatal("original receipt not reconciled")
				}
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
}
