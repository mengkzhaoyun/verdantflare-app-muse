package core

import (
	"context"
	"testing"
)

// A test-only trigger schedules revocation exactly at the claim commit,
// before the worker can check the grant and invoke the sender.
func TestDispatchRevokedBeforeSend(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		t.Run(string(media), func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			base := request(Image, "base")
			parent := start(t, s, base)
			body := []byte("original")
			must(t, s.RecordReceipt(ctx, parent, "first", ""))
			must(t, s.Manifest(ctx, parent, "first", []Original{original(Image, body)}))
			must(t, s.Deliver(ctx, parent, "first", 0, body))
			r := request(media, "dependent")
			if media == Image {
				r.Operation = "edit"
			}
			r.Source = &ImageSource{ID: parent.ID, SHA256: hash(body)}
			queued, err := s.Enqueue(ctx, r)
			must(t, err)
			next := request(Video, "independent")
			_, err = s.Enqueue(ctx, next)
			must(t, err)
			_, err = s.db.Exec(`CREATE TEMP TRIGGER revoke_on_claim AFTER UPDATE OF state ON calls
 WHEN NEW.idem='dependent' AND NEW.state='acceptance_unknown'
 BEGIN UPDATE grants SET enabled=0,epoch=epoch+1 WHERE account=NEW.account AND media='image'; END`)
			must(t, err)
			never := func(context.Context, Binding, []byte, []ReferenceData) error {
				t.Fatal("revoked task handed to sender")
				return nil
			}
			expect(t, s.Dispatch(ctx, r, nil, nil, never), ErrAccess)
			must(t, s.Close())
			reopened := database(t, path)
			c, err := reopened.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			if c.ID != queued.ID || c.State != Cancelled || c.Job != "" || c.Accepted == nil || *c.Accepted || c.Reason != "revoked" {
				t.Fatal("not cancelled before handoff")
			}
			must(t, reopened.SetGrant(ctx, r.Org, r.Account, Image, true))
			expect(t, reopened.Dispatch(ctx, r, nil, nil, never), ErrState)
			must(t, reopened.Dispatch(ctx, next, nil, nil, func(ctx context.Context, b Binding, _ []byte, _ []ReferenceData) error {
				return reopened.RecordReceipt(ctx, b, "next-job", "")
			}))
		})
	}
}

func TestDispatchUnknownAfterSend(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	r := request(Video, "lost")
	_, err := s.Enqueue(ctx, r)
	must(t, err)
	next := request(Image, "later")
	_, err = s.Enqueue(ctx, next)
	must(t, err)
	var sent Binding
	calls := 0
	send := func(ctx context.Context, b Binding, _ []byte, _ []ReferenceData) error {
		calls++
		sent = b
		must(t, s.SetGrant(ctx, r.Org, r.Account, Video, false))
		return context.DeadlineExceeded
	}
	expect(t, s.Dispatch(ctx, r, nil, nil, nil), ErrInvalid)
	expect(t, s.Dispatch(ctx, r, []byte("unexpected"), nil, send), ErrInvalid)
	expect(t, s.Dispatch(ctx, r, nil, nil, send), context.DeadlineExceeded)
	must(t, s.Close())
	worker := database(t, path)
	must(t, worker.SetGrant(ctx, r.Org, r.Account, Video, true))
	c, err := worker.Get(ctx, r.Scope, sent.ID)
	must(t, err)
	if c.State != Unknown || c.Accepted != nil || c.Job != "" {
		t.Fatal("timeout mistaken for cancellation")
	}
	expect(t, worker.Dispatch(ctx, r, nil, nil, send), ErrState)
	expect(t, worker.Dispatch(ctx, next, nil, nil, send), ErrBusy)
	if calls != 1 {
		t.Fatal("sent twice")
	}
	must(t, worker.RecordReceipt(ctx, sent, "late-job", ""))
	must(t, worker.ResumeBinding(ctx, sent, "late-job"))
	active, err := worker.Get(ctx, r.Scope, sent.ID)
	must(t, err)
	must(t, worker.ProviderFailed(ctx, active.Binding(r.Scope), "late-job"))
	_, err = worker.Claim(ctx, next)
	must(t, err)
}

func TestWorkerStopsBeforeSend(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		for _, scenario := range []string{"cancel", "revoked", "receipt"} {
			t.Run(string(media)+"/"+scenario, func(t *testing.T) {
				ctx := t.Context()
				s, path := setup(t)
				r := request(media, "first")
				first, err := s.Enqueue(ctx, r)
				must(t, err)
				next := request(Video, "next")
				_, err = s.Enqueue(ctx, next)
				must(t, err)
				c, _, err := s.claim(ctx, r, nil, nil)
				must(t, err)
				b := c.Binding(r.Scope)
				switch scenario {
				case "revoked":
					must(t, s.SetGrant(ctx, r.Org, r.Account, media, false))
				case "receipt":
					must(t, s.RecordReceipt(ctx, b, "existing-job", ""))
				}
				stopped, cancel := context.WithCancel(ctx)
				cancel()
				never := func(context.Context, Binding, []byte, []ReferenceData) error { t.Fatal("unexpected send"); return nil }
				err = s.dispatchClaimed(stopped, b, nil, nil, never)
				if err == nil {
					t.Fatal("interrupted worker returned success")
				}
				must(t, s.Close())
				worker := database(t, path)
				current, err := worker.ByKey(ctx, r.Scope, r.Key)
				must(t, err)
				if current.ID != first.ID {
					t.Fatal("order replaced")
				}
				switch scenario {
				case "receipt":
					if current.State != Running || current.Job != "existing-job" {
						t.Fatal("receipt overwritten")
					}
				case "revoked":
					if current.State != Cancelled || current.Reason != "revoked" {
						t.Fatal("revocation lost", current.State)
					}
				case "cancel":
					if current.State != Queued || current.Accepted != nil || current.Reason != "" || current.Job != "" {
						t.Fatal("unsent order stranded", current.State)
					}
					expect(t, worker.Dispatch(ctx, next, nil, nil, never), ErrBusy)
					sends := 0
					send := func(ctx context.Context, b Binding, _ []byte, _ []ReferenceData) error {
						sends++
						return worker.RecordReceipt(ctx, b, "first-job", "")
					}
					must(t, worker.Dispatch(ctx, r, nil, nil, send))
					expect(t, worker.Dispatch(ctx, r, nil, nil, send), ErrState)
					if sends != 1 {
						t.Fatal("unexpected send count")
					}
				}
			})
		}
	}
}
