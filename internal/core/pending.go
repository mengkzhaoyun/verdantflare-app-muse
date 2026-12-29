package core

import (
	"context"
	"database/sql"
	"errors"
)

// Intent lets the host retrieve its original request by domain task after
// restart without persisting any prompts or signed media addresses here.
type Intent struct {
	ID, Key, DomainTask, Account, Job string
	Media                             Media
	State                             State
}

// Pending enumerates only this principal's nonterminal and repairable orders.
// It grants no authority to submit; only Claim can hand off a queued request.
func (s *Store) Pending(ctx context.Context, sc Scope) ([]Intent, error) {
	if !sc.valid() {
		return nil, ErrInvalid
	}
	rows, err := s.db.QueryContext(ctx, `SELECT id,idem,task,account,job,media,state FROM calls
 WHERE org=? AND project=? AND actor=? AND state IN ('queued','acceptance_unknown','running','collecting','collection_failed') ORDER BY seq`, sc.Org, sc.Project, sc.User)
	if err != nil {
		return nil, err
	}
	defer rows.Close()
	var out []Intent
	for rows.Next() {
		var v Intent
		if err = rows.Scan(&v.ID, &v.Key, &v.DomainTask, &v.Account, &v.Job, &v.Media, &v.State); err != nil {
			return nil, err
		}
		out = append(out, v)
	}
	return out, rows.Err()
}

// RecoverRequest reconstructs a domain request with its immutable local
// binding. It never consults the latest project revision or grants admission.
// Claim still checks permissions and the original bytes before handoff.
func (s *Store) RecoverRequest(ctx context.Context, r Request) (Request, error) {
	if err := r.check(); err != nil {
		return Request{}, err
	}
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	if err != nil {
		return Request{}, err
	}
	var source ImageSource
	err = s.db.QueryRowContext(ctx, `SELECT parent,slot,sha FROM image_sources WHERE child=?`, c.ID).Scan(&source.ID, &source.Slot, &source.SHA256)
	switch {
	case err == nil:
		if r.Source != nil && *r.Source != source {
			return Request{}, ErrConflict
		}
		r.Source = &source
	case !errors.Is(err, sql.ErrNoRows):
		return Request{}, err
	}
	var pin ProjectInput
	err = s.db.QueryRowContext(ctx, "SELECT revision,artifact,sha FROM project_inputs WHERE child=?", c.ID).Scan(&pin.Revision, &pin.Artifact, &pin.SHA256)
	switch {
	case err == nil:
		rows, e := s.db.QueryContext(ctx, "SELECT position,artifact,sha FROM project_references WHERE child=? ORDER BY position", c.ID)
		if e != nil {
			return Request{}, e
		}
		defer rows.Close()
		for rows.Next() {
			var pos int
			var ref Reference
			if e = rows.Scan(&pos, &ref.Artifact, &ref.SHA256); e != nil {
				return Request{}, e
			}
			if pos != len(pin.References) {
				return Request{}, ErrIntegrity
			}
			pin.References = append(pin.References, ref)
		}
		if e = rows.Err(); e != nil {
			return Request{}, e
		}
		if r.Import != nil && !r.Import.matches(pin) {
			return Request{}, ErrConflict
		}
		r.Import = &pin
	case !errors.Is(err, sql.ErrNoRows):
		return Request{}, err
	}
	if !c.Matches(r) {
		return Request{}, ErrConflict
	}
	return r, nil
}

// TextRecoveryIntent resolves only an accepted or pending text order with an independent
// receipt. The management request never supplies task, account, media or key.
func (s *Store) TextRecoveryIntent(ctx context.Context, sc Scope, id string) (Intent, error) {
	return s.recoveryIntent(ctx, sc, id, false, false)
}

func (s *Store) FrameRecoveryIntent(ctx context.Context, sc Scope, id string) (Intent, error) {
	return s.recoveryIntent(ctx, sc, id, true, false)
}

// ProjectImageRecoveryIntent never selects a plain text order or a Video input.
func (s *Store) ProjectImageRecoveryIntent(ctx context.Context, sc Scope, id string) (Intent, error) {
	return s.recoveryIntent(ctx, sc, id, false, true)
}

func (s *Store) recoveryIntent(ctx context.Context, sc Scope, id string, frame, project bool) (Intent, error) {
	c, err := s.Get(ctx, sc, id)
	if err != nil {
		return Intent{}, err
	}
	pending := c.State == Unknown && c.Reason == "submission_unknown" && c.Accepted == nil && c.Job == ""
	if !pending && (c.Accepted == nil || !*c.Accepted || c.Job == "" || (c.State != Running && c.State != Collecting && c.State != Incomplete && c.State != Succeeded)) {
		return Intent{}, ErrState
	}
	if err = s.CheckAccess(ctx, c.Binding(sc)); err != nil {
		return Intent{}, err
	}
	if (frame && c.Media != Video) || (project && c.Media != Image) {
		return Intent{}, ErrMissing
	}
	var task string
	err = s.db.QueryRowContext(ctx, `SELECT task FROM calls WHERE id=? AND org=? AND actor=? AND project=?
 AND EXISTS(SELECT 1 FROM website_receipts WHERE call_id=calls.id AND (? OR job_hash=?))
 AND EXISTS(SELECT 1 FROM image_sources WHERE child=calls.id)=?
 AND EXISTS(SELECT 1 FROM project_inputs WHERE child=calls.id)=?`, id, sc.Org, sc.User, sc.Project, pending, hash([]byte(c.Job)), frame, project).Scan(&task)
	if errors.Is(err, sql.ErrNoRows) {
		return Intent{}, ErrMissing
	}
	if err != nil {
		return Intent{}, err
	}
	return Intent{ID: c.ID, Key: c.Key, DomainTask: task, Account: c.Account, Job: c.Job, Media: c.Media, State: c.State}, nil
}
