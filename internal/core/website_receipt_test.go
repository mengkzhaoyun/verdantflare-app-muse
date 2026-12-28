package core

import (
	"bytes"
	"context"
	"io"
	"os"
	"strings"
	"testing"
)

func TestWebsiteTraceConflict(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	r := request(Image, "original")
	r.Model = "muse-image-2"
	f := queuedSession(t, s, r)
	call, err := s.Claim(ctx, r)
	must(t, err)
	b := call.Binding(r.Scope)
	trace := WebsiteTrace{Thread: "private-thread", Message: "00000000-0000-4000-8000-000000000001",
		Execution: "00000000-0000-4000-8000-000000000002", Job: "call_" + strings.Repeat("a", 32)}
	a := WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: trace.Job}
	expect(t, s.CheckWebsiteThread(ctx, b, trace.Thread), ErrMissing)
	expect(t, s.ReconcileReceipt(ctx, b, trace), ErrMissing)
	wrong := a
	wrong.InputHash = strings.Repeat("e", 64)
	expect(t, s.pinWebsiteReceipt(ctx, b, r, wrong, trace), ErrConflict)
	must(t, s.pinWebsiteReceipt(ctx, b, r, a, trace))
	other := database(t, path)
	for _, k := range []string{"message", "execution", "job", "thread"} {
		x := trace
		switch k {
		case "message":
			x.Message = trace.Execution
		case "execution":
			x.Execution = trace.Message
		case "job":
			x.Job = "call_" + strings.Repeat("b", 32)
		case "thread":
			x.Thread = "another"
		}
		variant := a
		variant.Job = x.Job
		expect(t, other.pinWebsiteReceipt(ctx, b, r, variant, x), ErrConflict)
		expect(t, other.ReconcileReceipt(ctx, b, x), ErrConflict)
	}
	expect(t, s.RecordReceipt(ctx, b, "other-job", ""), ErrConflict)
	expect(t, s.RecordReceipt(ctx, b, "", "moderation"), ErrConflict)
	data, err := os.ReadFile(path)
	must(t, err)
	for _, v := range []string{trace.Thread, trace.Message, trace.Execution, trace.Job} {
		if bytes.Contains(data, []byte(v)) {
			t.Fatal("plaintext pending identifier")
		}
	}
	expect(t, s.CheckCollectionThread(ctx, b, trace.Thread, trace.Job), ErrConflict)
	must(t, other.ReconcileReceipt(ctx, b, trace))
	must(t, s.CheckCollectionThread(ctx, b, trace.Thread, trace.Job))
	expect(t, s.CheckCollectionThread(ctx, b, "another", trace.Job), ErrConflict)
	expect(t, s.CheckCollectionThread(ctx, b, trace.Thread, "other-job"), ErrConflict)
	must(t, s.RecordReceipt(ctx, b, trace.Job, ""))
}

type interruptedSession struct {
	*sessionFixture
	retained PinReceipt
}

func (f *interruptedSession) Submit(_ context.Context, _ WebsiteIntent, _ []byte, _ []ReferenceData, pin PinReceipt) (WebsiteAcceptance, error) {
	f.retained = pin
	return WebsiteAcceptance{}, io.EOF
}

func TestWebsiteLegacyUnknown(t *testing.T) {
	s, path := setup(t)
	ctx := t.Context()
	r := request(Video, "old")
	r.Model = "muse-video-2"
	f := &interruptedSession{sessionFixture: queuedSession(t, s, r)}
	expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), io.EOF)
	trace := WebsiteTrace{Thread: "current", Message: "00000000-0000-4000-8000-000000000001",
		Execution: "00000000-0000-4000-8000-000000000002", Job: "00000000-0000-4000-8000-000000000003"}
	expect(t, f.retained(WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: trace.Job}, trace), ErrState)
	// Reproduce the previous schema on this test's isolated ledger.
	_, err := s.db.ExecContext(ctx, "DROP TABLE website_receipts")
	must(t, err)
	must(t, s.Close())
	s = database(t, path)
	call, err := s.ByKey(ctx, r.Scope, r.Key)
	must(t, err)
	if call.State != Unknown || call.Job != "" || call.Accepted != nil {
		t.Fatal("legacy state changed")
	}
	b := call.Binding(r.Scope)
	expect(t, s.CheckWebsiteThread(ctx, b, trace.Thread), ErrMissing)
	expect(t, s.ReconcileReceipt(ctx, b, trace), ErrMissing)
	expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrState)
	must(t, s.SetGrant(ctx, r.Org, r.Account, Video, false))
	must(t, s.SetGrant(ctx, r.Org, r.Account, Video, true))
	expect(t, s.ResumeWebsiteReceipt(ctx, b, trace.Thread, func(func() error) (WebsiteTrace, error) {
		t.Fatal("missing sender receipt opened browser")
		return trace, nil
	}), ErrMissing)
	expect(t, s.CheckCollectionThread(ctx, b, trace.Thread, trace.Job), ErrAccess)
	must(t, s.RecordReceipt(ctx, b, trace.Job, ""))
	must(t, s.ResumeBinding(ctx, b, trace.Job))
	current, err := s.Get(ctx, r.Scope, b.ID)
	must(t, err)
	b = current.Binding(r.Scope)
	must(t, s.CheckCollectionThread(ctx, b, trace.Thread, trace.Job))
	expect(t, s.CheckCollectionThread(ctx, b, trace.Thread, "other-job"), ErrConflict)
	expect(t, s.CheckWebsiteThread(ctx, b, trace.Thread), ErrMissing)
}

