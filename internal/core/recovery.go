package core

import (
	"context"
	"time"
)

// WebsiteJob identifies an accepted job in one isolated account session.
type WebsiteJob struct {
	Org, User string
	Account   string
	Media     Media
	Job       string
}

// WebsiteReceipt carries the identity observed on the website. State is
// Running, Failed or Succeeded. Only success may include an ordered manifest.
type WebsiteReceipt struct {
	WebsiteJob
	State   State
	Outputs []Original
}

// OriginalReader has no submission operation. The adapter must verify the
// logged-in account, decode the original and report the observed job and slot.
type OriginalReader interface {
	Lookup(context.Context, WebsiteJob) (WebsiteReceipt, error)
	Fetch(context.Context, WebsiteJob, int) (WebsiteJob, int, []byte, error)
}

// RecoverOriginals is an explicit recovery action. It is never called by a
// status read, a generation retry or startup. Resolve the account from the
// authenticated original order, never from a caller-supplied job number.
func (s *Store) RecoverOriginals(ctx context.Context, r Request, reader OriginalReader) (result error) {
	if reader == nil {
		return ErrInvalid
	}
	original, err := s.RecoverRequest(ctx, r)
	if err != nil {
		return err
	}
	c, err := s.ByKey(ctx, original.Scope, original.Key)
	if err != nil {
		return err
	}
	if !c.Matches(original) {
		return ErrConflict
	}
	if c.Job == "" || c.Accepted == nil || !*c.Accepted {
		return ErrState
	}
	switch c.State {
	case Succeeded, Incomplete, Collecting:
		missing, err := s.Missing(ctx, original.Scope, c.ID)
		if err != nil || len(missing) == 0 {
			return err
		}
	case Running:
	default:
		return ErrState
	}
	b := c.Binding(original.Scope)
	job := WebsiteJob{Org: b.Org, User: b.User, Account: c.Account, Media: c.Media, Job: c.Job}
	if err = s.CheckAccess(ctx, b); err != nil {
		return err
	}
	// A previous process may already have committed the manifest. Release
	// the queue on an interrupted lookup or fetch, including a reader panic.
	// Never release a running generation whose completion is still unknown.
	collecting := c.State == Collecting
	defer func() {
		if !collecting {
			return
		}
		record, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		if mark := s.CollectionFailed(record, b, job.Job); mark != nil {
			result = mark
		}
	}()
	receipt, err := reader.Lookup(ctx, job)
	if err != nil {
		return err
	}
	if receipt.WebsiteJob != job {
		return ErrConflict
	}
	if receipt.State != Succeeded {
		if c.State != Running || len(receipt.Outputs) != 0 {
			return ErrConflict
		}
		switch receipt.State {
		case Running:
			return s.CheckAccess(ctx, b)
		case Failed:
			return s.ProviderFailed(ctx, b, job.Job)
		default:
			return ErrState
		}
	}
	if err = s.Manifest(ctx, b, job.Job, receipt.Outputs); err != nil {
		return err
	}
	collecting = c.State == Running || c.State == Collecting
	missing, err := s.Missing(ctx, original.Scope, c.ID)
	if err != nil {
		return err
	}
	save := s.Deliver
	if c.State == Incomplete || c.State == Succeeded {
		save = s.Restore
	}
	for _, slot := range missing {
		if err = s.CheckAccess(ctx, b); err != nil {
			return err
		}
		observed, index, payload, err := reader.Fetch(ctx, job, slot)
		if err == nil && (observed != job || index != slot) {
			err = ErrConflict
		}
		if err != nil {
			return err
		}
		if err = ctx.Err(); err != nil {
			return err
		}
		if err = save(ctx, b, job.Job, slot, payload); err != nil {
			return err
		}
	}
	collecting = false
	return nil
}
