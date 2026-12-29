package core

import (
	"bufio"
	"context"
	"database/sql"
	"encoding/json"
	"io"
	"net"
	"path/filepath"
	"time"
)

// CollectBoundOriginal is private to the gateway. Only the already authorized
// order supplies the job. No URLs, prompts or account credentials are sent.
func (s *Store) CollectBoundOriginal(ctx context.Context, r Request, controller string, recheck func(context.Context) error) error {
	if r.Source != nil || r.Import != nil || recheck == nil {
		return ErrInvalid
	}
	return s.recoverBound(ctx, r, controller, recheck)
}

// CollectBoundFrame checks the domain records again after the last byte and
// before the ledger can commit an original. It cannot submit to the website.
func (s *Store) CollectBoundFrame(ctx context.Context, r Request, controller string, recheck func(context.Context) error) error {
	if r.Media != Video || r.Source == nil || r.Import != nil || recheck == nil {
		return ErrInvalid
	}
	return s.recoverBound(ctx, r, controller, recheck)
}

// CollectBoundProjectImage recovers only the accepted output. Do not download
// the original input again or open the composer during recovery.
func (s *Store) CollectBoundProjectImage(ctx context.Context, r Request, controller string, recheck func(context.Context) error) error {
	if r.Media != Image || r.Source != nil || r.Import == nil || !r.Import.ValidImageInput(r.Operation) || recheck == nil {
		return ErrInvalid
	}
	if _, err := s.RecoverRequest(ctx, r); err != nil {
		return err
	}
	return s.recoverBound(ctx, r, controller, recheck)
}

// A disconnect after pin but before done leaves the order Unknown.
// Reconcile only the original sender's stored trace, never a browser candidate.
func (s *Store) recoverBound(ctx context.Context, r Request, controller string, recheck func(context.Context) error) error {
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	if err != nil {
		return err
	}
	path := filepath.Join(filepath.Dir(controller), "original.sock")
	if c.State == Unknown {
		if !c.Matches(r) || c.Account != r.Account || c.Media != r.Media {
			return ErrConflict
		}
		if _, err = s.recoveryIntent(ctx, r.Scope, c.ID, r.Source != nil, r.Import != nil); err != nil {
			return err
		}
		if err = recheck(ctx); err != nil {
			return err
		}
		conn, err := s.openBoundOriginal(r, path, recheck)(ctx, WebsiteJob{Account: c.Account, Media: c.Media})
		if err != nil {
			return err
		}
		conn.Close()
	}
	return s.collectDesktopStream(ctx, r, s.openBoundOriginal(r, path, nil), recheck)
}

func (s *Store) openBoundOriginal(r Request, path string, reconcile func(context.Context) error) OpenOriginal {
	return func(ctx context.Context, job WebsiteJob) (io.ReadWriteCloser, error) {
		c, err := s.ByKey(ctx, r.Scope, r.Key)
		if err != nil {
			return nil, err
		}
		if c.Job != job.Job || c.Account != job.Account || c.Media != job.Media {
			return nil, ErrConflict
		}
		verifier := desktopCollection{store: s, binding: c.Binding(r.Scope)}
		dialer := net.Dialer{Timeout: 5 * time.Second}
		conn, err := dialer.DialContext(ctx, "unix", path)
		if err != nil {
			return nil, err
		}
		ok := false
		cancel := context.AfterFunc(ctx, func() { conn.Close() })
		defer func() {
			cancel()
			if !ok {
				conn.Close()
			}
		}()
		if err = conn.SetDeadline(time.Now().Add(3 * time.Minute)); err != nil {
			return nil, err
		}
		identity, _ := json.Marshal([]string{r.Org, r.User, r.Project})
		request := []string{"collect-v1", hash(identity), string(job.Media), r.Key, job.Job}
		phases := []string{"locate-v1", "verify-v1"}
		if reconcile != nil {
			if c.State != Unknown || job.Job != "" {
				return nil, ErrState
			}
			request[0] = "reconcile-v1"
			phases = append(phases, "confirmed-v1")
		}
		if err = json.NewEncoder(conn).Encode(request); err != nil {
			return nil, err
		}
		stream := originalTransfer{in: bufio.NewReaderSize(conn, 4096)}
		// The locator has no live account proof. Check the persisted trace
		// before browser startup, then require the observed owner as well.
		for _, phase := range phases {
			seen, extra, err := stream.header(ctx, phase, job.Media)
			if err != nil {
				return nil, err
			}
			if len(extra) != 0 || stream.in.Buffered() != 0 {
				return nil, ErrInvalid
			}
			if reconcile != nil {
				b := verifier.binding
				if !seen.Trace.valid(b.Media) || (phase == "locate-v1") != (seen.Proof == "") {
					return nil, ErrInvalid
				}
				if phase != "locate-v1" {
					if err = s.VerifyDesktopOwner(ctx, b.Scope, b.Account, seen.Proof); err != nil {
						return nil, err
					}
				}
				if err = reconcile(ctx); err != nil {
					return nil, err
				}
				if phase == "confirmed-v1" {
					err = s.ReconcileReceipt(ctx, b, seen.Trace)
				} else {
					err = s.change(ctx, b, func(tx *sql.Tx, current Call) error {
						if current.State != Unknown || !current.Matches(r) {
							return ErrState
						}
						if e := checkAccess(ctx, tx, b, current); e != nil {
							return e
						}
						return matchReceipt(ctx, tx, current, seen.Trace.Job, &seen.Trace)
					})
				}
			} else if phase == "locate-v1" {
				if seen.Proof != "" {
					return nil, ErrInvalid
				}
				err = verifier.verifyTrace(ctx, job, seen.Trace)
			} else {
				err = verifier.verify(ctx, job, seen)
			}
			if err != nil {
				return nil, err
			}
			if n, err := conn.Write([]byte{1}); err != nil {
				return nil, err
			} else if n != 1 {
				return nil, io.ErrShortWrite
			}
		}
		ok = true
		return conn, nil
	}
}