func TestExplicitUnknownRecovery(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	r := request(Image, "reauthorize")
	r.Model = "muse-image-2"
	f := queuedSession(t, s, r)
	call, err := s.Claim(ctx, r)
	must(t, err)
	old := call.Binding(r.Scope)
	trace := WebsiteTrace{Thread: "private-thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: "call_" + strings.Repeat("c", 32)}
	a := WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: trace.Job}
	must(t, s.pinWebsiteReceipt(ctx, old, r, a, trace))
	never := func(func() error) (WebsiteTrace, error) { t.Fatal("unexpected lookup"); return WebsiteTrace{}, nil }
	expect(t, s.ResumeWebsiteReceipt(ctx, old, trace.Thread, never), ErrAccess)
	must(t, s.SetGrant(ctx, r.Org, r.Account, Image, false))
	expect(t, s.ResumeWebsiteReceipt(ctx, old, trace.Thread, never), ErrAccess)
	must(t, s.SetGrant(ctx, r.Org, r.Account, Image, true))
	other := database(t, path)
	expect(t, other.ResumeWebsiteReceipt(ctx, old, "wrong", never), ErrConflict)
	expect(t, other.ReconcileReceipt(ctx, old, trace), ErrAccess)
	expect(t, s.ResumeWebsiteReceipt(ctx, old, trace.Thread, func(check func() error) (WebsiteTrace, error) {
		must(t, check())
		must(t, other.SetGrant(ctx, r.Org, r.Account, Image, false))
		must(t, other.SetGrant(ctx, r.Org, r.Account, Image, true))
		expect(t, check(), ErrAccess)
		return trace, nil
	}), ErrAccess)
	expect(t, s.ResumeWebsiteReceipt(ctx, old, trace.Thread, func(check func() error) (WebsiteTrace, error) {
		must(t, check())
		wrong := trace
		wrong.Execution = wrong.Message
		return wrong, nil
	}), ErrConflict)
	before, err := other.Get(ctx, r.Scope, call.ID)
	must(t, err)
	if before.State != Unknown || before.Accepted != nil || before.epoch != call.epoch || before.Job != "" {
		t.Fatal("premature rebind")
	}
	var expired func() error
	must(t, other.ResumeWebsiteReceipt(ctx, old, trace.Thread, func(check func() error) (WebsiteTrace, error) {
		expired = check
		must(t, check())
		expect(t, s.CheckAccess(ctx, old), ErrAccess)
		return trace, nil
	}))
	if expired() == nil {
		t.Fatal("retained inspection grant")
	}
	expect(t, s.CheckAccess(ctx, old), ErrAccess)
	after, err := s.Get(ctx, r.Scope, call.ID)
	must(t, err)
	if after.State != Running || after.Job != trace.Job || after.Accepted == nil || !*after.Accepted {
		t.Fatal("lost original")
	}
	must(t, s.CheckAccess(ctx, after.Binding(r.Scope)))
	expect(t, s.ResumeWebsiteReceipt(ctx, after.Binding(r.Scope), trace.Thread, never), ErrState)
}

