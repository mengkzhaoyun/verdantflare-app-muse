package core

import (
	"context"
	"database/sql"
	"errors"
)

// Work exposes only the fields required by the local, read-only UI.
type Work struct {
	Source *ImageSource `json:"source,omitempty"`
	ID     string       `json:"id"`
	Task   string       `json:"task"`
	Media  Media        `json:"media"`
	State  State        `json:"state"`
	Slot   *int         `json:"slot"`
}
type Catalog struct {
	Works   []Work  `json:"works"`
	Enabled []Media `json:"enabled"`
}

const visibleCalls = ` FROM calls c JOIN grants g ON c.account=g.account AND c.media=g.media AND c.epoch=g.epoch AND g.enabled=1
 JOIN accounts a ON a.org=c.org AND a.account=c.account `

// CheckVisible applies the same account and grant epoch as the workbench,
// including for calls with no outputs yet.
func (s *Store) CheckVisible(ctx context.Context, sc Scope, id string, media Media) error {
	if !sc.valid() || !valid(id) || !media.valid() {
		return ErrInvalid
	}
	var found int
	err := s.db.QueryRowContext(ctx, "SELECT 1"+visibleCalls+" WHERE c.org=? AND c.project=? AND c.actor=? AND c.id=? AND c.media=?", sc.Org, sc.Project, sc.User, id, media).Scan(&found)
	if errors.Is(err, sql.ErrNoRows) {
		return ErrMissing
	}
	return err
}

// Ready checks ledger access without loading every visible work on each probe.
func (s *Store) Ready(ctx context.Context) error {
	var n int
	return s.db.QueryRowContext(ctx, "SELECT EXISTS(SELECT 1"+visibleCalls+" LIMIT 1)").Scan(&n)
}

func (s *Store) Catalog(ctx context.Context, sc Scope) (Catalog, error) {
	result := Catalog{Works: []Work{}, Enabled: []Media{}}
	if !sc.valid() {
		return result, ErrInvalid
	}
	// An epoch change must not split the grant list and its visible works.
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return result, err
	}
	defer tx.Rollback()
	grants, err := tx.QueryContext(ctx, "SELECT media FROM grants JOIN accounts USING(account) WHERE org=? AND enabled=1 ORDER BY media", sc.Org)
	if err != nil {
		return result, err
	}
	defer grants.Close()
	for grants.Next() {
		var m Media
		if err = grants.Scan(&m); err != nil {
			return result, err
		}
		result.Enabled = append(result.Enabled, m)
	}
	if err = grants.Err(); err != nil {
		return result, err
	}
	rows, err := tx.QueryContext(ctx, `SELECT c.id,c.task,c.media,c.state,o.slot,src.parent,src.slot,src.sha`+visibleCalls+`
 LEFT JOIN (
   SELECT i.child,i.parent,i.slot,i.sha,p.org,p.project,p.actor,p.account
   FROM image_sources i
   JOIN calls p ON p.id=i.parent AND p.media='image' AND p.state='succeeded'
   JOIN grants pg ON pg.account=p.account AND pg.media=p.media AND pg.enabled=1 AND pg.epoch=p.epoch
   JOIN outputs po ON po.call_id=p.id AND po.slot=i.slot AND po.sha=i.sha AND po.content IS NOT NULL
 ) src ON src.child=c.id AND src.org=c.org AND src.actor=c.actor AND src.project=c.project AND src.account=c.account
 LEFT JOIN outputs o ON o.call_id=c.id AND o.content IS NOT NULL AND c.state IN ('succeeded','collection_failed')
 WHERE c.org=? AND c.project=? AND c.actor=? ORDER BY c.seq DESC,o.slot`, sc.Org, sc.Project, sc.User)
	if err != nil {
		return result, err
	}
	defer rows.Close()
	for rows.Next() {
		var w Work
		var parent, sha sql.NullString
		var slot sql.NullInt64
		if err = rows.Scan(&w.ID, &w.Task, &w.Media, &w.State, &w.Slot, &parent, &slot, &sha); err != nil {
			return result, err
		}
		if parent.Valid && slot.Valid && sha.Valid {
			w.Source = &ImageSource{ID: parent.String, Slot: int(slot.Int64), SHA256: sha.String}
		}
		result.Works = append(result.Works, w)
	}
	return result, rows.Err()
}

// Check the active grant and original in the same transaction, including for range requests.
func (s *Store) WorkOriginal(ctx context.Context, sc Scope, id string, slot int) (Original, []byte, error) {
	if !sc.valid() || !valid(id) || slot < 0 {
		return Original{}, nil, ErrInvalid
	}
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return Original{}, nil, err
	}
	defer tx.Rollback()
	var media Media
	err = tx.QueryRowContext(ctx, "SELECT c.media"+visibleCalls+` WHERE c.org=? AND c.project=? AND c.actor=? AND c.id=? AND c.state IN ('succeeded','collection_failed')`, sc.Org, sc.Project, sc.User, id).Scan(&media)
	if errors.Is(err, sql.ErrNoRows) {
		return Original{}, nil, ErrMissing
	}
	if err != nil {
		return Original{}, nil, err
	}
	meta, data, err := readSlot(ctx, tx, sc, id, slot)
	if err != nil {
		return Original{}, nil, err
	}
	if !meta.valid(media) || !meta.matches(data) {
		return Original{}, nil, ErrIntegrity
	}
	return meta, data, nil
}
