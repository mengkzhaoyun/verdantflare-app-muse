package core

import (
	"encoding/json"
	"path/filepath"
	"strings"
	"testing"
)

func TestImportedProjectRecovery(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	data := []byte("verified import")
	pin := ProjectInput{Revision: "00000000-0000-0000-0000-000000000004", Artifact: "vfa1_00000000-0000-7000-8000-000000000001", SHA256: hash(data)}
	r := request(Video, "first-frame")
	r.Import = &pin
	bad := r
	bad.Source = &ImageSource{ID: "local", SHA256: pin.SHA256}
	_, err := s.Enqueue(ctx, bad)
	expect(t, err, ErrInvalid)
	bad = r
	bad.Media = Image
	_, err = s.Enqueue(ctx, bad)
	expect(t, err, ErrInvalid)
	_, err = s.Enqueue(ctx, r)
	must(t, err)
	must(t, s.Close())
	s = database(t, path)
	plain := r
	plain.Import = nil
	got, err := s.RecoverRequest(ctx, plain)
	must(t, err)
	if got.Source != nil || got.Import == nil || !got.Import.matches(pin) {
		t.Fatal("incorrect import")
	}
	changed := pin
	changed.SHA256 = hash([]byte("other"))
	bad = r
	bad.Import = &changed
	_, err = s.RecoverRequest(ctx, bad)
	expect(t, err, ErrConflict)
	_, err = s.Claim(ctx, got)
	expect(t, err, ErrIntegrity)
	_, err = s.ClaimImport(ctx, got, []byte("other"))
	expect(t, err, ErrIntegrity)
	_, err = s.ClaimImport(ctx, got, data)
	must(t, err)
	_, err = s.ClaimImport(ctx, got, data)
	expect(t, err, ErrState)
}

func TestSourceRecovery(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	plain := request(Image, "source")
	raw, e := json.Marshal(plain)
	must(t, e)
	if strings.Contains(string(raw), `"source":`) {
		t.Fatal("legacy intent changed")
	}
	finish := func(r Request, blobs ...string) ImageSource {
		b := start(t, s, r)
		must(t, s.RecordReceipt(ctx, b, r.Key, ""))
		manifest := []Original{}
		for _, data := range blobs {
			manifest = append(manifest, original(r.Media, []byte(data)))
		}
		must(t, s.Manifest(ctx, b, r.Key, manifest))
		for i, data := range blobs {
			must(t, s.Deliver(ctx, b, r.Key, i, []byte(data)))
		}
		n := len(blobs) - 1
		return ImageSource{ID: b.ID, Slot: n, SHA256: manifest[n].SHA256}
	}
	src := finish(plain, "one", "two")
	edit := request(Image, "edited")
	edit.Operation = "edit"
	edit.Source = &src
	for _, change := range []func(*Request){func(r *Request) { r.Project = "wrong" }, func(r *Request) { r.User = "wrong" }, func(r *Request) { r.Org = "wrong" }} {
		other := edit
		change(&other)
		_, e := s.Enqueue(ctx, other)
		if other.Org != edit.Org {
			expect(t, e, ErrAccess)
		} else {
			expect(t, e, ErrMissing)
		}
	}
	wrong := src
	wrong.Slot = 0
	bad := edit
	bad.Source = &wrong
	_, e = s.Enqueue(ctx, bad)
	expect(t, e, ErrIntegrity)
	wrong.Slot = 4
	_, e = s.Enqueue(ctx, bad)
	expect(t, e, ErrMissing)
	wrong.Slot = -1
	_, e = s.Enqueue(ctx, bad)
	expect(t, e, ErrInvalid)
	result := finish(edit, "gold")
	bad = edit
	bad.Source = nil
	_, e = s.Enqueue(ctx, bad)
	expect(t, e, ErrConflict)
	video := request(Video, "derived")
	video.Source = &result
	clip := finish(video, "video")
	bad = request(Video, "cannot-use-video")
	bad.Source = &clip
	_, e = s.Enqueue(ctx, bad)
	expect(t, e, ErrInvalid)
	must(t, s.Close())
	s = database(t, path)
	list, e := s.Catalog(ctx, plain.Scope)
	must(t, e)
	if len(list.Works) != 4 || list.Works[0].Source == nil || *list.Works[0].Source != result || list.Works[1].Source == nil || *list.Works[1].Source != src {
		t.Fatal("lost fixed output reference")
	}
	child := request(Video, "waiting")
	child.Source = &src
	_, e = s.Enqueue(ctx, child)
	must(t, e)
	independent := request(Video, "independent")
	_, e = s.Enqueue(ctx, independent)
	must(t, e)
	must(t, s.SetGrant(ctx, plain.Org, plain.Account, Image, false))
	must(t, s.SetGrant(ctx, plain.Org, plain.Account, Image, true))
	pending, e := s.ByKey(ctx, child.Scope, child.Key)
	must(t, e)
	if pending.State != Cancelled {
		t.Fatal("queued child still live")
	}
	_, e = s.Claim(ctx, independent)
	must(t, e)
	list, e = s.Catalog(ctx, plain.Scope)
	must(t, e)
	if len(list.Works) != 3 {
		t.Fatal("wrong visible orders")
	}
	for _, w := range list.Works {
		if w.Source != nil || w.Media != Video {
			t.Fatal("revoked image source leaked")
		}
	}
	retry := request(Video, "retry")
	retry.Source = &src
	_, e = s.Enqueue(ctx, retry)
	expect(t, e, ErrAccess)
}