func TestResumeVideoRequiresOriginalImageGrant(t *testing.T) {
	ctx := t.Context()
	s, _ := setup(t)
	parent := start(t, s, request(Image, "base"))
	data := []byte("first frame")
	must(t, s.RecordReceipt(ctx, parent, "source", ""))
	must(t, s.Manifest(ctx, parent, "source", []Original{original(Image, data)}))
	must(t, s.Deliver(ctx, parent, "source", 0, data))
	r := request(Video, "clip")
	r.Model = "muse-video-2"
	r.Source = &ImageSource{ID: parent.ID, SHA256: hash(data)}
	f := queuedSession(t, s, r)
	call, err := s.Claim(ctx, r)
	must(t, err)
	b := call.Binding(r.Scope)
	trace := WebsiteTrace{Thread: "frame", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: "00000000-0000-4000-8000-000000000003"}
	never := func(func() error) (WebsiteTrace, error) {
		t.Fatal("unexpected browser read")
		return WebsiteTrace{}, nil
	}
	must(t, s.pinWebsiteReceipt(ctx, b, r, WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: trace.Job}, trace))
	must(t, s.SetGrant(ctx, r.Org, r.Account, Video, false))
	must(t, s.SetGrant(ctx, r.Org, r.Account, Video, true))
	expect(t, s.ResumeWebsiteReceipt(ctx, b, trace.Thread, func(check func() error) (WebsiteTrace, error) {
		must(t, check())
		must(t, s.SetGrant(ctx, r.Org, r.Account, Image, false))
		expect(t, check(), ErrAccess)
		return trace, nil
	}), ErrAccess)
	must(t, s.SetGrant(ctx, r.Org, r.Account, Image, true))
	expect(t, s.ResumeWebsiteReceipt(ctx, b, trace.Thread, never), ErrAccess)
	must(t, s.ResumeBinding(ctx, parent, "source"))
	must(t, s.ResumeWebsiteReceipt(ctx, b, trace.Thread, func(check func() error) (WebsiteTrace, error) {
		return trace, check()
	}))
}

type delayedJobSession struct {
	*sessionFixture
	submitWithPin func(PinReceipt)
	resultErr     error
}

func (f *delayedJobSession) Submit(_ context.Context, _ WebsiteIntent, _ []byte, _ []ReferenceData, pin PinReceipt) (WebsiteAcceptance, error) {
	f.submitWithPin(pin)
	if f.resultErr != nil {
		return WebsiteAcceptance{}, f.resultErr
	}
	return WebsiteAcceptance{}, io.EOF
}

func TestWebsiteOldJobCannotPinNewCall(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		t.Run(string(media), func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			job, next := "call_"+strings.Repeat("a", 32), "call_"+strings.Repeat("b", 32)
			if media == Video {
				job, next = "00000000-0000-4000-8000-000000000003", "00000000-0000-4000-8000-000000000004"
			}
			old := start(t, s, request(media, "previous"))
			must(t, s.RecordReceipt(ctx, old, job, ""))
			must(t, s.ProviderFailed(ctx, old, job))
			r := request(media, "current")
			r.Model = "muse-" + string(media) + "-2"
			f := queuedSession(t, s, r)
			call, err := s.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			b := call.Binding(r.Scope)
			a := WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: job}
			trace := WebsiteTrace{Thread: "current-thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: job}
			submits := 0
			session := &delayedJobSession{sessionFixture: f, submitWithPin: func(pin PinReceipt) {
				submits++
				expect(t, pin(a, trace), ErrConflict)
				expect(t, s.CheckWebsiteThread(ctx, b, trace.Thread), ErrMissing)
				trace.Job, a.Job = next, next
				must(t, pin(a, trace))
			}}
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, session), io.EOF)
			must(t, s.Close())
			reopened := database(t, path)
			expect(t, reopened.DispatchWebsite(ctx, r, nil, nil, session), ErrState)
			if submits != 1 {
				t.Fatal("sent twice")
			}
			must(t, reopened.ReconcileReceipt(ctx, b, trace))
			must(t, reopened.CheckCollectionThread(ctx, b, trace.Thread, next))
			must(t, reopened.ProviderFailed(ctx, old, job))
		})
	}
}

func TestWebsiteConflictLeavesUnknown(t *testing.T) {
	for _, mode := range []string{"stale-only", "wrong-owner"} {
		t.Run(mode, func(t *testing.T) {
			ctx := t.Context()
			s, _ := setup(t)
			old := start(t, s, request(Image, "old"))
			job := "call_" + strings.Repeat("e", 32)
			must(t, s.RecordReceipt(ctx, old, job, ""))
			must(t, s.ProviderFailed(ctx, old, job))
			r := request(Image, "new")
			r.Model = "muse-image-2"
			f := queuedSession(t, s, r)
			session := &delayedJobSession{sessionFixture: f, submitWithPin: func(pin PinReceipt) {
				trace := WebsiteTrace{Thread: "current", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: job}
				a := WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: job}
				expect(t, pin(a, trace), ErrConflict)
				if mode == "wrong-owner" {
					trace.Job = "call_" + strings.Repeat("f", 32)
					a.Job = trace.Job
					a.User = "other"
					expect(t, pin(a, trace), ErrConflict)
					a.User = r.User
					expect(t, pin(a, trace), ErrConflict)
				}
			}}
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, session), ErrConflict)
			c, err := s.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			if c.State != Unknown || c.Accepted != nil || c.Job != "" {
				t.Fatal("unexpected acceptance")
			}
			expect(t, s.CheckWebsiteThread(ctx, c.Binding(r.Scope), "current"), ErrMissing)
		})
	}
}

