package core

import (
	"context"
	"database/sql"
	"encoding/json"
)

// desktopAccount derives the same opaque key for image and video. Only the
// host controller knows the proof, never an MCP caller or Studio client.
func desktopAccount(sc Scope, proof string) (string, error) {
	if !sc.valid() || !digest.MatchString(proof) {
		return "", ErrInvalid
	}
	encoded, _ := json.Marshal([]string{"muse-orders-v1", sc.Org, sc.User, sc.Project, proof})
	return "muse_" + hash(encoded), nil
}

// BindDesktopAccount links one verified owner to the shared serial queue.
// It never creates grants or updates an existing mapping, even on re-login.
func (s *Store) BindDesktopAccount(ctx context.Context, sc Scope, proof string) error {
	account, err := desktopAccount(sc, proof)
	if err != nil {
		return err
	}
	return s.write(ctx, func(tx *sql.Tx) error {
		if _, err := tx.ExecContext(ctx, "INSERT INTO accounts(org,account) VALUES(?,?) ON CONFLICT DO NOTHING", sc.Org, account); err != nil {
			return err
		}
		var match bool
		if err := tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM accounts WHERE org=? AND account=?)", sc.Org, account).Scan(&match); err != nil {
			return err
		}
		if !match {
			return ErrAccess
		}
		return nil
	})
}

// CheckDesktopAccount never creates a missing binding on a status poll.
func (s *Store) CheckDesktopAccount(ctx context.Context, sc Scope, proof string) error {
	account, err := desktopAccount(sc, proof)
	if err != nil {
		return err
	}
	var match bool
	if err := s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM accounts WHERE org=? AND account=?)", sc.Org, account).Scan(&match); err != nil {
		return err
	}
	if !match {
		return ErrAccess
	}
	return nil
}
