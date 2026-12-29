// Read-only grant checks must not enumerate the user's works or resolve account IDs.
package core

import (
	"context"
	"database/sql"
	"errors"
)

func (s *Store) HasMediaGrant(ctx context.Context, sc Scope, media Media) (bool, error) {
	if !sc.valid() || !media.valid() {
		return false, ErrInvalid
	}
	var enabled bool
	err := s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM grants JOIN accounts USING(account) WHERE org=? AND media=? AND enabled=1)", sc.Org, media).Scan(&enabled)
	return enabled, err
}

// MediaGrantEpoch never grants access. Zero means there is no current grant
// for this account. A revoke/regrant during directory lookup changes the epoch.
func (s *Store) MediaGrantEpoch(ctx context.Context, sc Scope, account string, media Media) (int64, error) {
	if !sc.valid() || !valid(account) || !media.valid() {
		return 0, ErrInvalid
	}
	var value int64
	err := s.db.QueryRowContext(ctx, "SELECT epoch FROM grants JOIN accounts USING(account) WHERE org=? AND account=? AND media=? AND enabled=1", sc.Org, account, media).Scan(&value)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, nil
	}
	return value, err
}