func TestReceiveSenderEventsStops(t *testing.T) {
	for _, mode := range []string{"closed", "cancel", "owner", "revoke"} {
		t.Run(mode, func(t *testing.T) {
			ctx, cancel := context.WithCancel(t.Context())
			defer cancel()
			s, _ := setup(t)
			r := request(Image, "receive")
			r.Model = "muse-image-2"
			f := queuedSession(t, s, r)
			target := WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: "call_" + strings.Repeat("f", 32)}
			trace := WebsiteTrace{Thread: "thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: target.Job}
			events := make(chan SenderEvent, 2)
			var want error
			remaining := 0
			session := &delayedJobSession{sessionFixture: f}
			session.submitWithPin = func(pin PinReceipt) {
				switch mode {
				case "closed":
					close(events)
					want = io.EOF
				case "cancel":
					cancel()
					want = context.Canceled
				case "owner", "revoke":
					first := target
					if mode == "owner" {
						first.User = "wrong"
						want = ErrConflict
					} else {
						must(t, s.SetGrant(t.Context(), r.Org, r.Account, r.Media, false))
						want = ErrAccess
					}
					events <- SenderEvent{first, trace}
					events <- SenderEvent{target, trace}
					remaining = 1
				}
				got, err := pin.Receive(ctx, events)
				session.resultErr = err
				expect(t, err, want)
				if got != (WebsiteAcceptance{}) || len(events) != remaining {
					t.Fatal("consumed another receipt")
				}
			}
			err := s.DispatchWebsite(t.Context(), r, nil, nil, session)
			expect(t, err, want)
			call, err := s.ByKey(t.Context(), r.Scope, r.Key)
			must(t, err)
			if call.State != Unknown || call.Job != "" || call.Accepted != nil {
				t.Fatal("unexpected acceptance")
			}
		})
	}
}

// A crashed sender may have handed its callback to a separate transport
// goroutine. Only evidence received before the sender exited can be recovered.
func TestWebsiteSenderPanicClosesReceipt(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		for _, pinned := range []bool{false, true} {
			name := string(media) + "-before"
			if pinned {
				name = string(media) + "-after"
			}
			t.Run(name, func(t *testing.T) {
				ctx := t.Context()
				s, path := setup(t)
				r := request(media, "interrupted")
				r.Model = "muse-" + string(media) + "-2"
				f := queuedSession(t, s, r)
				trace := WebsiteTrace{Thread: "thread", Message: "00000000-0000-4000-8000-000000000001", Execution: "00000000-0000-4000-8000-000000000002", Job: "call_" + strings.Repeat("c", 32)}
				if media == Video {
					trace.Job = "00000000-0000-4000-8000-000000000003"
				}
				a := WebsiteAcceptance{WebsiteIntent: f.ready.WebsiteIntent, Job: trace.Job}
				var late PinReceipt
				sends := 0
				sender := &delayedJobSession{sessionFixture: f, submitWithPin: func(pin PinReceipt) {
					sends++
					late = pin
					if pinned {
						must(t, pin(a, trace))
					}
					panic("sender stopped")
				}}
				func() {
					defer func() {
						if recover() != "sender stopped" {
							t.Fatal("unexpected sender exit")
						}
					}()
					_ = s.DispatchWebsite(ctx, r, nil, nil, sender)
				}()
				expect(t, late(a, trace), ErrState)
				must(t, s.Close())
				reopened := database(t, path)
				expect(t, reopened.DispatchWebsite(ctx, r, nil, nil, sender), ErrState)
				c, err := reopened.ByKey(ctx, r.Scope, r.Key)
				must(t, err)
				if c.State != Unknown || c.Accepted != nil || c.Job != "" || sends != 1 {
					t.Fatal("lost original submission state")
				}
				b := c.Binding(r.Scope)
				if !pinned {
					expect(t, reopened.ReconcileReceipt(ctx, b, trace), ErrMissing)
					return
				}
				must(t, reopened.ReconcileReceipt(ctx, b, trace))
				must(t, reopened.CheckCollectionThread(ctx, b, trace.Thread, trace.Job))
			})
		}
	}
}
