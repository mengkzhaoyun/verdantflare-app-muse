package core

import (
	"bytes"
	"context"
	"errors"
	"os"
	"path/filepath"
	"reflect"
	"sync"
	"testing"
)

func must(t *testing.T, e error) {
	t.Helper()
	if e != nil {
		t.Fatal(e)
	}
}
func expect(t *testing.T, e, want error) {
	t.Helper()
	if !errors.Is(e, want) {
		t.Fatalf("got %v want %v", e, want)
	}
}
func database(t *testing.T, path string) *Store {
	t.Helper()
	s, e := Open(t.Context(), path)
	must(t, e)
	t.Cleanup(func() { s.Close() })
	return s
}
func setup(t *testing.T) (*Store, string) {
	t.Helper()
	path := filepath.Join(t.TempDir(), "local #1", "ledger.db")
	s := database(t, path)
	for _, m := range []Media{Image, Video} {
		must(t, s.SetGrant(t.Context(), "org", "account", m, true))
	}
	return s, path
}
func request(m Media, key string) Request {
	return Request{Scope: Scope{"org", "project", "owner"}, Key: key, DomainTask: "task-" + key, Account: "account", Model: "fixture", Operation: "generate", Media: m, InputHash: hash([]byte("test prompt"))}
}
func bind(r Request, c Call) Binding { return c.Binding(r.Scope) }
func start(t *testing.T, s *Store, r Request) Binding {
	t.Helper()
	ctx := t.Context()
	a, e := s.Enqueue(ctx, r)
	must(t, e)
	b, e := s.Claim(ctx, r)
	must(t, e)
	if b.ID != a.ID || b.Accepted != nil || b.State != Unknown {
		t.Fatal(b)
	}
	return bind(r, b)
}
func original(m Media, p []byte) Original {
	mime := "image/webp"
	if m == Video {
		mime = "video/mp4"
	}
	return Original{mime, int64(len(p)), hash(p)}
}

