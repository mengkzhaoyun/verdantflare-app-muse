package core

import (
	"path/filepath"
	"strings"
	"testing"
)

func TestDesktopAccountSharedQueue(t *testing.T) {
	ctx := t.Context()
	path := filepath.Join(t.TempDir(), "orders.db")
	db, err := Open(ctx, path)
	if err != nil {
		t.Fatal(err)
	}
	defer func() {
		if db != nil {
			db.Close()
		}
	}()
	sc := Scope{Org: "org", User: "user", Project: "project"}
	proof := strings.Repeat("b", 64)
	key, err := desktopAccount(sc, proof)
	if err != nil || strings.Contains(key, proof) {
		t.Fatal("invalid opaque key")
	}
	if db.CheckDesktopAccount(ctx, sc, proof) != ErrAccess {
		t.Fatal("status created binding")
	}
	if db.BindDesktopAccount(ctx, sc, "bad") != ErrInvalid {
		t.Fatal("malformed proof")
	}
	if err = db.BindDesktopAccount(ctx, sc, proof); err != nil {
		t.Fatal(err)
	}
	for _, other := range []Scope{{Org: "org", User: "other", Project: "project"}, {Org: "org", User: "user", Project: "other"}} {
		if db.BindDesktopAccount(ctx, other, proof) != ErrAccess {
			t.Fatal("cross-scope binding")
		}
	}
	if db.BindDesktopAccount(ctx, sc, strings.Repeat("a", 64)) != ErrAccess {
		t.Fatal("owner replaced")
	}
	req := func(media Media, id string) Request {
		return Request{Scope: sc, Media: media, Account: key, Model: "muse-" + string(media) + "-2", Operation: "generate", Key: id, DomainTask: id, InputHash: hash([]byte(id))}
	}
	image, video := req(Image, "image1"), req(Video, "video1")
	for _, r := range []Request{image, video} {
		if _, err = db.Enqueue(ctx, r); err != ErrAccess {
			t.Fatal("login granted permission", err)
		}
		if err = db.SetGrant(ctx, sc.Org, key, r.Media, true); err != nil {
			t.Fatal(err)
		}
		if _, err = db.Enqueue(ctx, r); err != nil {
			t.Fatal(err)
		}
	}
	if _, err = db.Claim(ctx, video); err != ErrBusy {
		t.Fatal("video bypassed image", err)
	}
	if err = db.SetGrant(ctx, sc.Org, key, Image, false); err != nil {
		t.Fatal(err)
	}
	if err = db.Close(); err != nil {
		t.Fatal(err)
	}
	db, err = Open(ctx, path)
	if err != nil {
		t.Fatal(err)
	}
	if err = db.BindDesktopAccount(ctx, sc, proof); err != nil {
		t.Fatal(err)
	}
	if _, err = db.Enqueue(ctx, req(Image, "image2")); err != ErrAccess {
		t.Fatal("revoked grant restored", err)
	}
	if _, err = db.Claim(ctx, video); err != nil {
		t.Fatal("video grant lost", err)
	}
}

func TestDesktopCallAuthorization(t *testing.T) {
	ctx := t.Context()
	s := database(t, filepath.Join(t.TempDir(), "orders.db"))
	r := request(Image, "single")
	proof := strings.Repeat("c", 64)
	key, err := desktopAccount(r.Scope, proof)
	must(t, err)
	r.Account = key
	must(t, s.BindDesktopAccount(ctx, r.Scope, proof))
	must(t, s.SetGrant(ctx, r.Org, key, Image, true))
	c, err := s.Enqueue(ctx, r)
	must(t, err)
	must(t, s.CheckDesktopCall(ctx, r, c.ID, proof, Queued))
	expect(t, s.CheckDesktopCall(ctx, r, c.ID, proof, Unknown), ErrState)
	expect(t, s.CheckDesktopCall(ctx, r, c.ID, proof, Running), ErrInvalid)
	expect(t, s.CheckDesktopCall(ctx, r, "another", proof, Queued), ErrConflict)
	expect(t, s.CheckDesktopCall(ctx, r, c.ID, strings.Repeat("d", 64), Queued), ErrAccess)
	other := r
	other.Media = Video
	expect(t, s.CheckDesktopCall(ctx, other, c.ID, proof, Queued), ErrConflict)
	other = r
	other.User = "other"
	expect(t, s.CheckDesktopCall(ctx, other, c.ID, proof, Queued), ErrAccess)
	_, err = s.Claim(ctx, r)
	must(t, err)
	expect(t, s.CheckDesktopCall(ctx, r, c.ID, proof, Queued), ErrState)
	must(t, s.CheckDesktopCall(ctx, r, c.ID, proof, Unknown))
	must(t, s.SetGrant(ctx, r.Org, key, Image, false))
	expect(t, s.CheckDesktopCall(ctx, r, c.ID, proof, Unknown), ErrAccess)
}
