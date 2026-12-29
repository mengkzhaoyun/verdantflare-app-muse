package core

import (
	"bufio"
	"bytes"
	"context"
	"encoding/binary"
	"encoding/json"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

type browserPipe struct {
	io.ReadCloser
	io.WriteCloser
}

func (p browserPipe) Close() error {
	p.WriteCloser.Close()
	return p.ReadCloser.Close()
}

func TestComposerLedger(t *testing.T) {
	if os.Getenv("MUSE_BROWSER_TEST") != "1" {
		t.Skip("requires Playwright")
	}
	for _, media := range []Media{Image, Video} {
		modes := []string{"normal", "disconnect", "review-interrupted", "review-navigation"}
		if media == Video && os.Getenv("MUSE_LOCAL_FIXTURES") != "" {
			modes = append(modes, "first-frame")
		}
		if media == Image && os.Getenv("MUSE_LOCAL_FIXTURES") != "" {
			modes = append(modes, "edit", "reference")
		}
		for _, mode := range modes {
			t.Run(string(media)+"-"+mode, func(t *testing.T) {
				path := filepath.Join(t.TempDir(), "orders.db")
				s := database(t, path)
				ctx := t.Context()
				r := request(media, "composer")
				// Deterministic offline binding for sample@example.invalid and a zero salt.
				const proof = "2183e51b628725b7f9e177be0575704c03cf625a6a8002ade381f7bb1bb2bb66"
				account, err := desktopAccount(r.Scope, proof)
				must(t, err)
				must(t, s.BindDesktopAccount(ctx, r.Scope, proof))
				must(t, s.SetGrant(ctx, r.Org, account, media, true))
				r.Account = account
				r.Model = "muse-" + string(media) + "-2"
				parameters := map[string]any{map[Media]string{Image: "engine", Video: "route"}[media]: "muse",
					"project_id": "project", "model": r.Model, "prompt": "test prompt"}
				var source []byte
				if mode == "first-frame" {
					source, err = os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), "I5-iceland.webp"))
					must(t, err)
					must(t, s.SetGrant(ctx, r.Org, account, Image, true))
					parent := request(Image, "source")
					parent.Account = account
					parent.Model = "muse-image-2"
					base := start(t, s, parent)
					must(t, s.RecordReceipt(ctx, base, "parent-job", ""))
					must(t, s.Manifest(ctx, base, "parent-job", []Original{original(Image, source)}))
					must(t, s.Deliver(ctx, base, "parent-job", 0, source))
					r.Source = &ImageSource{ID: base.ID, SHA256: hash(source)}
					parameters["artifact_id"] = "vfa1_11111111-1111-7111-8111-111111111111"
					parameters["duration_seconds"] = 5
					parameters["image_output"] = map[string]any{"slot": 0, "sha256": hash(source), "image_task": "imgtask-1111111111111111", "artifact_id": parameters["artifact_id"]}
				}
				var refs []ReferenceData
				if mode == "edit" || mode == "reference" {
					r.DomainTask = "imgtask-1111111111114111"
					pin := &ProjectInput{Revision: "00000000-0000-4000-8000-000000000004"}
					r.Import = pin
					project := map[string]any{"kind": "user_import", "purpose": mode, "scope": map[string]string{"organization_id": r.Org, "user_id": r.User, "project_id": r.Project, "revision_id": pin.Revision}}
					parameters["project_input"] = project
					var ids []string
					var items []map[string]any
					for i, name := range []string{"I3-lake.webp", "I5-iceland.webp", "I4-gold.webp"} {
						if i == 0 && mode != "edit" {
							continue
						}
						data, e := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), name))
						must(t, e)
						id := "vfa1_11111111-1111-7111-8111-11111111111" + string(rune('1'+i))
						item := map[string]any{"artifact_id": id, "sha256": hash(data), "mime": "image/webp", "size": len(data), "path": name}
						if i == 0 {
							r.Operation = "edit"
							pin.Artifact, pin.SHA256 = id, hash(data)
							source = data
							parameters["artifact_id"] = id
							project["file"] = item
						} else {
							ids = append(ids, id)
							items = append(items, item)
							pin.References = append(pin.References, Reference{id, hash(data)})
							refs = append(refs, ReferenceData{id, data})
						}
					}
					parameters["reference_artifact_ids"] = ids
					project["references"] = items
				}
				params, err := json.Marshal(parameters)
				must(t, err)
				r.InputHash = hash(params)
				_, err = s.Enqueue(ctx, r)
				must(t, err)
				run, cancel := context.WithTimeout(ctx, 40*time.Second)
				defer cancel()
				cmd := exec.CommandContext(run, "python", "-B", "-X", "utf8", "testdata/composer.py", string(media), mode)
				profile := t.TempDir()
				interrupted := mode == "review-interrupted" || mode == "review-navigation"
				if interrupted {
					cmd.Args = append(cmd.Args, profile)
				}
				if r.Import != nil {
					cmd.Args = append(cmd.Args, string(params))
				}
				if mode == "first-frame" || r.Import != nil {
					if r.Source != nil {
						cmd.Args = append(cmd.Args, r.Source.SHA256)
					}
					cmd.Env = []string{}
					for _, v := range os.Environ() {
						if !strings.HasPrefix(v, "MUSE_LOCAL_FIXTURES=") {
							cmd.Env = append(cmd.Env, v)
						}
					}
				}
				cmd.Stderr = os.Stderr
				out, err := cmd.StdoutPipe()
				must(t, err)
				in, err := cmd.StdinPipe()
				must(t, err)
				defer in.Close()
				must(t, cmd.Start())
				defer func() {
					if cmd.ProcessState == nil {
						in.Close()
						cancel()
						cmd.Wait()
					}
				}()
				if r.Import != nil {
					identity, _ := json.Marshal([]string{r.Org, r.User, r.Project})
					err = json.NewEncoder(in).Encode([]string{"submit-project-v1", hash(identity),
						"abcdefff-0000-4000-8000-000000000003", "abcdefff-0000-4000-8000-000000000002",
						string(media), account, r.DomainTask, r.Key, r.InputHash, mode, r.Import.Revision})
				} else if mode == "first-frame" {
					identity, _ := json.Marshal([]string{r.Org, r.User, r.Project})
					err = json.NewEncoder(in).Encode([]string{"submit-frame-v1", hash(identity),
						"abcdefff-0000-4000-8000-000000000003", "abcdefff-0000-4000-8000-000000000002",
						string(media), account, r.DomainTask, r.Key, r.InputHash, r.Source.SHA256})
				} else {
					_, err = io.WriteString(in, account+"\n")
				}
				must(t, err)
				pipe := browserPipe{out, in}
				if r.Import != nil {
					err = s.DispatchDesktop(run, r, source, refs, pipe)
				} else {
					err = s.DispatchDesktop(run, r, nil, nil, pipe)
				}
				if mode != "disconnect" && !interrupted {
					must(t, err)
				} else {
					expect(t, err, io.ErrUnexpectedEOF)
				}
				must(t, cmd.Wait())
				must(t, s.Close())
				s = database(t, path)
				expect(t, s.DispatchDesktop(ctx, r, nil, nil, pipe), ErrState)
				c, err := s.ByKey(ctx, r.Scope, r.Key)
				must(t, err)
				trace := WebsiteTrace{Thread: "thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: "call_11111111111111111111111111111111"}
				if media == Video {
					trace.Job = "00000000-0000-4000-8000-000000000003"
				}
				if mode == "disconnect" || interrupted {
					if c.State != Unknown || c.Job != "" || c.Accepted != nil {
						t.Fatal("lost claim")
					}
					b := c.Binding(r.Scope)
					wrong := trace
					wrong.Thread = "other"
					expect(t, s.ReconcileReceipt(ctx, b, wrong), ErrConflict)
					if interrupted && os.Getenv("MUSE_LOCAL_FIXTURES") != "" {
						recoverInterruptedReview(t, s, r, c, trace, profile)
						return
					}
					must(t, s.ReconcileReceipt(ctx, b, trace))
				}
				c, err = s.ByKey(ctx, r.Scope, r.Key)
				must(t, err)
				if c.State != Running || c.Job != trace.Job {
					t.Fatal("original job not recovered")
				}
			})
		}
	}
}