func TestConcurrentClaimAcrossConnections(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	other := database(t, path)
	r := request(Image, "one")
	var wg sync.WaitGroup
	type outcome struct {
		id  string
		err error
	}
	race := func(fn func(*Store) (Call, error)) []outcome {
		ch := make(chan outcome, 20)
		start := make(chan struct{})
		for i := 0; i < cap(ch); i++ {
			wg.Add(1)
			go func(i int) {
				defer wg.Done()
				<-start
				c, e := fn([]*Store{s, other}[i%2])
				ch <- outcome{c.ID, e}
			}(i)
		}
		close(start)
		wg.Wait()
		close(ch)
		var list []outcome
		for o := range ch {
			list = append(list, o)
		}
		return list
	}
	orders := race(func(x *Store) (Call, error) { return x.Enqueue(ctx, r) })
	for _, o := range orders {
		must(t, o.err)
		if o.id == "" || o.id != orders[0].id {
			t.Fatal(o)
		}
	}
	wins := 0
	for _, o := range race(func(x *Store) (Call, error) { return x.Claim(ctx, r) }) {
		if o.err == nil {
			wins++
			if o.id != orders[0].id {
				t.Fatal(o)
			}
		} else {
			expect(t, o.err, ErrState)
		}
	}
	if wins != 1 {
		t.Fatal(wins)
	}
}
func TestUnknownSurvivesReopenAndSerializesMedia(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	img, vid := request(Image, "a"), request(Video, "b")
	_, e := s.Enqueue(ctx, img)
	must(t, e)
	_, e = s.Enqueue(ctx, vid)
	must(t, e)
	_, e = s.Claim(ctx, vid)
	expect(t, e, ErrBusy)
	b := start(t, s, img)
	must(t, s.Close())
	s = database(t, path)
	c, e := s.ByKey(ctx, img.Scope, img.Key)
	must(t, e)
	if c.ID != b.ID || c.State != Unknown || c.Accepted != nil {
		t.Fatal(c)
	}
	_, e = s.Claim(ctx, img)
	expect(t, e, ErrState)
	_, e = s.Claim(ctx, vid)
	expect(t, e, ErrBusy)
	expect(t, s.RecordReceipt(ctx, b, "", ""), ErrInvalid)
	must(t, s.RecordReceipt(ctx, b, "job-1", ""))
	must(t, s.RecordReceipt(ctx, b, "job-1", ""))
	expect(t, s.RecordReceipt(ctx, b, "job-2", ""), ErrConflict)
	_, e = s.Claim(ctx, vid)
	expect(t, e, ErrBusy)
	must(t, s.ProviderFailed(ctx, b, "job-1"))
	c, e = s.Get(ctx, b.Scope, b.ID)
	must(t, e)
	if c.State != Failed || c.Accepted == nil || !*c.Accepted {
		t.Fatal(c)
	}
	v := start(t, s, vid)
	must(t, s.RecordReceipt(ctx, v, "", "moderation"))
	c, e = s.Get(ctx, v.Scope, v.ID)
	must(t, e)
	if c.State != Failed || c.Accepted == nil || *c.Accepted || c.Reason != "moderation" {
		t.Fatal(c)
	}
}
func TestIsolationAndIdempotency(t *testing.T) {
	ctx := t.Context()
	s, _ := setup(t)
	r := request(Image, "same")
	b := start(t, s, r)
	for _, sc := range []Scope{{"other", "project", "owner"}, {"org", "other", "owner"}, {"org", "project", "other"}} {
		_, e := s.Get(ctx, sc, b.ID)
		expect(t, e, ErrMissing)
		_, e = s.ByKey(ctx, sc, r.Key)
		expect(t, e, ErrMissing)
		_, _, e = s.Read(ctx, sc, b.ID, 0)
		expect(t, e, ErrMissing)
		_, e = s.Missing(ctx, sc, b.ID)
		expect(t, e, ErrMissing)
	}
	bad := b
	bad.Account = "other"
	expect(t, s.RecordReceipt(ctx, bad, "job", ""), ErrAccess)
	bad = b
	bad.Media = Video
	expect(t, s.RecordReceipt(ctx, bad, "job", ""), ErrAccess)
	other := r
	other.InputHash = hash([]byte("changed"))
	_, e := s.Enqueue(ctx, other)
	expect(t, e, ErrConflict)
	_, e = s.Claim(ctx, other)
	expect(t, e, ErrConflict)
	other = r
	other.Key = "new"
	_, e = s.Enqueue(ctx, other)
	expect(t, e, ErrConflict)
	expect(t, s.SetGrant(ctx, "other", "account", Image, true), ErrAccess)
	expect(t, s.SetGrant(ctx, "org", "second", Image, true), ErrAccess)
	must(t, s.SetGrant(ctx, "other", "second", Image, true))
	other = r
	other.Org = "other"
	other.Account = "second"
	start(t, s, other)
}
func TestRevocationAndOriginalAccount(t *testing.T) {
	ctx := t.Context()
	s, _ := setup(t)
	r := request(Image, "active")
	b := start(t, s, r)
	waiting := request(Image, "waiting")
	q, e := s.Enqueue(ctx, waiting)
	must(t, e)
	must(t, s.SetGrant(ctx, "org", "account", Image, false))
	expect(t, s.CheckAccess(ctx, b), ErrAccess)
	_, e = s.Enqueue(ctx, request(Image, "blocked"))
	expect(t, e, ErrAccess)
	c, e := s.Enqueue(ctx, waiting)
	must(t, e)
	if c.State != Cancelled || c.ID != q.ID {
		t.Fatal(c)
	}
	v := request(Video, "vid")
	_, e = s.Enqueue(ctx, v)
	must(t, e)
	must(t, s.RecordReceipt(ctx, b, "old-job", ""))
	expect(t, s.ResumeBinding(ctx, b, "old-job"), ErrAccess)
	must(t, s.SetGrant(ctx, "org", "account", Image, true))
	expect(t, s.CheckAccess(ctx, b), ErrAccess)
	_, e = s.Claim(ctx, waiting)
	expect(t, e, ErrState)
	expect(t, s.ResumeBinding(ctx, b, "different"), ErrConflict)
	must(t, s.ResumeBinding(ctx, b, "old-job"))
	expect(t, s.CheckAccess(ctx, b), ErrAccess)
	resumed, err := s.Get(ctx, b.Scope, b.ID)
	must(t, err)
	b = resumed.Binding(r.Scope)
	must(t, s.CheckAccess(ctx, b))
	must(t, s.ProviderFailed(ctx, b, "old-job"))
	start(t, s, v)
}
func TestDuplicateUpstreamJob(t *testing.T) {
	ctx := t.Context()
	s, _ := setup(t)
	b := start(t, s, request(Video, "first"))
	must(t, s.RecordReceipt(ctx, b, "v", ""))
	must(t, s.ProviderFailed(ctx, b, "v"))
	next := start(t, s, request(Video, "second"))
	expect(t, s.RecordReceipt(ctx, next, "v", ""), ErrConflict)
	c, e := s.Get(ctx, next.Scope, next.ID)
	must(t, e)
	if c.State != Unknown || c.Job != "" || c.Accepted != nil {
		t.Fatal(c)
	}
}
func TestOriginalRecovery(t *testing.T) {
	ctx := t.Context()
	s, path := setup(t)
	r := request(Image, "original")
	b := start(t, s, r)
	a, z := []byte("first"), []byte("last")
	list := []Original{original(Image, a), original(Image, z)}
	must(t, s.RecordReceipt(ctx, b, "job", ""))
	expect(t, s.Manifest(ctx, b, "other", list), ErrConflict)
	expect(t, s.Manifest(ctx, b, "job", []Original{original(Video, z)}), ErrInvalid)
	must(t, s.Manifest(ctx, b, "job", list))
	must(t, s.Deliver(ctx, b, "job", 0, a))
	expect(t, s.Deliver(ctx, b, "job", 0, z), ErrConflict)
	expect(t, s.Deliver(ctx, b, "job", 1, a), ErrIntegrity)
	must(t, s.Close())
	s = database(t, path)
	must(t, s.Manifest(ctx, b, "job", list))
	expect(t, s.Manifest(ctx, b, "job", []Original{list[1], list[0]}), ErrConflict)
	expect(t, s.Deliver(ctx, b, "job", 1, z), ErrState)
	missing, e := s.Missing(ctx, b.Scope, b.ID)
	must(t, e)
	if !reflect.DeepEqual(missing, []int{1}) {
		t.Fatal(missing)
	}
	_, _, e = s.Read(ctx, b.Scope, b.ID, 1)
	expect(t, e, ErrMissing)
	expect(t, s.Restore(ctx, b, "other", 1, z), ErrConflict)
	expect(t, s.Restore(ctx, b, "job", 2, z), ErrMissing)
	must(t, s.Restore(ctx, b, "job", 1, z))
	must(t, s.Restore(ctx, b, "job", 1, z))
	c, e := s.Enqueue(ctx, r)
	must(t, e)
	if c.State != Succeeded || c.ID != b.ID {
		t.Fatal(c)
	}
	_, e = s.db.Exec("UPDATE outputs SET content=? WHERE slot=0", []byte("other"))
	must(t, e)
	_, _, e = s.Read(ctx, b.Scope, b.ID, 0)
	expect(t, e, ErrIntegrity)
	missing, e = s.Missing(ctx, b.Scope, b.ID)
	must(t, e)
	if !reflect.DeepEqual(missing, []int{0}) {
		t.Fatal(missing)
	}
	must(t, s.Restore(ctx, b, "job", 0, a))
	must(t, s.SetGrant(ctx, r.Org, r.Account, Image, false))
	expect(t, s.Restore(ctx, b, "job", 0, a), ErrAccess)
	for i, want := range [][]byte{a, z} {
		_, got, err := s.Read(ctx, b.Scope, b.ID, i)
		must(t, err)
		if !bytes.Equal(got, want) {
			t.Fatal(i)
		}
	}
}
func TestInvalidAndCancelled(t *testing.T) {
	s, _ := setup(t)
	for _, bad := range []string{"", "bad id", "../other", "https://test.invalid"} {
		r := request(Image, "key")
		r.Account = bad
		_, e := s.Enqueue(t.Context(), r)
		expect(t, e, ErrInvalid)
	}
	r := request(Image, "a")
	r.InputHash = "prompt text"
	_, e := s.Enqueue(t.Context(), r)
	expect(t, e, ErrInvalid)
	ctx, cancel := context.WithCancel(t.Context())
	cancel()
	_, e = s.Enqueue(ctx, request(Video, "cancel"))
	expect(t, e, context.Canceled)
}
func TestLocalOriginalRoundTrip(t *testing.T) {
	dir := os.Getenv("MUSE_LOCAL_FIXTURES")
	if dir == "" {
		t.Skip("local acceptance samples not supplied")
	}
	for _, f := range []struct {
		media     Media
		name, sha string
	}{
		{Image, "I3-lake.webp", "5954c8d7a51f6587eef2b35d115ef97b2c1068046851fd8e4af4a1149fcac23f"},
		{Video, "V2-lake.mp4", "f369738bc5df7c0bfd893b3f6f0347a2a72a58e95dabea5fee43044582049aab"},
	} {
		t.Run(string(f.media), func(t *testing.T) {
			data, e := os.ReadFile(filepath.Join(dir, f.name))
			must(t, e)
			if hash(data) != f.sha {
				t.Fatal("wrong fixture")
			}
			ctx := t.Context()
			s, path := setup(t)
			r := request(f.media, "sample")
			b := start(t, s, r)
			must(t, s.RecordReceipt(ctx, b, "fixture-job", ""))
			must(t, s.Manifest(ctx, b, "fixture-job", []Original{original(f.media, data)}))
			must(t, s.CollectionFailed(ctx, b, "fixture-job"))
			must(t, s.Close())
			s = database(t, path)
			must(t, s.Restore(ctx, b, "fixture-job", 0, data))
			must(t, s.Close())
			s = database(t, path)
			_, out, e := s.Read(ctx, b.Scope, b.ID, 0)
			must(t, e)
			if !bytes.Equal(data, out) {
				t.Fatal("bytes changed")
			}
		})
	}
}
