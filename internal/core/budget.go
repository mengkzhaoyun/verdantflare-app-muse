// Read-only grant checks must not enumerate the user's works or resolve account IDs.
package core

import "context"

func (s *Store) HasMediaGrant(ctx context.Context, sc Scope, media Media) (bool, error) {
	if !sc.valid() || !media.valid() {
		return false, ErrInvalid
	}
	var enabled bool
	err := s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM grants JOIN accounts USING(account) WHERE org=? AND media=? AND enabled=1)", sc.Org, media).Scan(&enabled)
	return enabled, err
}