// Use the same profile and receipt created before the interrupted page check.
// Both recovery connections run in fresh browser processes with no submit socket.
func recoverInterruptedReview(t *testing.T, db *Store, r Request, c Call, trace WebsiteTrace, profile string) {
	t.Helper()
	ctx, cancel := context.WithTimeout(t.Context(), 90*time.Second)
	defer cancel()
	dir, err := os.MkdirTemp("", "review-")
	must(t, err)
	defer os.RemoveAll(dir)
	ln, err := net.Listen("unix", filepath.Join(dir, "original.sock"))
	must(t, err)
	defer ln.Close()
	done := make(chan error, 2)
	go func() {
		for range 2 {
			conn, e := ln.Accept()
			if e != nil {
				done <- e
				return
			}
			cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "../../clients/browser/test_muse_original.py", "recover", string(r.Media), profile)
			cmd.Stdin, cmd.Stdout, cmd.Stderr = conn, conn, os.Stderr
			cmd.WaitDelay = 3 * time.Second
			e = cmd.Run()
			conn.Close()
			done <- e
			if e != nil {
				return
			}
		}
	}()
	must(t, db.CollectBoundOriginal(ctx, r, filepath.Join(dir, "control.sock"), func(context.Context) error { return nil }))
	for range 2 {
		select {
		case e := <-done:
			must(t, e)
		case <-ctx.Done():
			t.Fatal(ctx.Err())
		}
	}
	recovered, err := db.ByKey(ctx, r.Scope, r.Key)
	must(t, err)
	if recovered.ID != c.ID || recovered.State != Succeeded || recovered.Job != trace.Job {
		t.Fatal("incorrect original")
	}
	name := "I5-iceland.webp"
	if r.Media == Video {
		name = "V4-iceland-original.mp4"
	}
	want, err := os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), name))
	must(t, err)
	_, data, err := db.Read(ctx, r.Scope, c.ID, 0)
	must(t, err)
	if !bytes.Equal(data, want) {
		t.Fatal("original changed")
	}
}

