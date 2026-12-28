package core

import (
	"context"
	"encoding/json"
	"io"
	"os"
	"os/exec"
	"testing"
	"time"
)

type composerSession struct {
	*sessionFixture
	store   *Store
	request Request
	trace   WebsiteTrace
}

func (f *composerSession) Submit(ctx context.Context, w WebsiteIntent, _ []byte, _ []ReferenceData, pin PinReceipt) (WebsiteAcceptance, error) {
	f.sends++
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	cmd := exec.CommandContext(ctx, "python", "-B", "-X", "utf8", "testdata/composer.py", string(w.Media))
	cmd.Stderr = os.Stderr
	out, err := cmd.StdoutPipe()
	if err != nil {
		return WebsiteAcceptance{}, err
	}
	in, err := cmd.StdinPipe()
	if err != nil {
		return WebsiteAcceptance{}, err
	}
	defer in.Close()
	if err = cmd.Start(); err != nil {
		return WebsiteAcceptance{}, err
	}
	defer func() {
		if cmd.ProcessState == nil {
			cancel()
			cmd.Wait()
		}
	}()
	dec := json.NewDecoder(out)
	claimed := false
	for {
		var event struct {
			Check   bool
			Media   Media
			Message string
			Trace   *WebsiteTrace
		}
		if err = dec.Decode(&event); err == io.EOF {
			break
		} else if err != nil {
			return WebsiteAcceptance{}, err
		}
		c, err := f.store.ByKey(ctx, f.request.Scope, f.request.Key)
		if err != nil {
			return WebsiteAcceptance{}, err
		}
		if c.ID != w.CallID || c.State != Unknown || c.Accepted != nil {
			return WebsiteAcceptance{}, ErrConflict
		}
		if err = f.store.CheckAccess(ctx, c.Binding(f.request.Scope)); err != nil {
			return WebsiteAcceptance{}, err
		}
		switch {
		case event.Check:
		case !claimed && event.Media == w.Media && hash([]byte(event.Message)) == w.InputHash:
			claimed = true
		case claimed && event.Trace != nil && f.trace.Job == "":
			if err = pin(WebsiteAcceptance{WebsiteIntent: w, Job: event.Trace.Job}, *event.Trace); err != nil {
				return WebsiteAcceptance{}, err
			}
			f.trace = *event.Trace
		default:
			return WebsiteAcceptance{}, ErrConflict
		}
		if _, err = io.WriteString(in, "ok\n"); err != nil {
			return WebsiteAcceptance{}, err
		}
	}
	if err = cmd.Wait(); err != nil {
		return WebsiteAcceptance{}, err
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
			s, path := setup(t)
			ctx := t.Context()
			r := request(media, "composer")
			r.Model = "muse-" + string(media) + "-2"
			f := &composerSession{sessionFixture: queuedSession(t, s, r), store: s, request: r}
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), io.ErrUnexpectedEOF)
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
