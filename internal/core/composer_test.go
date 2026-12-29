package core

import (
	"context"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"testing"
	"time"
)

type composerSession struct {
	*sessionFixture
	store   *Store
	request Request
	trace   WebsiteTrace
	dec     *json.Decoder
	in      io.Writer
}

func (f *composerSession) Inspect(ctx context.Context) (WebsiteReadiness, error) {
	f.inspections++
	verified := false
	for {
		var event struct {
			Proof string
			Ready bool
		}
		if err := f.dec.Decode(&event); err != nil {
			return WebsiteReadiness{}, err
		}
		if event.Ready && verified {
			return f.ready, nil
		}
		if err := f.store.CheckDesktopCall(ctx, f.request, f.ready.CallID, event.Proof, Queued); err != nil {
			return WebsiteReadiness{}, err
		}
		verified = true
		if _, err := io.WriteString(f.in, "ok\n"); err != nil {
			return WebsiteReadiness{}, err
		}
	}
}

func (f *composerSession) Submit(ctx context.Context, w WebsiteIntent, _ []byte, _ []ReferenceData, pin PinReceipt) (WebsiteAcceptance, error) {
	f.sends++
	if _, err := io.WriteString(f.in, "ok\n"); err != nil {
		return WebsiteAcceptance{}, err
	}
	claimed := false
	var proof string
	for {
		var event struct {
			Proof   string
			Media   Media
			Message string
			Trace   *WebsiteTrace
		}
		if err := f.dec.Decode(&event); err == io.EOF {
			break
		} else if err != nil {
			return WebsiteAcceptance{}, err
		}
		if event.Proof != "" {
			proof = event.Proof
		}
		if err := f.store.CheckDesktopCall(ctx, f.request, w.CallID, proof, Unknown); err != nil {
			return WebsiteAcceptance{}, err
		}
		switch {
		case event.Proof != "":
		case !claimed && event.Media == w.Media && hash([]byte(event.Message)) == w.InputHash:
			claimed = true
		case claimed && event.Trace != nil && f.trace.Job == "":
			if err := pin(WebsiteAcceptance{WebsiteIntent: w, Job: event.Trace.Job}, *event.Trace); err != nil {
				return WebsiteAcceptance{}, err
			}
			f.trace = *event.Trace
		default:
			return WebsiteAcceptance{}, ErrConflict
		}
		if _, err := io.WriteString(f.in, "ok\n"); err != nil {
			return WebsiteAcceptance{}, err
		}
	}
	// Lose the final answer after a synchronous pin.
	return WebsiteAcceptance{}, io.ErrUnexpectedEOF
}

func TestComposerLedger(t *testing.T) {
	if os.Getenv("MUSE_BROWSER_TEST") != "1" {
		t.Skip("requires Playwright")
	}
	for _, media := range []Media{Image, Video} {
		t.Run(string(media), func(t *testing.T) {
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
			run, cancel := context.WithTimeout(ctx, 40*time.Second)
			defer cancel()
			cmd := exec.CommandContext(run, "python", "-B", "-X", "utf8", "testdata/composer.py", string(media))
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
			f := &composerSession{sessionFixture: queuedSession(t, s, r), store: s, request: r,
				dec: json.NewDecoder(out), in: in}
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), io.ErrUnexpectedEOF)
			must(t, cmd.Wait())
			must(t, s.Close())
			s = database(t, path)
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrState)
			c, err := s.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			if c.State != Unknown || f.trace.Job == "" || f.sends != 1 || f.inspections != 1 {
				t.Fatal("lost claim or receipt")
			}
			b := c.Binding(r.Scope)
			wrong := f.trace
			wrong.Thread = "other"
			expect(t, s.ReconcileReceipt(ctx, b, wrong), ErrConflict)
			must(t, s.ReconcileReceipt(ctx, b, f.trace))
			c, err = s.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			if c.State != Running || c.Job != f.trace.Job {
				t.Fatal("original job not recovered")
			}
		})
	}
}
