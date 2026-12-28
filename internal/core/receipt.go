package core

import (
	"context"
	"database/sql"
)

// Binding identifies an already verified account and local order, never a
// title, the last item in a conversation, or a temporary download URL.
type Binding struct {
	Scope
	ID, Account string
	Media       Media
	epoch       int64
}

// Binding snapshots the grant used by this order. The host captures it before
// starting work and retains it through asynchronous callbacks.
func (c Call) Binding(sc Scope) Binding {
	return Binding{Scope: sc, ID: c.ID, Account: c.Account, Media: c.Media, epoch: c.epoch}
}

func (s *Store) change(ctx context.Context, b Binding, fn func(*sql.Tx, Call) error) error {
	return s.write(ctx, func(tx *sql.Tx) error {
		c, err := lookup(ctx, tx, b.Scope, "id", b.ID)
		if err != nil {
			return err
		}
		if c.Account != b.Account || c.Media != b.Media || c.epoch != b.epoch {
			return ErrAccess
		}
		return fn(tx, c)
	})
}

// RecordReceipt records local evidence even when revocation raced the reply.
// No receipt means Unknown; callers must never interpret a timeout as rejection.
func (s *Store) RecordReceipt(ctx context.Context, b Binding, job, rejection string) error {
	return s.recordReceipt(ctx, b, job, rejection, nil)
}

// ReconcileReceipt handles delayed read-only recovery, not an in-flight reply.
// Check the original grant in the same transaction as the receipt update.
func (s *Store) ReconcileReceipt(ctx context.Context, b Binding, w WebsiteTrace) error {
	if !w.valid(b.Media) {
		return ErrConflict
	}
	return s.recordReceipt(ctx, b, w.Job, "", &w)
}

func (s *Store) recordReceipt(ctx context.Context, b Binding, job, rejection string, recovery *WebsiteTrace) error {
	if (job == "") == (rejection == "") {
		return ErrInvalid
	}
	if job != "" && !valid(job) {
		return ErrInvalid
	}
	switch rejection {
	case "", "provider_rejected", "moderation", "rate_limited", "authorization_required", "entitlement_exhausted":
	default:
		return ErrInvalid
	}
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if recovery != nil {
			if err := checkAccess(ctx, tx, b, c); err != nil {
				return err
			}
		}
		if err := matchReceipt(ctx, tx, c, job, recovery); err != nil {
			return err
		}
		if c.State != Unknown {
			if job != "" && job == c.Job {
				return nil
			}
			if rejection != "" && c.State == Failed && c.Job == "" && c.Reason == rejection {
				return nil
			}
			return ErrConflict
		}
		return commitReceipt(ctx, tx, c, job, rejection)
	})
}

func commitReceipt(ctx context.Context, tx *sql.Tx, c Call, job, rejection string) error {
	state := Failed
	if job != "" {
		state = Running
	}
	res, err := tx.ExecContext(ctx, "UPDATE OR IGNORE calls SET state=?,job=?,accepted=?,reason=?,epoch=? WHERE id=?", state, job, job != "", rejection, c.epoch, c.ID)
	if err != nil {
		return err
	}
	n, err := res.RowsAffected()
	if err != nil {
		return err
	}
	if n != 1 {
		return ErrConflict
	}
	return nil
}

// ResumeBinding requires the host to reverify the original principal and job
// after reauthorization. It cannot requeue or submit a call. On a grant
// change the host must use Get and Call.Binding to issue a new snapshot.
func (s *Store) ResumeBinding(ctx context.Context, b Binding, job string) error {
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if !valid(job) || job != c.Job {
			return ErrConflict
		}
		if c.State != Running && c.State != Collecting && c.State != Incomplete && c.State != Succeeded {
			return ErrState
		}
		v, err := epoch(tx, b.Org, b.Account, b.Media)
		if err != nil {
			return err
		}
		_, err = tx.Exec("UPDATE calls SET epoch=? WHERE id=?", v, b.ID)
		return err
	})
}

// CheckAccess must be called before any provider operation. Local reads of
// already stored artifacts use project permissions independently.
func (s *Store) CheckAccess(ctx context.Context, b Binding) error {
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		return checkAccess(ctx, tx, b, c)
	})
}

func checkAccess(ctx context.Context, tx *sql.Tx, b Binding, c Call) error {
	if err := authorized(tx, b.Scope, c); err != nil || c.State != Unknown {
		return err
	}
	// The video grant alone cannot authorize sending an image after revocation.
	// Once accepted, polling the existing film no longer sends its source.
	var stale bool
	err := tx.QueryRowContext(ctx, `SELECT EXISTS(
    SELECT 1 FROM image_sources i WHERE i.child=? AND NOT EXISTS (
     SELECT 1 FROM calls p JOIN grants g ON g.account=p.account AND g.media=p.media
     WHERE p.id=i.parent AND p.org=? AND p.project=? AND p.actor=? AND p.account=?
      AND p.media='image' AND p.state='succeeded' AND g.enabled=1 AND g.epoch=p.epoch))`,
		c.ID, b.Org, b.Project, b.User, b.Account).Scan(&stale)
	if err != nil {
		return err
	}
	if stale {
		return ErrAccess
	}
	return nil
}

func (s *Store) ProviderFailed(ctx context.Context, b Binding, job string) error {
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if err := authorized(tx, b.Scope, c); err != nil {
			return err
		}
		if job == "" || job != c.Job {
			return ErrConflict
		}
		if c.State == Failed && c.Reason == "provider_failed" {
			return nil
		}
		if c.State != Running {
			return ErrState
		}
		_, err := tx.Exec("UPDATE calls SET state=?,reason='provider_failed' WHERE id=?", Failed, c.ID)
		return err
	})
}
