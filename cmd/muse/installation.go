package main

import (
	"context"
	"os"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/workbench"
)

// Only a dedicated inherited pipe may receive the opaque identifier. Never
// fall back to stdout, stderr, a terminal or a configuration file.
func handoffAccount(ctx context.Context, sc core.Scope, out *os.File) error {
	if out == nil {
		return core.ErrInvalid
	}
	defer out.Close()
	info, err := out.Stat()
	if err != nil || info.Mode()&os.ModeNamedPipe == 0 {
		return core.ErrInvalid
	}
	for _, stream := range []*os.File{os.Stdin, os.Stdout, os.Stderr} {
		if other, e := stream.Stat(); e == nil && os.SameFile(info, other) {
			return core.ErrInvalid
		}
	}
	db, err := core.OpenBindingReader(os.Getenv("MUSE_DB"))
	if err != nil {
		return err
	}
	defer db.Close()
	account, err := workbench.InstallationAccount(ctx, db, sc, os.Getenv("MUSE_ACCOUNT"))
	if err != nil {
		return err
	}
	_, err = out.WriteString(account + "\n")
	return err
}
