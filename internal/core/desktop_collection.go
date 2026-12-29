package core

import (
	"context"
	"database/sql"
)

// DesktopEvidence is transient. Both browser reads must independently observe
// the owner and the complete trace that the sender pinned at acceptance.
type DesktopEvidence struct {
	Proof string
	Trace WebsiteTrace
}

// DesktopReader cannot submit. Implementations must validate the original
// media and its association with the selected output, never a thumbnail.
type DesktopReader interface {
	InspectOriginals(context.Context, WebsiteJob) (DesktopEvidence, WebsiteReceipt, error)
	ReadOriginal(context.Context, WebsiteJob, int) (DesktopEvidence, int, []byte, error)
}

type desktopCollection struct {
	store   *Store
	binding Binding
	reader  DesktopReader
}

func (d desktopCollection) verify(ctx context.Context, job WebsiteJob, seen DesktopEvidence) error {
	b := d.binding
	if err := d.store.VerifyDesktopOwner(ctx, b.Scope, b.Account, seen.Proof); err != nil {
		return err
	}
	return d.verifyTrace(ctx, job, seen.Trace)
}

func (d desktopCollection) verifyTrace(ctx context.Context, job WebsiteJob, trace WebsiteTrace) error {
	b := d.binding
	if !trace.valid(b.Media) || trace.Job != job.Job {
		return ErrConflict
	}
	return d.store.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if err := checkAccess(ctx, tx, b, c); err != nil {
			return err
		}
		if c.Accepted == nil || !*c.Accepted || c.Job != job.Job {
			return ErrState
		}
		return matchReceipt(ctx, tx, c, c.Job, &trace)
	})
}

func (d desktopCollection) Lookup(ctx context.Context, job WebsiteJob) (WebsiteReceipt, error) {
	seen, receipt, err := d.reader.InspectOriginals(ctx, job)
	if err == nil {
		err = d.verify(ctx, job, seen)
	}
	if err != nil {
		return WebsiteReceipt{}, err
	}
	return receipt, nil
}

func (d desktopCollection) Fetch(ctx context.Context, job WebsiteJob, slot int) (WebsiteJob, int, []byte, error) {
	seen, index, data, err := d.reader.ReadOriginal(ctx, job, slot)
	if err == nil {
		err = d.verify(ctx, job, seen)
	}
	if err != nil {
		return WebsiteJob{}, 0, nil, err
	}
	return job, index, data, nil
}

// CollectDesktop uses the original immutable source binding even if the
// project's current frame changed. Do not open a browser for unpinned calls.
func (s *Store) CollectDesktop(ctx context.Context, r Request, reader DesktopReader) error {
	if reader == nil {
		return ErrInvalid
	}
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	if err != nil {
		return err
	}
	if c.Account != r.Account || c.Media != r.Media {
		return ErrAccess
	}
	b := c.Binding(r.Scope)
	if err = s.change(ctx, b, func(tx *sql.Tx, current Call) error {
		if err := checkAccess(ctx, tx, b, current); err != nil {
			return err
		}
		if current.Accepted == nil || !*current.Accepted || !validWebsiteJob(current.Media, current.Job) {
			return ErrState
		}
		var pinned bool
		if err := tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1 FROM website_receipts WHERE call_id=? AND job_hash=?)", current.ID, hash([]byte(current.Job))).Scan(&pinned); err != nil {
			return err
		}
		if !pinned {
			return ErrMissing
		}
		return nil
	}); err != nil {
		return err
	}
	return s.RecoverOriginals(ctx, r, desktopCollection{s, b, reader})
}