func TestDesktopDispatchGuards(t *testing.T) {
	for _, mode := range []string{"wrong-task", "wrong-media", "wrong-digest", "wrong-owner", "revoked", "cancel", "extra-file", "pin-before-claim", "stage-before-claim", "stage-twice", "skip-pin", "different-pin", "revoke-staged", "wrong-final"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
			defer cancel()
			s := database(t, filepath.Join(t.TempDir(), "orders.db"))
			r := request(Image, "guard")
			proof := strings.Repeat("1", 64)
			account, err := desktopAccount(r.Scope, proof)
			must(t, err)
			r.Account = account
			r.Model = "muse-image-2"
			must(t, s.BindDesktopAccount(ctx, r.Scope, proof))
			must(t, s.SetGrant(ctx, r.Org, account, Image, true))
			_, err = s.Enqueue(ctx, r)
			must(t, err)
			host, worker := net.Pipe()
			defer worker.Close()
			must(t, worker.SetDeadline(time.Now().Add(4*time.Second)))
			result := make(chan error, 1)
			go func() { result <- s.DispatchDesktop(ctx, r, nil, nil, host) }()
			enc, dec := json.NewEncoder(worker), bufio.NewReader(worker)
			send := func(event []string, ok bool) {
				t.Helper()
				must(t, enc.Encode(event))
				line, e := dec.ReadString('\n')
				if ok && (e != nil || line != "ok\n") {
					t.Fatal("missing acknowledgement", e)
				}
				if !ok && (e != io.EOF || line != "") {
					t.Fatal("unexpected acknowledgement", e)
				}
			}
			ready := []string{proof, "ready", r.Org, r.User, r.Project, r.DomainTask, r.Key, account, string(r.Media), r.Model, r.Operation, r.InputHash}
			state, want := Queued, ErrConflict
			switch mode {
			case "wrong-task":
				ready[5] = "other"
			case "wrong-media":
				ready[8] = "video"
			case "wrong-digest":
				ready[11] = hash([]byte("other"))
			case "wrong-owner":
				ready[0] = strings.Repeat("2", 64)
				want = ErrAccess
			case "revoked":
				send([]string{proof, "check"}, true)
				must(t, s.SetGrant(ctx, r.Org, account, Image, false))
				want = ErrState
				state = Cancelled
			case "cancel":
				send([]string{proof, "check"}, true)
				cancel()
				want = context.Canceled
			default:
				send(ready, true)
				state = Unknown
				job := "call_" + strings.Repeat("a", 32)
				pin := []string{proof, "pin", "thread", "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002", job}
				switch mode {
				case "extra-file":
					send([]string{proof, "claim", r.InputHash, hash([]byte("other"))}, false)
				case "pin-before-claim":
					send(pin, false)
				case "stage-before-claim", "stage-twice", "skip-pin", "different-pin", "revoke-staged":
					stage := append([]string(nil), pin...)
					stage[1] = "stage"
					if mode == "stage-before-claim" {
						send(stage, false)
						break
					}
					send([]string{proof, "claim", r.InputHash}, true)
					send(stage, true)
					send([]string{proof, "check"}, true)
					switch mode {
					case "stage-twice":
						send(stage, false)
					case "skip-pin":
						send([]string{proof, "done", job}, false)
					case "different-pin":
						pin[3] = "00000000-0000-4000-8000-000000000009"
						send(pin, false)
					case "revoke-staged":
						must(t, s.SetGrant(ctx, r.Org, account, Image, false))
						want = ErrAccess
						send(pin, false)
					}
				case "wrong-final":
					send([]string{proof, "claim", r.InputHash}, true)
					send(pin, true)
					send([]string{proof, "done", "call_" + strings.Repeat("b", 32)}, false)
				}
			}
			if state != Unknown && mode != "cancel" {
				send(ready, false)
			}
			expect(t, <-result, want)
			c, err := s.ByKey(t.Context(), r.Scope, r.Key)
			must(t, err)
			if state == Cancelled {
				if c.State != Cancelled || c.Reason != "revoked" || c.Accepted == nil || *c.Accepted || c.Job != "" {
					t.Fatal("revocation lost")
				}
				return
			}
			if c.Job != "" || c.Accepted != nil || c.State != state {
				t.Fatal("incorrect state", c.State)
			}
		})
	}
}

