package core

import (
	"context"
	"database/sql"
	"errors"
	"time"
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
	return s.dispatchClaimed(ctx, c.Binding(r.Scope), data, refs, send)
}

// Only Dispatch may pass its own freshly claimed order here.
func (s *Store) dispatchClaimed(ctx context.Context, b Binding, data []byte, refs []ReferenceData,
	send func(context.Context, Binding, []byte, []ReferenceData) error) error {
	revoked := false
	// Only this stack frame knows the owner of the successful claim has
	// not called send. Never expose this transition to a recovering worker.
	err := s.change(ctx, b, func(tx *sql.Tx, current Call) error {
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
	if err == nil && revoked {
		return ErrAccess
	}
	if stopped := ctx.Err(); stopped != nil {
		// The cancellation can interrupt the access transaction itself.
		// Only this pre-send path can prove no provider action was attempted.
		save, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		restore := s.change(save, b, func(tx *sql.Tx, current Call) error {
			if current.State != Unknown || current.Accepted != nil || current.Job != "" || current.Reason != "submission_unknown" {
				return ErrState
			}
			access := checkAccess(save, tx, b, current)
			if errors.Is(access, ErrAccess) {
				_, e := tx.ExecContext(save, "UPDATE calls SET state=?,accepted=0,reason='revoked' WHERE id=?", Cancelled, b.ID)
				return e
			}
			if access != nil {
				return access
			}
			_, e := tx.ExecContext(save, "UPDATE calls SET state=?,reason='' WHERE id=?", Queued, b.ID)
			return e
		})
		if restore != nil {
			return restore
		}
		return stopped
	}
	if err != nil {
		return err
	}
	return send(ctx, b, data, refs)
}
