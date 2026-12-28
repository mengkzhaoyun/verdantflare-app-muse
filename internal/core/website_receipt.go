package core

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"regexp"
)

// WebsiteTrace is transient. Only its digests enter the pending receipt table.
type WebsiteTrace struct{ Thread, Message, Execution, Job string }

// Only this conflict can be discarded in favor of another event from
// the same live submission. Other identity failures remain terminal.
var errHistoricalJob = fmt.Errorf("previously bound job: %w", ErrConflict)

var websiteCall = regexp.MustCompile("^call_[0-9a-f]{32}$")

func validWebsiteJob(media Media, job string) bool {
	return media == Image && websiteCall.MatchString(job) || media == Video && revisionID.MatchString(job)
}

func (w WebsiteTrace) valid(media Media) bool {
	return valid(w.Thread) && revisionID.MatchString(w.Message) && revisionID.MatchString(w.Execution) &&
		validWebsiteJob(media, w.Job)
}

func (w WebsiteTrace) digest(c Call) string {
	data, _ := json.Marshal([]string{"muse-receipt-v1", c.ID, c.fingerprint, w.Thread, w.Message, w.Execution, w.Job})
	return hash(data)
}

// pinWebsiteReceipt is called by the trusted sender while it owns the claim.
// Never call this from page inspection or reconstruct it from a pending candidate.
func (s *Store) pinWebsiteReceipt(ctx context.Context, b Binding, r Request, accepted WebsiteAcceptance, w WebsiteTrace) error {
	if b.Scope != r.Scope || !w.valid(b.Media) || accepted.Rejection != "" || accepted.Job != w.Job {
		return ErrInvalid
	}
	expected := WebsiteIntent{Org: r.Org, User: r.User, Account: b.Account, CallID: b.ID,
		Media: b.Media, Model: r.Model, Operation: r.Operation, InputHash: r.InputHash}
	if accepted.WebsiteIntent != expected {
		return ErrConflict
	}
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if !c.Matches(r) {
			return ErrConflict
		}
		if err := checkAccess(ctx, tx, b, c); err != nil {
			return err
		}
		if c.State != Unknown || c.Reason != "submission_unknown" || c.Accepted != nil || c.Job != "" {
			return ErrState
		}
		// The job_identity index only applies at final acceptance. A stale
		// job pinned here would also prevent the correct receipt from arriving.
		var bound bool
		if err := tx.QueryRowContext(ctx, `SELECT EXISTS(
            SELECT 1 FROM calls WHERE account=? AND media=? AND job=? AND job<>'')`,
			c.Account, c.Media, w.Job).Scan(&bound); err != nil {
			return err
		}
		if bound {
			return errHistoricalJob
		}
		thread, job, proof := hash([]byte(w.Thread)), hash([]byte(w.Job)), w.digest(c)
		_, err := tx.ExecContext(ctx, `INSERT INTO website_receipts(call_id,thread_hash,job_hash,receipt_hash)
            VALUES(?,?,?,?) ON CONFLICT(call_id) DO NOTHING`, c.ID, thread, job, proof)
		if err != nil {
			return err
		}
		return matchReceipt(ctx, tx, c, w.Job, &w)
	})
}

// CheckWebsiteThread prevents opening a browser without an independent receipt.
func (s *Store) CheckWebsiteThread(ctx context.Context, b Binding, thread string) error {
	return s.checkThread(ctx, b, thread, "")
}

// CheckCollectionThread also supports direct acceptances without a pending
// receipt. Only the original, already accepted job can use that path.
func (s *Store) CheckCollectionThread(ctx context.Context, b Binding, thread, job string) error {
	if !valid(job) {
		return ErrInvalid
	}
	return s.checkThread(ctx, b, thread, job)
}

func (s *Store) checkThread(ctx context.Context, b Binding, thread, job string) error {
	if !valid(thread) {
		return ErrInvalid
	}
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if err := checkAccess(ctx, tx, b, c); err != nil {
			return err
		}
		if job != "" && (c.Accepted == nil || !*c.Accepted || c.Job != job) {
			return ErrConflict
		}
		var saved, expected string
		err := tx.QueryRowContext(ctx, "SELECT thread_hash,job_hash FROM website_receipts WHERE call_id=?", c.ID).Scan(&saved, &expected)
		if errors.Is(err, sql.ErrNoRows) {
			if job != "" {
				return nil
			}
			return ErrMissing
		}
		if err != nil {
			return err
		}
		if saved != hash([]byte(thread)) || (job != "" && expected != hash([]byte(job))) {
			return ErrConflict
		}
		return nil
	})
}

func matchReceipt(ctx context.Context, tx *sql.Tx, c Call, job string, w *WebsiteTrace) error {
	var threadHash, jobHash, receiptHash string
	err := tx.QueryRowContext(ctx, "SELECT thread_hash,job_hash,receipt_hash FROM website_receipts WHERE call_id=?", c.ID).Scan(&threadHash, &jobHash, &receiptHash)
	if errors.Is(err, sql.ErrNoRows) {
		if w != nil {
			return ErrMissing
		}
		return nil
	}
	if err != nil {
		return err
	}
	if jobHash != hash([]byte(job)) {
		return ErrConflict
	}
	if w != nil && (threadHash != hash([]byte(w.Thread)) || receiptHash != w.digest(c)) {
		return ErrConflict
	}
	return nil
}

// ResumeWebsiteReceipt is for an explicit owner reauthorization only. A
// snapshot authorizes inspection of this one pending activity, never a send.
// The stored epoch stays unchanged until the independent proofs agree.
func (s *Store) ResumeWebsiteReceipt(ctx context.Context, b Binding, thread string, inspect func(check func() error) (WebsiteTrace, error)) error {
	if !valid(thread) || inspect == nil {
		return ErrInvalid
	}
	var grant int64
	verify := func(tx *sql.Tx, c Call) error {
		if c.State != Unknown || c.Reason != "submission_unknown" || c.Job != "" || c.Accepted != nil {
			return ErrState
		}
		current, err := epoch(tx, b.Org, c.Account, c.Media)
		if err != nil {
			return err
		}
		if current <= c.epoch || (grant != 0 && grant != current) {
			return ErrAccess
		}
		if grant == 0 {
			grant = current
		}
		// Check the source grant too, using only a temporary copy of the call.
		c.epoch = current
		if err := checkAccess(ctx, tx, b, c); err != nil {
			return err
		}
		var saved string
		err = tx.QueryRowContext(ctx, "SELECT thread_hash FROM website_receipts WHERE call_id=?", c.ID).Scan(&saved)
		if errors.Is(err, sql.ErrNoRows) {
			return ErrMissing
		}
		if err != nil {
			return err
		}
		if saved != hash([]byte(thread)) {
			return ErrConflict
		}
		return nil
	}
	if err := s.change(ctx, b, verify); err != nil {
		return err
	}
	live, stop := context.WithCancel(ctx)
	defer stop()
	trace, err := inspect(func() error {
		return s.change(live, b, verify)
	})
	stop()
	if err != nil {
		return err
	}
	if trace.Thread != thread || !trace.valid(b.Media) {
		return ErrConflict
	}
	return s.change(ctx, b, func(tx *sql.Tx, c Call) error {
		if err := verify(tx, c); err != nil {
			return err
		}
		if err := matchReceipt(ctx, tx, c, trace.Job, &trace); err != nil {
			return err
		}
		c.epoch = grant
		return commitReceipt(ctx, tx, c, trace.Job, "")
	})
}
