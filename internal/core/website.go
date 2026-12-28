package core

import (
	"context"
	"io"
	"sync"
	"time"
)

// WebsiteIntent ties the private browser session to a single ledger entry.
// The host computes InputHash from the normalized domain input it actually
// holds. No cookie, prompt, account selector or URL enters a public receipt.
type WebsiteIntent struct {
	Org, User, Account, CallID  string
	Media                       Media
	Model, Operation, InputHash string
}

// PinReceipt is synchronous and scoped to the current submission. Senders
// call it as soon as an independent trace is available, before waiting for
// the final response. Use Receive to handle interleaved historical jobs.
type PinReceipt func(WebsiteAcceptance, WebsiteTrace) error

// SenderEvent comes only from the independent sender of this submission.
// Neither page history nor a public request may populate this stream.
type SenderEvent struct {
	Acceptance WebsiteAcceptance
	Trace      WebsiteTrace
}

// Receive consumes one live submission. It has no send capability. The owner
// must stop the producer on return and propagate cancellation to the stream.
func (pin PinReceipt) Receive(ctx context.Context, events <-chan SenderEvent) (WebsiteAcceptance, error) {
	if pin == nil || events == nil {
		return WebsiteAcceptance{}, ErrInvalid
	}
	for {
		if err := ctx.Err(); err != nil {
			return WebsiteAcceptance{}, err
		}
		select {
		case <-ctx.Done():
			return WebsiteAcceptance{}, ctx.Err()
		case e, ok := <-events:
			if !ok {
				return WebsiteAcceptance{}, io.EOF
			}
			err := pin(e.Acceptance, e.Trace)
			if err == errHistoricalJob {
				continue
			}
			if err != nil {
				return WebsiteAcceptance{}, err
			}
			return e.Acceptance, nil
		}
	}
}

// WebsiteSession is implemented by the trusted, exclusive browser owner.
// Inspect is read-only. Submit must recheck the live page before its one
// action and return only a uniquely correlated acceptance or explicit refusal.
type WebsiteSession interface {
	Inspect(context.Context) (WebsiteReadiness, error)
	Submit(context.Context, WebsiteIntent, []byte, []ReferenceData, PinReceipt) (WebsiteAcceptance, error)
}

type WebsiteReadiness struct {
	WebsiteIntent
	SignedIn, Permitted, NeedsConfirmation bool
}

type WebsiteAcceptance struct {
	WebsiteIntent
	Job, Rejection string
}

// DispatchWebsite checks the current session before claiming the queued job.
// The host keeps the account lock until this returns. There is no fallback
// provider and no second attempt on loss of the browser response.
func (s *Store) DispatchWebsite(ctx context.Context, r Request, data []byte, refs []ReferenceData, session WebsiteSession) error {
	if session == nil {
		return ErrInvalid
	}
	original, err := s.RecoverRequest(ctx, r)
	if err != nil {
		return err
	}
	switch original.Media {
	case Image:
		if original.Model != "muse-image-2" || (original.Operation != "generate" && original.Operation != "edit") {
			return ErrInvalid
		}
	case Video:
		if original.Model != "muse-video-2" || original.Operation != "generate" {
			return ErrInvalid
		}
	default:
		return ErrInvalid
	}
	c, err := s.ByKey(ctx, original.Scope, original.Key)
	if err != nil {
		return err
	}
	if c.State != Queued {
		return ErrState
	}
	if err = s.CheckAccess(ctx, c.Binding(original.Scope)); err != nil {
		return err
	}
	expected := WebsiteIntent{Org: original.Org, User: original.User, Account: c.Account, CallID: c.ID,
		Media: original.Media, Model: original.Model, Operation: original.Operation, InputHash: original.InputHash}
	ready, err := session.Inspect(ctx)
	if err != nil {
		return err
	}
	if !ready.SignedIn || !ready.Permitted || ready.NeedsConfirmation {
		return ErrAccess
	}
	if ready.WebsiteIntent != expected {
		return ErrConflict
	}
	return s.Dispatch(ctx, original, data, refs, func(ctx context.Context, b Binding, source []byte, inputs []ReferenceData) error {
		var mu sync.Mutex
		active := true
		var pinErr error
		pin := func(a WebsiteAcceptance, w WebsiteTrace) error {
			mu.Lock()
			defer mu.Unlock()
			if !active {
				return ErrState
			}
			// Never retry submission. A stale job can only be superseded
			// by a verified pin while this exact sender is still active.
			if pinErr != nil && pinErr != errHistoricalJob {
				return pinErr
			}
			save, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
			defer cancel()
			pinErr = s.pinWebsiteReceipt(save, b, original, a, w)
			return pinErr
		}
		receipt, err := func() (WebsiteAcceptance, error) {
			// Invalidate callbacks even if the sender panics. Synchronize
			// with any in-flight pin before reading its result.
			defer func() {
				mu.Lock()
				active = false
				mu.Unlock()
			}()
			return session.Submit(ctx, expected, source, inputs, pin)
		}()
		if pinErr != nil {
			return pinErr
		}
		if err != nil {
			return err
		}
		// A delegation call is not a video project. Apply the same job
		// check to direct acceptances and independently pinned traces.
		if receipt.WebsiteIntent != expected || (receipt.Job != "" && !validWebsiteJob(expected.Media, receipt.Job)) {
			return ErrConflict
		}
		// A disconnected caller must not discard a verified acceptance.
		save, cancel := context.WithTimeout(context.WithoutCancel(ctx), 5*time.Second)
		defer cancel()
		return s.RecordReceipt(save, b, receipt.Job, receipt.Rejection)
	})
}