func TestFrameTransferStopsBeforeNextChunk(t *testing.T) {
	for _, mode := range []string{"revoke-image", "revoke-video", "repeat", "skip", "claim", "other-owner"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
			defer cancel()
			s := database(t, filepath.Join(t.TempDir(), "orders.db"))
			proof := strings.Repeat("1", 64)
			r := request(Video, "video")
			account, e := desktopAccount(r.Scope, proof)
			must(t, e)
			must(t, s.BindDesktopAccount(ctx, r.Scope, proof))
			for _, media := range []Media{Image, Video} {
				must(t, s.SetGrant(ctx, r.Org, account, media, true))
			}
			parent := request(Image, "parent")
			parent.Account, parent.Model = account, "muse-image-2"
			base := start(t, s, parent)
			const size = 512 << 10
			source := bytes.Repeat([]byte("s"), size+10)
			must(t, s.RecordReceipt(ctx, base, "parent-job", ""))
			must(t, s.Manifest(ctx, base, "parent-job", []Original{original(Image, source)}))
			must(t, s.Deliver(ctx, base, "parent-job", 0, source))
			r.Account, r.Model = account, "muse-video-2"
			r.Source = &ImageSource{ID: base.ID, SHA256: hash(source)}
			_, e = s.Enqueue(ctx, r)
			must(t, e)
			host, worker := net.Pipe()
			defer worker.Close()
			must(t, worker.SetDeadline(time.Now().Add(8*time.Second)))
			result := make(chan error, 1)
			go func() { result <- s.DispatchDesktop(ctx, r, nil, nil, host) }()
			enc := json.NewEncoder(worker)
			must(t, enc.Encode([]string{proof, "ready", r.Org, r.User, r.Project, r.DomainTask, r.Key, account, string(r.Media), r.Model, r.Operation, r.InputHash, r.Source.SHA256}))
			ack := make([]byte, 3)
			_, e = io.ReadFull(worker, ack)
			must(t, e)
			if string(ack) != "ok\n" {
				t.Fatal("ready")
			}
			must(t, enc.Encode([]string{proof, "frame-v1", "0"}))
			chunk := make([]byte, size+4)
			_, e = io.ReadFull(worker, chunk)
			must(t, e)
			if binary.BigEndian.Uint32(chunk) != uint32(len(source)) || !bytes.Equal(chunk[4:], source[:size]) {
				t.Fatal("wrong first chunk")
			}
			next := []string{proof, "frame-v1", "524288"}
			switch mode {
			case "revoke-image":
				must(t, s.SetGrant(ctx, r.Org, account, Image, false))
			case "revoke-video":
				must(t, s.SetGrant(ctx, r.Org, account, Video, false))
			case "repeat":
				next[2] = "0"
			case "skip":
				next[2] = "524289"
			case "claim":
				next = []string{proof, "claim", r.InputHash, r.Source.SHA256}
			case "other-owner":
				next[0] = strings.Repeat("2", 64)
			}
			must(t, enc.Encode(next))
			if n, e := worker.Read(ack); n != 0 || e != io.EOF {
				t.Fatal("unexpected transfer", n, e)
			}
			if e := <-result; e != ErrAccess && e != ErrConflict {
				t.Fatal("unexpected refusal", e)
			}
			call, e := s.ByKey(ctx, r.Scope, r.Key)
			must(t, e)
			if call.State != Unknown || call.Accepted != nil || call.Job != "" {
				t.Fatal("unsafe retry or false acceptance")
			}
		})
	}
}

