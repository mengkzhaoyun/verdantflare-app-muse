package core

import (
	"bytes"
	"os"
	"path/filepath"
	"testing"
)

func TestStaleWorkerAfterExplicitRebind(t *testing.T) {
	for _, medium := range []Media{Image, Video} {
		t.Run(string(medium), func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			stale := database(t, path)
			r := request(medium, "revoke")
			old := start(t, stale, r)
			must(t, stale.RecordReceipt(ctx, old, "original", ""))
			a, b := []byte("stored"), []byte("missing")
			files := []Original{original(medium, a), original(medium, b)}
			must(t, stale.Manifest(ctx, old, "original", files))
			must(t, stale.Deliver(ctx, old, "original", 0, a))
			must(t, stale.CollectionFailed(ctx, old, "original"))
			must(t, s.SetGrant(ctx, r.Org, r.Account, medium, false))
			expect(t, stale.CollectionFailed(ctx, old, "original"), ErrAccess)
			expect(t, stale.Restore(ctx, old, "original", 1, b), ErrAccess)
			must(t, s.SetGrant(ctx, r.Org, r.Account, medium, true))
			expect(t, stale.Restore(ctx, old, "original", 1, b), ErrAccess)
			must(t, s.ResumeBinding(ctx, old, "original"))
			if err := stale.Restore(ctx, old, "original", 1, b); err != ErrAccess {
				t.Fatalf("stale worker repaired original after reauthorization: %v", err)
			}
			expect(t, stale.CheckAccess(ctx, old), ErrAccess)
			expect(t, stale.Manifest(ctx, old, "original", files), ErrAccess)
			expect(t, stale.ResumeBinding(ctx, old, "original"), ErrAccess)
			missing, err := s.Missing(ctx, r.Scope, old.ID)
			must(t, err)
			if len(missing) != 1 || missing[0] != 1 {
				t.Fatal(missing)
			}
			current, err := s.Get(ctx, r.Scope, old.ID)
			must(t, err)
			must(t, s.Restore(ctx, bind(r, current), "original", 1, b))
			_, data, err := s.Read(ctx, r.Scope, old.ID, 0)
			must(t, err)
			if !bytes.Equal(data, a) {
				t.Fatal("valid slot was overwritten")
			}
		})
	}
}
func TestStaleFailureCannotReleaseQueue(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	worker := database(t, path)
	r := request(Video, "first")
	old := start(t, worker, r)
	must(t, worker.RecordReceipt(ctx, old, "j", ""))
	next := request(Image, "second")
	_, err := s.Enqueue(ctx, next)
	must(t, err)
	must(t, s.SetGrant(ctx, r.Org, r.Account, r.Media, false))
	expect(t, worker.ProviderFailed(ctx, old, "j"), ErrAccess)
	must(t, s.SetGrant(ctx, r.Org, r.Account, r.Media, true))
	expect(t, worker.ProviderFailed(ctx, old, "j"), ErrAccess)
	must(t, s.ResumeBinding(ctx, old, "j"))
	expect(t, worker.ProviderFailed(ctx, old, "j"), ErrAccess)
	_, err = s.Claim(ctx, next)
	expect(t, err, ErrBusy)
	c, err := s.Get(ctx, r.Scope, old.ID)
	must(t, err)
	must(t, s.ProviderFailed(ctx, bind(r, c), "j"))
	start(t, s, next)
}

func TestRevocationDuringOriginalTransfer(t *testing.T) {
	for _, media := range []Media{Image, Video} {
		other := Video
		if media == Video {
			other = Image
		}
		for _, state := range []State{Unknown, Running, Collecting} {
			t.Run(string(media)+"/"+string(state), func(t *testing.T) {
				ctx := t.Context()
				s, path := setup(t)
				worker := database(t, path)
				r := request(media, "source")
				b := start(t, worker, r)
				next := request(other, "next")
				_, err := s.Enqueue(ctx, next)
				must(t, err)
				job := WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: media, Job: "original"}
				if state != Unknown {
					must(t, worker.RecordReceipt(ctx, b, job.Job, ""))
				}
				if state != Collecting {
					must(t, s.SetGrant(ctx, r.Org, r.Account, media, false))
					_, err = s.Claim(ctx, next)
					expect(t, err, ErrBusy)
					current, err := s.Get(ctx, r.Scope, b.ID)
					must(t, err)
					if current.State != state {
						t.Fatal("released unconfirmed job")
					}
					return
				}
				first, last := []byte("first"), []byte("last")
				if os.Getenv("MUSE_TEST_ICELAND") == "1" && os.Getenv("MUSE_LOCAL_FIXTURES") != "" {
					name := "I5-iceland.webp"
					if media == Video {
						name = "V4-iceland-original.mp4"
					}
					last, err = os.ReadFile(filepath.Join(os.Getenv("MUSE_LOCAL_FIXTURES"), name))
					must(t, err)
					t.Log("recovering", name, len(last))
				}
				reader := &websiteFixture{receipt: WebsiteReceipt{WebsiteJob: job, State: Succeeded, Outputs: []Original{original(media, first), original(media, last)}}}
				reader.fetch = func(slot int) (WebsiteJob, int, []byte, error) {
					if slot == 0 {
						return job, slot, first, nil
					}
					must(t, s.SetGrant(ctx, r.Org, r.Account, media, false))
					return job, slot, last, nil
				}
				expect(t, worker.RecoverOriginals(ctx, r, reader), ErrAccess)
				expect(t, worker.CollectionFailed(ctx, b, job.Job), ErrAccess)
				must(t, worker.Close())
				must(t, s.Close())
				s = database(t, path)
				current, err := s.Get(ctx, r.Scope, b.ID)
				must(t, err)
				if current.State != Incomplete || current.Reason != "collection_failed" || current.Job != job.Job || current.Accepted == nil || !*current.Accepted {
					t.Fatal("revoked transfer still occupies queue or lost acceptance", current.State)
				}
				missing, err := s.Missing(ctx, r.Scope, b.ID)
				must(t, err)
				if len(missing) != 1 || missing[0] != 1 {
					t.Fatal("accepted late response or lost previous output")
				}
				nextCall, err := s.Claim(ctx, next)
				must(t, err)
				must(t, s.SetGrant(ctx, r.Org, r.Account, media, true))
				expect(t, s.RecoverOriginals(ctx, r, reader), ErrAccess)
				if reader.lookups != 1 {
					t.Fatal("reauthorization implicitly resumed an old task")
				}
				must(t, s.ResumeBinding(ctx, b, job.Job))
				reader.fetch = func(slot int) (WebsiteJob, int, []byte, error) {
					if slot != 1 {
						t.Fatal("downloaded existing original")
					}
					return job, slot, last, nil
				}
				must(t, s.RecoverOriginals(ctx, r, reader))
				_, data, err := s.Read(ctx, r.Scope, b.ID, 0)
				must(t, err)
				if !bytes.Equal(first, data) {
					t.Fatal("changed first original")
				}
				_, restored, err := s.Read(ctx, r.Scope, b.ID, 1)
				must(t, err)
				if !bytes.Equal(last, restored) {
					t.Fatal("missing original not restored")
				}
				active, err := s.Get(ctx, next.Scope, nextCall.ID)
				must(t, err)
				if active.State != Unknown {
					t.Fatal("repair changed next task")
				}
			})
		}
	}
}
