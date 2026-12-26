package core

import (
	"bytes"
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