func TestOrderedImageTransferRequiresNextInput(t *testing.T) {
	for _, mode := range []string{"repeat", "skip", "claim", "revoke"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithTimeout(t.Context(), 10*time.Second)
			defer cancel()
			s := database(t, filepath.Join(t.TempDir(), "orders.db"))
			proof := strings.Repeat("1", 64)
			r := request(Image, "edit")
			account, err := desktopAccount(r.Scope, proof)
			must(t, err)
			must(t, s.BindDesktopAccount(ctx, r.Scope, proof))
			must(t, s.SetGrant(ctx, r.Org, account, Image, true))
			r.Account, r.Model, r.Operation = account, "muse-image-2", "edit"
			base := []byte("original")
			ref := ReferenceData{"vfa1_00000000-0000-7000-8000-000000000002", []byte("reference")}
			r.Import = &ProjectInput{Revision: "00000000-0000-4000-8000-000000000004",
				Artifact: "vfa1_00000000-0000-7000-8000-000000000001", SHA256: hash(base),
				References: []Reference{{ref.Artifact, hash(ref.Data)}}}
			_, err = s.Enqueue(ctx, r)
			must(t, err)
			host, worker := net.Pipe()
			defer worker.Close()
			must(t, worker.SetDeadline(time.Now().Add(8*time.Second)))
			result := make(chan error, 1)
			go func() { result <- s.DispatchDesktop(ctx, r, base, []ReferenceData{ref}, host) }()
			enc := json.NewEncoder(worker)
			must(t, enc.Encode([]string{proof, "ready", r.Org, r.User, r.Project, r.DomainTask, r.Key, account, string(r.Media), r.Model, r.Operation, r.InputHash, hash(base), hash(ref.Data)}))
			ack := make([]byte, 3)
			_, err = io.ReadFull(worker, ack)
			must(t, err)
			if string(ack) != "ok\n" {
				t.Fatal("ready")
			}
			must(t, enc.Encode([]string{proof, "project-image-v1", "0", "0"}))
			chunk := make([]byte, 4+len(base))
			_, err = io.ReadFull(worker, chunk)
			must(t, err)
			if int(binary.BigEndian.Uint32(chunk)) != len(base) || !bytes.Equal(chunk[4:], base) {
				t.Fatal("wrong base image")
			}
			next := []string{proof, "project-image-v1", "1", "0"}
			switch mode {
			case "repeat":
				next[2] = "0"
			case "skip":
				next[2] = "2"
			case "claim":
				next = []string{proof, "claim", r.InputHash, hash(base), hash(ref.Data)}
			case "revoke":
				must(t, s.SetGrant(ctx, r.Org, account, Image, false))
			}
			must(t, enc.Encode(next))
			if n, e := worker.Read(ack); n != 0 || e != io.EOF {
				t.Fatal("leaked another attachment")
			}
			if <-result == nil {
				t.Fatal("accepted invalid transfer")
			}
			call, e := s.ByKey(ctx, r.Scope, r.Key)
			must(t, e)
			if call.State != Unknown || call.Job != "" || call.Accepted != nil {
				t.Fatal("unsafe retry state")
			}
		})
	}
}
