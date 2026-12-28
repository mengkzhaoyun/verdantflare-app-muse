package core

import (
	"context"
	"io"
	"slices"
	"strings"
	"testing"
)

type websiteFixture struct {
	lookupErr error
	receipt   WebsiteReceipt
	lookups   int
	slots     []int
	fetch     func(int) (WebsiteJob, int, []byte, error)
}

func (f *websiteFixture) Lookup(_ context.Context, key WebsiteJob) (WebsiteReceipt, error) {
	f.lookups++
	return f.receipt, f.lookupErr
}
func (f *websiteFixture) Fetch(_ context.Context, key WebsiteJob, slot int) (WebsiteJob, int, []byte, error) {
	f.slots = append(f.slots, slot)
	return f.fetch(slot)
}

func TestRecoverOriginalsAfterDisconnect(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		t.Run(string(media), func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			r := request(media, "recover")
			_, err := s.Enqueue(ctx, r)
			must(t, err)
			sends := 0
			var b Binding
			submit := func(_ context.Context, binding Binding, _ []byte, _ []ReferenceData) error {
				sends++
				b = binding
				return io.EOF
			}
			expect(t, s.Dispatch(ctx, r, nil, nil, submit), io.EOF)
			must(t, s.Close())
			s = database(t, path)
			f := &websiteFixture{}
			expect(t, s.RecoverOriginals(ctx, r, f), ErrState)
			if f.lookups != 0 {
				t.Fatal("guessed missing receipt")
			}
			if s.Dispatch(ctx, r, nil, nil, submit) == nil || sends != 1 {
				t.Fatal("resubmission")
			}
			job := WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: media, Job: "accepted"}
			must(t, s.RecordReceipt(ctx, b, job.Job, ""))
			f.receipt = WebsiteReceipt{WebsiteJob: job, State: Running}
			must(t, s.RecoverOriginals(ctx, r, f))
			f.receipt.State = Succeeded
			data := [][]byte{[]byte("first"), []byte("second")}
			for _, part := range data {
				f.receipt.Outputs = append(f.receipt.Outputs, original(media, part))
			}
			f.fetch = func(slot int) (WebsiteJob, int, []byte, error) {
				if slot == 1 && len(f.slots) == 2 {
					return job, slot, nil, io.EOF
				}
				return job, slot, data[slot], nil
			}
			expect(t, s.RecoverOriginals(ctx, r, f), io.EOF)
			must(t, s.Close())
			s = database(t, path)
			c, err := s.Get(ctx, r.Scope, b.ID)
			must(t, err)
			if c.State != Incomplete || c.Job != job.Job {
				t.Fatal(c)
			}
			f.receipt.Outputs[0], f.receipt.Outputs[1] = f.receipt.Outputs[1], f.receipt.Outputs[0]
			expect(t, s.RecoverOriginals(ctx, r, f), ErrConflict)
			f.receipt.Outputs[0], f.receipt.Outputs[1] = f.receipt.Outputs[1], f.receipt.Outputs[0]
			must(t, s.RecoverOriginals(ctx, r, f))
			reads := f.lookups
			must(t, s.RecoverOriginals(ctx, r, f))
			if !slices.Equal(f.slots, []int{0, 1, 1}) || reads != f.lookups || sends != 1 {
				t.Fatal(f.slots)
			}
			for i, part := range data {
				_, body, err := s.Read(ctx, r.Scope, b.ID, i)
				must(t, err)
				if !slices.Equal(body, part) {
					t.Fatal("wrong bytes")
				}
			}
		})
	}
}

func TestRecoverOriginalsRejectsChangedIdentity(t *testing.T) {
	ctx := t.Context()
	s, _ := setup(t)
	r := request(Image, "identity")
	b := start(t, s, r)
	job := WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: Image, Job: "accepted"}
	must(t, s.RecordReceipt(ctx, b, job.Job, ""))
	data := []byte("image")
	f := &websiteFixture{receipt: WebsiteReceipt{WebsiteJob: job, State: Succeeded, Outputs: []Original{original(Image, data)}}}
	changed := r
	changed.InputHash = hash([]byte("different"))
	expect(t, s.RecoverOriginals(ctx, changed, f), ErrConflict)
	if f.lookups != 0 {
		t.Fatal("lookup for changed intent")
	}
	for _, field := range []*string{&f.receipt.Org, &f.receipt.User, &f.receipt.Account, &f.receipt.Job} {
		saved := *field
		*field = "other"
		expect(t, s.RecoverOriginals(ctx, r, f), ErrConflict)
		*field = saved
	}
	f.receipt.Media = Video
	expect(t, s.RecoverOriginals(ctx, r, f), ErrConflict)
	f.receipt.Media = Image
	f.fetch = func(slot int) (WebsiteJob, int, []byte, error) { return job, slot + 1, data, nil }
	expect(t, s.RecoverOriginals(ctx, r, f), ErrConflict)
	f.fetch = func(slot int) (WebsiteJob, int, []byte, error) { return job, slot, []byte("wrong"), nil }
	expect(t, s.RecoverOriginals(ctx, r, f), ErrIntegrity)
	f.fetch = func(slot int) (WebsiteJob, int, []byte, error) {
		must(t, s.SetGrant(ctx, r.Org, r.Account, r.Media, false))
		return job, slot, data, nil
	}
	expect(t, s.RecoverOriginals(ctx, r, f), ErrAccess)
	reads := f.lookups
	expect(t, s.RecoverOriginals(ctx, r, f), ErrAccess)
	if reads != f.lookups {
		t.Fatal("revoked account queried")
	}
	missing, err := s.Missing(ctx, r.Scope, b.ID)
	must(t, err)
	if !slices.Equal(missing, []int{0}) {
		t.Fatal(missing)
	}
}

