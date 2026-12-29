package main

import (
	"os"
	"path/filepath"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestHandoffDestinations(t *testing.T) {
	sc := core.Scope{Org: "org", User: "actor", Project: "project"}
	root := t.TempDir()
	path := filepath.Join(root, "missing.db")
	t.Setenv("MUSE_DB", path)
	t.Setenv("MUSE_DESKTOP", "")
	f, err := os.Create(filepath.Join(root, "ordinary"))
	if err != nil {
		t.Fatal(err)
	}
	if handoffAccount(t.Context(), sc, f) != core.ErrInvalid || handoffAccount(t.Context(), sc, nil) != core.ErrInvalid {
		t.Fatal("ordinary output accepted")
	}
	r, w, err := os.Pipe()
	if err != nil {
		t.Fatal(err)
	}
	defer r.Close()
	if handoffAccount(t.Context(), sc, w) == nil {
		t.Fatal("unverified handoff")
	}
	if n, _ := r.Read(make([]byte, 1)); n != 0 {
		t.Fatal("unexpected pipe data")
	}
	if _, err := os.Stat(path); !os.IsNotExist(err) {
		t.Fatal("ledger created")
	}
}
