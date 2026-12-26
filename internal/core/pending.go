package core

import "context"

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
