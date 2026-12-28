package core

import (
	"context"
	"io"
	"slices"
	"testing"
)

type sessionFixture struct {
	ready              WebsiteReadiness
	inspections, sends int
	submit             func(WebsiteIntent, []byte, []ReferenceData) (WebsiteAcceptance, error)
}

func (f *sessionFixture) Inspect(context.Context) (WebsiteReadiness, error) {
	f.inspections++
	return f.ready, nil
}
func (f *sessionFixture) Submit(_ context.Context, w WebsiteIntent, data []byte, refs []ReferenceData, _ PinReceipt) (WebsiteAcceptance, error) {
	f.sends++
	return f.submit(w, data, refs)
}

func queuedSession(t *testing.T, s *Store, r Request) *sessionFixture {
	t.Helper()
	c, err := s.Enqueue(t.Context(), r)
	must(t, err)
	w := WebsiteIntent{Org: r.Org, User: r.User, Account: r.Account, CallID: c.ID, Media: r.Media,
		Model: r.Model, Operation: r.Operation, InputHash: r.InputHash}
	return &sessionFixture{ready: WebsiteReadiness{WebsiteIntent: w, SignedIn: true, Permitted: true}}
}

func TestWebsiteBeforeClaim(t *testing.T) {
	ctx := t.Context()
	s, _ := setup(t)
	r := request(Image, "image")
	r.Model = "muse-image-2"
	f := queuedSession(t, s, r)
	good := f.ready
	for _, flag := range []*bool{&f.ready.SignedIn, &f.ready.Permitted, &f.ready.NeedsConfirmation} {
		*flag = !*flag
		expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrAccess)
		f.ready = good
	}
	for _, field := range []*string{&f.ready.Org, &f.ready.User, &f.ready.Account, &f.ready.CallID, &f.ready.Model, &f.ready.Operation, &f.ready.InputHash} {
		*field = "wrong"
		expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrConflict)
		f.ready = good
	}
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	must(t, err)
	if c.State != Queued || f.sends != 0 {
		t.Fatal("premature handoff")
	}
	f.submit = func(w WebsiteIntent, _ []byte, _ []ReferenceData) (WebsiteAcceptance, error) {
		return WebsiteAcceptance{WebsiteIntent: w, Rejection: "moderation"}, nil
	}
	must(t, s.DispatchWebsite(ctx, r, nil, nil, f))
	c, err = s.ByKey(ctx, r.Scope, r.Key)
	must(t, err)
	if c.State != Failed || c.Reason != "moderation" || c.Accepted == nil || *c.Accepted {
		t.Fatal(c)
	}
}

func TestWebsiteHandoff(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		for _, useSource := range []bool{false, true} {
			t.Run(string(media)+map[bool]string{true: "-source", false: "-text"}[useSource], func(t *testing.T) {
				s, path := setup(t)
				ctx := t.Context()
				r := request(media, "original")
				r.Model = "muse-" + string(media) + "-2"
				var body []byte
				if useSource {
					parent := start(t, s, request(Image, "parent"))
					body = []byte("verified image")
					must(t, s.RecordReceipt(ctx, parent, "parent-job", ""))
					must(t, s.Manifest(ctx, parent, "parent-job", []Original{original(Image, body)}))
					must(t, s.Deliver(ctx, parent, "parent-job", 0, body))
					r.Source = &ImageSource{ID: parent.ID, SHA256: hash(body)}
					if media == Image {
						r.Operation = "edit"
					}
				}
				f := queuedSession(t, s, r)
				job := map[Media]string{Image: "call_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", Video: "00000000-0000-4000-8000-000000000003"}[media]
				send, cancel := context.WithCancel(ctx)
				defer cancel()
				f.submit = func(w WebsiteIntent, src []byte, refs []ReferenceData) (WebsiteAcceptance, error) {
					if !slices.Equal(src, body) || len(refs) != 0 || w != f.ready.WebsiteIntent {
						t.Fatal("inputs changed")
					}
					cancel()
					return WebsiteAcceptance{WebsiteIntent: w, Job: job}, nil
				}
				must(t, s.DispatchWebsite(send, r, nil, nil, f))
				must(t, s.Close())
				s = database(t, path)
				expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrState)
				c, err := s.ByKey(ctx, r.Scope, r.Key)
				must(t, err)
				if c.State != Running || c.Job != job || f.sends != 1 || f.inspections != 1 {
					t.Fatal(c)
				}
			})
		}
	}
}

func TestWebsiteUnconfirmed(t *testing.T) {
	for _, reason := range []string{"disconnected", "wrong-order", "empty", "ambiguous"} {
		t.Run(reason, func(t *testing.T) {
			s, _ := setup(t)
			r := request(Video, "original")
			r.Model = "muse-video-2"
			f := queuedSession(t, s, r)
			f.submit = func(w WebsiteIntent, _ []byte, _ []ReferenceData) (WebsiteAcceptance, error) {
				a := WebsiteAcceptance{WebsiteIntent: w, Job: "00000000-0000-4000-8000-000000000003"}
				switch reason {
				case "disconnected":
					return a, io.EOF
				case "wrong-order":
					a.CallID = "other"
				case "empty":
					a.Job = ""
				case "ambiguous":
					a.Rejection = "moderation"
				}
				return a, nil
			}
			ctx := t.Context()
			if s.DispatchWebsite(ctx, r, nil, nil, f) == nil {
				t.Fatal("unexpected receipt")
			}
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrState)
			c, err := s.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			if c.State != Unknown || c.Job != "" || c.Accepted != nil || f.sends != 1 {
				t.Fatal(c)
			}
		})
	}
}

func TestWebsiteDirectReceiptMedia(t *testing.T) {
	for _, tc := range []struct {
		media Media
		job   string
	}{
		{Video, "call_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
		{Image, "00000000-0000-4000-8000-000000000003"},
		{Video, "video-projects"},
		{Image, "call_short"},
	} {
		t.Run(string(tc.media)+"-"+tc.job, func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			r := request(tc.media, "direct")
			r.Model = "muse-" + string(tc.media) + "-2"
			f := queuedSession(t, s, r)
			f.submit = func(w WebsiteIntent, _ []byte, _ []ReferenceData) (WebsiteAcceptance, error) {
				return WebsiteAcceptance{WebsiteIntent: w, Job: tc.job}, nil
			}
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrConflict)
			must(t, s.Close())
			s = database(t, path)
			expect(t, s.DispatchWebsite(ctx, r, nil, nil, f), ErrState)
			c, err := s.ByKey(ctx, r.Scope, r.Key)
			must(t, err)
			if c.State != Unknown || c.Job != "" || c.Accepted != nil || c.Reason != "submission_unknown" || f.sends != 1 || f.inspections != 1 {
				t.Fatal("invalid job bound or sent again")
			}
		})
	}
}