func TestRecoverOriginalsInterruptedTransfer(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		for _, name := range []string{"interrupted", "late-response", "write-failure"} {
			t.Run(string(media)+"/"+name, func(t *testing.T) {
				ctx := t.Context()
				s, path := setup(t)
				r := request(media, "interrupted")
				b := start(t, s, r)
				job := WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: media, Job: "provider"}
				must(t, s.RecordReceipt(ctx, b, job.Job, ""))
				parts := [][]byte{[]byte("first"), []byte("last")}
				f := &websiteFixture{receipt: WebsiteReceipt{WebsiteJob: job, State: Succeeded, Outputs: []Original{original(media, parts[0]), original(media, parts[1])}}}
				transfer, cancel := context.WithCancel(ctx)
				defer cancel()
				f.fetch = func(slot int) (WebsiteJob, int, []byte, error) {
					if name != "write-failure" && slot == 1 && len(f.slots) == 2 {
						cancel()
						if name == "interrupted" {
							return job, slot, nil, transfer.Err()
						}
					}
					return job, slot, parts[slot], nil
				}
				if name == "write-failure" {
					_, err := s.db.Exec("CREATE TRIGGER fail_second BEFORE UPDATE OF content ON outputs WHEN NEW.slot=1 BEGIN SELECT RAISE(ABORT, 'output write failed'); END")
					must(t, err)
					if err := s.RecoverOriginals(transfer, r, f); err == nil || !strings.Contains(err.Error(), "output write failed") {
						t.Fatalf("unexpected write result: %v", err)
					}
					_, err = s.db.Exec("DROP TRIGGER fail_second")
					must(t, err)
				} else {
					expect(t, s.RecoverOriginals(transfer, r, f), context.Canceled)
				}
				c, err := s.Get(ctx, r.Scope, b.ID)
				must(t, err)
				if c.State != Incomplete || c.Job != job.Job {
					t.Fatalf("after collection failure: %s", c.State)
				}
				next := start(t, s, request(media, "next"))
				must(t, s.RecordReceipt(ctx, next, "", "provider_rejected"))
				must(t, s.Close())
				s = database(t, path)
				must(t, s.RecoverOriginals(ctx, r, f))
				if !slices.Equal(f.slots, []int{0, 1, 1}) {
					t.Fatal(f.slots)
				}
				c, err = s.Get(ctx, r.Scope, b.ID)
				must(t, err)
				if c.State != Succeeded || c.Job != job.Job {
					t.Fatal(c.State)
				}
			})
		}
	}
}

func TestRecoverOriginalsReopenedCollection(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		for _, scenario := range []string{"lookup-disconnect", "fetch-panic", "running-disconnect"} {
			t.Run(string(media)+"/"+scenario, func(t *testing.T) {
				ctx := t.Context()
				s, path := setup(t)
				r := request(media, "interrupted")
				b := start(t, s, r)
				job := WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: media, Job: "original-job"}
				must(t, s.RecordReceipt(ctx, b, job.Job, ""))
				first, last := []byte("first"), []byte("last")
				outputs := []Original{original(media, first), original(media, last)}
				if scenario != "running-disconnect" {
					must(t, s.Manifest(ctx, b, job.Job, outputs))
					must(t, s.Deliver(ctx, b, job.Job, 0, first))
				}
				must(t, s.Close())
				s = database(t, path)
				f := &websiteFixture{receipt: WebsiteReceipt{WebsiteJob: job, State: Succeeded, Outputs: outputs}}
				if scenario == "fetch-panic" {
					f.fetch = func(int) (WebsiteJob, int, []byte, error) { panic("reader stopped") }
					func() {
						defer func() {
							if recover() != "reader stopped" {
								t.Fatal("unexpected reader exit")
							}
						}()
						_ = s.RecoverOriginals(ctx, r, f)
					}()
				} else {
					f.lookupErr = io.EOF
					expect(t, s.RecoverOriginals(ctx, r, f), io.EOF)
				}
				c, err := s.Get(ctx, r.Scope, b.ID)
				must(t, err)
				if scenario == "running-disconnect" {
					if c.State != Running || c.Job != job.Job {
						t.Fatal("unconfirmed completion freed active job")
					}
					return
				}
				if c.State != Incomplete || c.Job != job.Job {
					t.Fatal("interrupted collection still holds queue", c.State)
				}
				next := start(t, s, request(media, "next"))
				must(t, s.RecordReceipt(ctx, next, "", "provider_rejected"))
				f.lookupErr = nil
				f.fetch = func(slot int) (WebsiteJob, int, []byte, error) {
					if slot != 1 {
						t.Fatal("re-fetched existing original")
					}
					return job, slot, last, nil
				}
				must(t, s.RecoverOriginals(ctx, r, f))
				c, err = s.Get(ctx, r.Scope, b.ID)
				must(t, err)
				if c.State != Succeeded || c.Job != job.Job {
					t.Fatal("original job not recovered")
				}
			})
		}
	}
}
