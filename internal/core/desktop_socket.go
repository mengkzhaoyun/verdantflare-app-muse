package core

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"net"
	"path/filepath"
	"time"
)

// CollectBoundOriginal is private to the gateway. Only the already authorized
// order supplies the job. No URLs, prompts or account credentials are sent.
func (s *Store) CollectBoundOriginal(ctx context.Context, r Request, controller string) error {
	// Both sockets belong to the same private installation directory.
	return s.collectBoundOriginal(ctx, r, filepath.Join(filepath.Dir(controller), "original.sock"))
}

func (s *Store) collectBoundOriginal(ctx context.Context, r Request, path string) error {
	return s.CollectDesktopStream(ctx, r, s.openBoundOriginal(r, path))
}

// CollectBoundFrame checks the domain records again after the last byte and
// before the ledger can commit an original. It cannot submit to the website.
func (s *Store) CollectBoundFrame(ctx context.Context, r Request, controller string, recheck func(context.Context) error) error {
	if r.Media != Video || r.Source == nil || r.Import != nil || recheck == nil {
		return ErrInvalid
	}
	open := s.openBoundOriginal(r, filepath.Join(filepath.Dir(controller), "original.sock"))
	return s.collectDesktopStream(ctx, r, open, recheck)
}

func (s *Store) openBoundOriginal(r Request, path string) OpenOriginal {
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
		if err = json.NewEncoder(conn).Encode(request); err != nil {
			return nil, err
		}
		stream := originalTransfer{in: bufio.NewReaderSize(conn, 4096)}
		// The locator has no live account proof. Check the persisted trace
		// before browser startup, then require the observed owner as well.
		for _, phase := range []string{"locate-v1", "verify-v1"} {
			seen, extra, err := stream.header(ctx, phase, job.Media)
			if err != nil {
				return nil, err
			}
			if len(extra) != 0 || stream.in.Buffered() != 0 {
				return nil, ErrInvalid
			}
			if phase == "locate-v1" {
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
