package core

import (
	"context"
	"database/sql"
	"errors"
)

// Original is the immutable expected content of one zero-based output slot.
// A trusted adapter validates format and decodability before delivery.
type Original struct {
	MIME   string
	Size   int64
	SHA256 string
}

func (o Original) valid(m Media) bool {
	if o.Size <= 0 || !digest.MatchString(o.SHA256) {
		return false
	}
	switch m {
	case Image:
		return o.MIME == "image/png" || o.MIME == "image/webp" || o.MIME == "image/jpeg"
	case Video:
		return o.MIME == "video/mp4"
	}
	return false
}
func (o Original) matches(payload []byte) bool {
	return int64(len(payload)) == o.Size && hash(payload) == o.SHA256
}

// Manifest is immutable once written. A replay cannot clear a failed slot
// or restart collection. Ordering follows the provider output sequence.
func (s *Store) Manifest(ctx context.Context, b Binding, job string, list []Original) error {
	if len(list) == 0 || !valid(job) {
		return ErrInvalid
	}
	for _, o := range list {
		if !o.valid(b.Media) {
			return ErrInvalid
		}
	}
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if c.Job != job {
			return ErrConflict
		}
		if err := authorized(tx, b.Scope, c); err != nil {
			return err
		}
		if c.State != Running {
			switch c.State {
			case Collecting, Incomplete, Succeeded:
			default:
				return ErrState
			}
			var count int
			if err := tx.QueryRow("SELECT count(*) FROM outputs WHERE call_id=?", b.ID).Scan(&count); err != nil {
				return err
			}
			if count != len(list) {
				return ErrConflict
			}
			for slot, want := range list {
				var got Original
				if err := tx.QueryRow("SELECT mime,size,sha FROM outputs WHERE call_id=? AND slot=?", b.ID, slot).Scan(&got.MIME, &got.Size, &got.SHA256); err != nil {
					return err
				}
				if got != want {
					return ErrConflict
				}
			}
			return nil
		}
		for slot, o := range list {
			if _, err := tx.Exec("INSERT INTO outputs(call_id,slot,mime,size,sha) VALUES(?,?,?,?,?)", b.ID, slot, o.MIME, o.Size, o.SHA256); err != nil {
				return err
			}
		}
		_, err := tx.Exec("UPDATE calls SET state=? WHERE id=?", Collecting, b.ID)
		return err
	})
}

func (s *Store) CollectionFailed(ctx context.Context, b Binding, job string) error {
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if err := authorized(tx, b.Scope, c); err != nil {
			return err
		}
		if c.Job != job || job == "" {
			return ErrConflict
		}
		if c.State == Incomplete {
			return nil
		}
		if c.State != Collecting {
			return ErrState
		}
		return markFailed(tx, c.ID)
	})
}
func markFailed(tx *sql.Tx, id string) error {
	_, err := tx.Exec("UPDATE calls SET state=?,reason='collection_failed' WHERE id=?", Incomplete, id)
	return err
}

func (s *Store) Deliver(ctx context.Context, b Binding, job string, slot int, data []byte) error {
	return s.save(ctx, b, job, slot, data, false)
}

// Restore is an explicit user-initiated repair of one slot, never called by
// Get, Read, startup, or a retry of the generation request.
func (s *Store) Restore(ctx context.Context, b Binding, job string, slot int, data []byte) error {
	return s.save(ctx, b, job, slot, data, true)
}
func (s *Store) save(ctx context.Context, b Binding, job string, slot int, data []byte, repair bool) error {
	if slot < 0 || !valid(job) {
		return ErrInvalid
	}
	var integrity bool
	err := s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if c.Job != job {
			return ErrConflict
		}
		if err := authorized(tx, b.Scope, c); err != nil {
			return err
		}
		o, old, err := readSlot(ctx, tx, b.Scope, c.ID, slot)
		if err != nil {
			return err
		}
		if o.matches(old) {
			if !o.matches(data) {
				return ErrConflict
			}
			return nil
		}
		if repair {
			if c.State != Incomplete && c.State != Succeeded {
				return ErrState
			}
		} else if c.State != Collecting {
			return ErrState
		}
		if !o.matches(data) {
			integrity = true
			return markFailed(tx, c.ID)
		}
		if _, err = tx.Exec("UPDATE outputs SET content=? WHERE call_id=? AND slot=?", data, c.ID, slot); err != nil {
			return err
		}
		missing, err := missingSlots(ctx, tx, b.Scope, c.ID)
		if err != nil {
			return err
		}
		if len(missing) > 0 {
			if repair {
				return markFailed(tx, c.ID)
			}
			return nil
		}
		_, err = tx.Exec("UPDATE calls SET state=?,reason='' WHERE id=?", Succeeded, c.ID)
		return err
	})
	if err == nil && integrity {
		return ErrIntegrity
	}
	return err
}

func readSlot(ctx context.Context, q queryer, sc Scope, id string, slot int) (Original, []byte, error) {
	var o Original
	var data []byte
	err := q.QueryRowContext(ctx, `SELECT mime,size,sha,content FROM outputs JOIN calls ON calls.id=outputs.call_id WHERE org=? AND project=? AND actor=? AND id=? AND slot=?`, sc.Org, sc.Project, sc.User, id, slot).Scan(&o.MIME, &o.Size, &o.SHA256, &data)
	if errors.Is(err, sql.ErrNoRows) {
		err = ErrMissing
	}
	return o, data, err
}

// OutputCount returns the immutable manifest size within the caller's scope.
func (s *Store) OutputCount(ctx context.Context, sc Scope, id string) (int, error) {
	var n int
	err := s.db.QueryRowContext(ctx, `SELECT count(*) FROM outputs JOIN calls ON calls.id=outputs.call_id
		WHERE org=? AND project=? AND actor=? AND id=?`, sc.Org, sc.Project, sc.User, id).Scan(&n)
	if err == nil && n == 0 {
		err = ErrMissing
	}
	return n, err
}

// Read verifies the stored bytes without mutating state or contacting a provider.
func (s *Store) Read(ctx context.Context, sc Scope, id string, slot int) (Original, []byte, error) {
	o, data, err := readSlot(ctx, s.db, sc, id, slot)
	if err != nil {
		return Original{}, nil, err
	}
	if data == nil {
		return o, nil, ErrMissing
	}
	if !o.matches(data) {
		return o, nil, ErrIntegrity
	}
	return o, data, nil
}

func missingSlots(ctx context.Context, tx *sql.Tx, sc Scope, id string) ([]int, error) {
	var count int
	if err := tx.QueryRowContext(ctx, "SELECT count(*) FROM outputs WHERE call_id=?", id).Scan(&count); err != nil {
		return nil, err
	}
	if count == 0 {
		return nil, ErrState
	}
	var missing []int
	for i := 0; i < count; i++ {
		o, data, err := readSlot(ctx, tx, sc, id, i)
		if err != nil {
			return nil, err
		}
		if !o.matches(data) {
			missing = append(missing, i)
		}
	}
	return missing, nil
}

// Missing audits local copies, including silent corruption after delivery.
func (s *Store) Missing(ctx context.Context, sc Scope, id string) ([]int, error) {
	var result []int
	err := s.write(ctx, func(tx *sql.Tx) error {
		if _, err := lookup(ctx, tx, sc, "id", id); err != nil {
			return err
		}
		var err error
		result, err = missingSlots(ctx, tx, sc, id)
		return err
	})
	return result, err
}
