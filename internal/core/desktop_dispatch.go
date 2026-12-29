package core

import (
	"bufio"
	"context"
	"encoding/json"
	"io"
	"slices"
)

// DispatchDesktop consumes one trusted, private duplex stream from the browser
// owner. It must not be exposed as an MCP route. Close must interrupt reads.
// The host owns the stream until return, including cancellation and rejection.
func (s *Store) DispatchDesktop(ctx context.Context, r Request, source []byte, refs []ReferenceData, pipe io.ReadWriteCloser) error {
	if pipe == nil {
		return ErrInvalid
	}
	stop := context.AfterFunc(ctx, func() { pipe.Close() })
	defer func() {
		if stop() {
			pipe.Close()
		}
	}()
	original, err := s.RecoverRequest(ctx, r)
	if err != nil {
		return err
	}
	c, err := s.ByKey(ctx, r.Scope, r.Key)
	if err != nil {
		return err
	}
	reader := bufio.NewScanner(io.LimitReader(pipe, 65536))
	reader.Buffer(make([]byte, 1024), 8192)
	session := &desktopSender{store: s, req: original, id: c.ID, reader: reader, out: pipe}
	return s.DispatchWebsite(ctx, original, source, refs, session)
}

type desktopSender struct {
	store  *Store
	req    Request
	id     string
	reader *bufio.Scanner
	out    io.Writer
}

func (d *desktopSender) next(ctx context.Context, phase State) ([]string, error) {
	if !d.reader.Scan() {
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, io.ErrUnexpectedEOF
	}
	var event []string
	if json.Unmarshal(d.reader.Bytes(), &event) != nil || len(event) < 2 {
		return nil, ErrInvalid
	}
	if err := d.store.CheckDesktopCall(ctx, d.req, d.id, event[0], phase); err != nil {
		return nil, err
	}
	return event[1:], nil
}

func (d *desktopSender) ack(ctx context.Context) error {
	if err := ctx.Err(); err != nil {
		return err
	}
	n, err := io.WriteString(d.out, "ok\n")
	if err == nil && n != 3 {
		return io.ErrShortWrite
	}
	return err
}

func (d *desktopSender) Inspect(ctx context.Context) (WebsiteReadiness, error) {
	r := d.req
	expected := []string{"ready", r.Org, r.User, r.Project, r.DomainTask, r.Key, r.Account, string(r.Media), r.Model, r.Operation, r.InputHash}
	if r.Source != nil {
		expected = append(expected, r.Source.SHA256)
	}
	if r.Import != nil {
		if r.Import.SHA256 != "" {
			expected = append(expected, r.Import.SHA256)
		}
		for _, ref := range r.Import.References {
			expected = append(expected, ref.SHA256)
		}
	}
	for {
		event, err := d.next(ctx, Queued)
		if err != nil {
			return WebsiteReadiness{}, err
		}
		if slices.Equal(event, expected) {
			// Do not acknowledge readiness until DispatchWebsite claims this call.
			return WebsiteReadiness{SignedIn: true, Permitted: true, WebsiteIntent: WebsiteIntent{
				Org: r.Org, User: r.User, Account: r.Account, CallID: d.id, Media: r.Media,
				Model: r.Model, Operation: r.Operation, InputHash: r.InputHash}}, nil
		}
		if len(event) != 1 || event[0] != "check" {
			return WebsiteReadiness{}, ErrConflict
		}
		if err = d.ack(ctx); err != nil {
			return WebsiteReadiness{}, err
		}
	}
}

func (d *desktopSender) Submit(ctx context.Context, w WebsiteIntent, source []byte, refs []ReferenceData, pin PinReceipt) (WebsiteAcceptance, error) {
	expected := []string{"claim", w.InputHash}
	if len(source) > 0 {
		expected = append(expected, hash(source))
	}
	for _, ref := range refs {
		expected = append(expected, hash(ref.Data))
	}
	if err := d.ack(ctx); err != nil {
		return WebsiteAcceptance{}, err
	}
	claimed := false
	var receipt WebsiteAcceptance
	for {
		event, err := d.next(ctx, Unknown)
		if err != nil {
			return WebsiteAcceptance{}, err
		}
		switch {
		case receipt.Job != "":
			if !slices.Equal(event, []string{"done", receipt.Job}) {
				return WebsiteAcceptance{}, ErrConflict
			}
			return receipt, nil
		case len(event) == 1 && event[0] == "check":
		case !claimed && slices.Equal(event, expected):
			claimed = true
		case claimed && len(event) == 5 && event[0] == "pin":
			trace := WebsiteTrace{Thread: event[1], Message: event[2], Execution: event[3], Job: event[4]}
			receipt = WebsiteAcceptance{WebsiteIntent: w, Job: trace.Job}
			if err = pin(receipt, trace); err != nil {
				return WebsiteAcceptance{}, err
			}
		default:
			return WebsiteAcceptance{}, ErrConflict
		}
		if err = d.ack(ctx); err != nil {
			return WebsiteAcceptance{}, err
		}
	}
}
