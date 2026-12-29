package core

import (
	"context"
	"database/sql"
	"encoding/json"
	"net/url"
	"path/filepath"
	"strings"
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
	_, err := s.BoundDesktopAccount(ctx, sc, proof)
	return err
}

// OpenBindingReader never creates a ledger or runs schema migrations.
func OpenBindingReader(path string) (*Store, error) {
	if !filepath.IsAbs(path) {
		return nil, ErrInvalid
	}
	p := filepath.ToSlash(path)
	if !strings.HasPrefix(p, "/") {
		p = "/" + p
	}
	u := url.URL{Scheme: "file", Path: p, RawQuery: "mode=ro&_pragma=busy_timeout(2000)"}
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		return nil, err
	}
	return &Store{db}, nil
}

// BoundDesktopAccount returns only an existing owner derived from the verified
// session. Never resolve an installation by organization alone.
func (s *Store) BoundDesktopAccount(ctx context.Context, sc Scope, proof string) (string, error) {
	account, err := desktopAccount(sc, proof)
	if err != nil {
		return "", err
	}
	var match bool
	if err := s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM accounts WHERE org=? AND account=?)", sc.Org, account).Scan(&match); err != nil {
		return "", err
	}
	if !match {
		return "", ErrAccess
	}
	return account, nil
}

// VerifyDesktopOwner links the installation queue to the already bound owner.
// No email, proof or account lookup is exposed through the order API.
func (s *Store) VerifyDesktopOwner(ctx context.Context, sc Scope, account, proof string) error {
	key, err := desktopAccount(sc, proof)
	if err != nil || key != account {
		return ErrAccess
	}
	return s.CheckDesktopAccount(ctx, sc, proof)
}

// CheckDesktopCall is the private browser's read-only authorization check.
// Inspect requires a queued call. During submission the ledger must already
// hold the exact claim. A login proof alone can never create a media grant.
func (s *Store) CheckDesktopCall(ctx context.Context, r Request, callID, proof string, phase State) error {
	if phase != Queued && phase != Unknown {
		return ErrInvalid
	}
	account, err := desktopAccount(r.Scope, proof)
	if err != nil || account != r.Account {
		return ErrAccess
	}
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	if err != nil {
		return err
	}
	if c.ID != callID || c.Account != account || !c.Matches(r) {
		return ErrConflict
	}
	if c.State != phase || c.Accepted != nil || c.Job != "" || (phase == Unknown && c.Reason != "submission_unknown") {
		return ErrState
	}
	return s.CheckAccess(ctx, c.Binding(r.Scope))
}
