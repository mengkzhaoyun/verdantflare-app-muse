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