func TestSourceIntegrityAtClaim(t *testing.T) {
	ctx := t.Context()
	s := database(t, filepath.Join(t.TempDir(), "source.db"))
	r := request(Image, "base")
	must(t, s.SetGrant(ctx, r.Org, r.Account, r.Media, true))
	b := start(t, s, r)
	data := []byte("original")
	must(t, s.RecordReceipt(ctx, b, "job", ""))
	must(t, s.Manifest(ctx, b, "job", []Original{original(Image, data)}))
	must(t, s.Deliver(ctx, b, "job", 0, data))
	child := request(Image, "edit")
	child.Operation = "edit"
	child.Source = &ImageSource{ID: b.ID, SHA256: hash(data)}
	_, e := s.Enqueue(ctx, child)
	must(t, e)
	_, e = s.db.Exec("UPDATE outputs SET content=? WHERE call_id=?", []byte("damaged"), b.ID)
	must(t, e)
	_, e = s.Claim(ctx, child)
	expect(t, e, ErrIntegrity)
	c, e := s.ByKey(ctx, r.Scope, child.Key)
	must(t, e)
	if c.State != Queued {
		t.Fatal("corrupt image handed off")
	}
	must(t, s.Restore(ctx, b, "job", 0, data))
	_, e = s.Claim(ctx, child)
	must(t, e)
}

func TestSourceAccessBeforeReceipt(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	r := request(Image, "base")
	parent := start(t, s, r)
	data := []byte("original")
	must(t, s.RecordReceipt(ctx, parent, "image-job", ""))
	must(t, s.Manifest(ctx, parent, "image-job", []Original{original(Image, data)}))
	must(t, s.Deliver(ctx, parent, "image-job", 0, data))
	child := request(Video, "film")
	child.Source = &ImageSource{ID: parent.ID, SHA256: hash(data)}
	b := start(t, s, child)
	worker := database(t, path)
	must(t, worker.CheckAccess(ctx, b))
	must(t, s.SetGrant(ctx, r.Org, r.Account, Image, false))
	expect(t, worker.CheckAccess(ctx, b), ErrAccess)
	must(t, s.SetGrant(ctx, r.Org, r.Account, Image, true))
	expect(t, worker.CheckAccess(ctx, b), ErrAccess)
	// An in-flight receipt is evidence, never a reason for a second submission.
	must(t, worker.RecordReceipt(ctx, b, "film-job", ""))
	must(t, worker.CheckAccess(ctx, b))
	_, stored, err := s.Read(ctx, r.Scope, parent.ID, 0)
	must(t, err)
	if string(stored) != string(data) {
		t.Fatal("local archive changed")
	}
}

func TestConcurrentClaimSource(t *testing.T) {
	for _, medium := range []Media{Image, Video} {
		t.Run(string(medium), func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			worker := database(t, path)
			base := request(Image, "two-images")
			b := start(t, s, base)
			a, z := []byte("red"), []byte("gold")
			must(t, s.RecordReceipt(ctx, b, "image-job", ""))
			must(t, s.Manifest(ctx, b, "image-job", []Original{original(Image, a), original(Image, z)}))
			must(t, s.Deliver(ctx, b, "image-job", 0, a))
			must(t, s.Deliver(ctx, b, "image-job", 1, z))
			independent := request(Video, "earlier")
			prior := start(t, s, independent)
			child := request(medium, "child")
			if medium == Image {
				child.Operation = "edit"
			}
			child.Source = &ImageSource{ID: b.ID, Slot: 1, SHA256: hash(z)}
			queued, err := s.Enqueue(ctx, child)
			must(t, err)
			reject := func(store *Store, r Request, want error) {
				t.Helper()
				c, body, err := store.ClaimSource(ctx, r)
				expect(t, err, want)
				if c.ID != "" || body != nil {
					t.Fatal("failed handoff exposed source")
				}
			}
			reject(s, independent, ErrInvalid)
			reject(s, child, ErrBusy)
			must(t, s.RecordReceipt(ctx, prior, "", "provider_rejected"))
			wrong := child
			wrong.Source = &ImageSource{ID: b.ID, Slot: 0, SHA256: hash(a)}
			reject(s, wrong, ErrConflict)
			type outcome struct {
				c    Call
				body []byte
				err  error
			}
			results := make(chan outcome, 2)
			ready := make(chan struct{})
			for _, store := range []*Store{s, worker} {
				go func() { <-ready; c, data, e := store.ClaimSource(ctx, child); results <- outcome{c, data, e} }()
			}
			close(ready)
			wins := 0
			for range 2 {
				result := <-results
				if result.err != nil {
					expect(t, result.err, ErrState)
					if result.c.ID != "" || result.body != nil {
						t.Fatal("second worker obtained source")
					}
					continue
				}
				if result.c.ID != queued.ID || result.c.State != Unknown || string(result.body) != "gold" {
					t.Fatal("incorrect handoff")
				}
				wins++
			}
			if wins != 1 {
				t.Fatal("expected a single successful claim")
			}
			must(t, s.Close())
			must(t, worker.Close())
			reopened := database(t, path)
			reject(reopened, child, ErrState)
			c, err := reopened.ByKey(ctx, child.Scope, child.Key)
			must(t, err)
			if c.State != Unknown || c.ID != queued.ID {
				t.Fatal("lost unresolved order")
			}
		})
	}
}
