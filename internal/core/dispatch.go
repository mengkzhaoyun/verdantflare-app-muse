package core

import (
	"context"
	"database/sql"
	"errors"
)

// Dispatch hands off a freshly claimed order exactly once. The callback runs
// outside SQLite. An error after handoff is never proof of non-acceptance.
func (s *Store) Dispatch(ctx context.Context, r Request, data []byte, refs []ReferenceData,
	send func(context.Context, Binding, []byte, []ReferenceData) error) error {
	if send == nil || (r.Import == nil && (len(data) != 0 || len(refs) != 0)) ||
		(r.Operation != "generate" && !(r.Media == Image && r.Operation == "edit" && (r.Import != nil || r.Source != nil))) {
		return ErrInvalid
	}
	c, source, err := s.claim(ctx, r, data, refs)
	if err != nil {
		return err
	}
	if r.Source != nil {
		data = source
	}
	b := c.Binding(r.Scope)
	revoked := false
	// Only this stack frame knows the owner of the successful claim has
	// not called send. Never expose this transition to a recovering worker.
	err = s.change(ctx, b, func(tx *sql.Tx, current Call) error {
		if current.State != Unknown || current.Accepted != nil || current.Job != "" {
			return ErrState
		}
		err := checkAccess(ctx, tx, b, current)
		if !errors.Is(err, ErrAccess) {
			return err
		}
		revoked = true
		_, err = tx.ExecContext(ctx, "UPDATE calls SET state=?,accepted=0,reason='revoked' WHERE id=?", Cancelled, b.ID)
		return err
	})
	if err != nil {
		return err
	}
	if revoked {
		return ErrAccess
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	return send(ctx, b, data, refs)
}
