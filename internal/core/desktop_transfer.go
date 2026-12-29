package core

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"strconv"
	"sync"
)

// OpenOriginal supplies a private browser pipe only for an accepted job with
// missing bytes. Closing the pipe must unblock both reads and writes.
type OpenOriginal func(context.Context, WebsiteJob) (io.ReadWriteCloser, error)

type originalTransfer struct {
	open  OpenOriginal
	pipe  io.ReadWriteCloser
	in    *bufio.Reader
	size  int
	stop  func() bool
	once  sync.Once
	check func(context.Context) error
	final func(context.Context) error
}

func (t *originalTransfer) close() {
	if t.pipe != nil {
		t.once.Do(func() { t.pipe.Close() })
	}
}

func (s *Store) CollectDesktopStream(ctx context.Context, r Request, open OpenOriginal) error {
	return s.collectDesktopStream(ctx, r, open, nil)
}

func (s *Store) collectDesktopStream(ctx context.Context, r Request, open OpenOriginal, final func(context.Context) error) error {
	if open == nil {
		return ErrInvalid
	}
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	if err != nil {
		return err
	}
	t := &originalTransfer{open: open, final: final, check: func(ctx context.Context) error { return s.CheckAccess(ctx, c.Binding(r.Scope)) }}
	defer func() {
		if t.stop != nil {
			t.stop()
		}
		t.close()
	}()
	return s.CollectDesktop(ctx, r, t)
}

func (t *originalTransfer) header(ctx context.Context, phase string, media Media) (DesktopEvidence, []string, error) {
	line, err := t.in.ReadSlice('\n')
	if ctx.Err() != nil {
		return DesktopEvidence{}, nil, ctx.Err()
	}
	if err != nil {
		return DesktopEvidence{}, nil, io.ErrUnexpectedEOF
	}
	var parts []string
	if json.Unmarshal(line, &parts) != nil || len(parts) < 7 || parts[0] != phase || parts[1] != string(media) {
		return DesktopEvidence{}, nil, ErrInvalid
	}
	return DesktopEvidence{Proof: parts[2], Trace: WebsiteTrace{Thread: parts[3], Message: parts[4], Execution: parts[5], Job: parts[6]}}, parts[7:], nil
}

func (t *originalTransfer) InspectOriginals(ctx context.Context, job WebsiteJob) (DesktopEvidence, WebsiteReceipt, error) {
	var err error
	t.pipe, err = t.open(ctx, job)
	if err != nil {
		return DesktopEvidence{}, WebsiteReceipt{}, err
	}
	if t.pipe == nil {
		return DesktopEvidence{}, WebsiteReceipt{}, ErrInvalid
	}
	t.stop = context.AfterFunc(ctx, t.close)
	t.in = bufio.NewReaderSize(t.pipe, 4096)
	seen, parts, err := t.header(ctx, "original-v1", job.Media)
	if err != nil {
		return DesktopEvidence{}, WebsiteReceipt{}, err
	}
	if len(parts) != 3 {
		return DesktopEvidence{}, WebsiteReceipt{}, ErrInvalid
	}
	size, err := strconv.Atoi(parts[1])
	meta := Original{MIME: parts[0], Size: int64(size), SHA256: parts[2]}
	if err != nil || strconv.Itoa(size) != parts[1] || size > 268435456 || !meta.valid(job.Media) ||
		(job.Media == Image && meta.MIME != "image/webp") {
		return DesktopEvidence{}, WebsiteReceipt{}, ErrInvalid
	}
	t.size = size
	return seen, WebsiteReceipt{WebsiteJob: job, State: Succeeded, Outputs: []Original{meta}}, nil
}

// The ledger has verified the initial trace and manifest before it requests
// slot zero. Authorize only one chunk at a time and require fresh final proof.
func (t *originalTransfer) ReadOriginal(ctx context.Context, job WebsiteJob, slot int) (DesktopEvidence, int, []byte, error) {
	if slot != 0 || t.size <= 0 {
		return DesktopEvidence{}, 0, nil, ErrInvalid
	}
	var data []byte
	for len(data) < t.size {
		if err := t.check(ctx); err != nil {
			return DesktopEvidence{}, 0, nil, err
		}
		n, err := t.pipe.Write([]byte{1})
		if err != nil {
			return DesktopEvidence{}, 0, nil, err
		}
		if n != 1 {
			return DesktopEvidence{}, 0, nil, io.ErrShortWrite
		}
		start := len(data)
		data = append(data, make([]byte, min(t.size-start, 196608))...)
		if _, err = io.ReadFull(t.in, data[start:]); err != nil {
			if ctx.Err() != nil {
				err = ctx.Err()
			}
			return DesktopEvidence{}, 0, nil, err
		}
	}
	seen, extra, err := t.header(ctx, "complete-v1", job.Media)
	if err != nil {
		return DesktopEvidence{}, 0, nil, err
	}
	if len(extra) != 0 {
		return DesktopEvidence{}, 0, nil, ErrInvalid
	}
	if t.final != nil {
		if err := t.final(ctx); err != nil {
			return DesktopEvidence{}, 0, nil, err
		}
	}
	return seen, 0, data, nil
}
