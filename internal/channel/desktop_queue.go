package channel

import (
	"context"
	"io"
	"sync"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// DesktopHost belongs to the installation, never to an HTTP caller. Allowed
// reports independently verified operations. Open must only prepare the private
// browser stream and original import bytes. It may not click or claim a call.
type DesktopHost struct {
	Account string
	Allowed func(Principal, string, string) bool
	Lookup  func(context.Context, Principal, string) (ProjectTask, error)
	Frame   func(context.Context, core.Scope, string, RegisteredFrame) (core.ImageSource, error)
	Open    func(context.Context, core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error)
}

type DesktopQueue struct {
	store *core.Store
	scope core.Scope
	host  DesktopHost
	busy  sync.Mutex
}

func NewDesktopQueue(ctx context.Context, store *core.Store, scope core.Scope, proof string, host DesktopHost) (*DesktopQueue, error) {
	if store == nil || host.Account == "" || host.Allowed == nil || host.Lookup == nil || host.Open == nil {
		return nil, core.ErrInvalid
	}
	if err := store.VerifyDesktopOwner(ctx, scope, host.Account, proof); err != nil {
		return nil, err
	}
	return &DesktopQueue{store: store, scope: scope, host: host}, nil
}

func (q *DesktopQueue) enabled(p Principal, model, op string) bool {
	if p.Scope != q.scope || model != "muse-"+string(p.Media)+"-2" {
		return false
	}
	if !(p.Media == core.Image && (op == "image.generate" || op == "image.edit") ||
		p.Media == core.Video && op == "video.generate") {
		return false
	}
	return q.host.Allowed(p, model, op)
}

func (q *DesktopQueue) admit(p Principal, r core.Request) bool {
	return p.Scope == r.Scope && p.Media == r.Media && r.Account == q.host.Account &&
		q.enabled(p, r.Model, string(p.Media)+"."+r.Operation)
}

// Attach wires the existing authenticated handlers. An installation without
// a configured worker keeps its original closed budget and admission routes.
func (q *DesktopQueue) Attach(h *Handler, scope core.Scope) error {
	if q == nil || h == nil || scope != q.scope || q.store != h.Store || h.Authenticate == nil ||
		!h.RequireCurrentGrant || h.Admit != nil || h.ResolveSource != nil || h.ResolveImport != nil ||
		h.ResolveInput != nil || h.EnabledModel != nil {
		return core.ErrInvalid
	}
	h.Admit = q.admit
	h.EnabledModel = q.enabled
	resolve := DomainResolver(q.host.Lookup, q.host.Frame)
	h.ResolveInput = func(ctx context.Context, r core.Request) (*core.ImageSource, *core.ProjectInput, error) {
		allowed, err := q.store.HasMediaGrant(ctx, r.Scope, r.Media)
		if err != nil {
			return nil, nil, err
		}
		if !allowed {
			return nil, nil, core.ErrAccess
		}
		return resolve(ctx, r)
	}
	return nil
}

// The browser requires an acknowledgement before it can proceed. Recheck
// the host switch even if it changed while the browser was opening.
type desktopPipe struct {
	io.ReadWriteCloser
	allowed func() bool
}

func (p desktopPipe) Write(data []byte) (int, error) {
	if !p.allowed() {
		return 0, core.ErrAccess
	}
	return p.ReadWriteCloser.Write(data)
}

// DispatchNext runs outside the HTTP request lifetime. It never retries a
// claimed call, skips an active call or sends a pending receipt for collection.
func (q *DesktopQueue) DispatchNext(ctx context.Context) error {
	if !q.busy.TryLock() {
		return core.ErrBusy
	}
	defer q.busy.Unlock()
	pending, err := q.store.Pending(ctx, q.scope)
	if err != nil {
		return err
	}
	var head *core.Intent
	for i := range pending {
		item := &pending[i]
		if item.Account != q.host.Account {
			continue
		}
		switch item.State {
		case core.Queued:
			if head == nil {
				head = item
			}
		case core.Incomplete: // Collection may resume separately.
		default:
			return core.ErrBusy
		}
	}
	if head == nil {
		return core.ErrMissing
	}
	p := Principal{Scope: q.scope, Media: head.Media}
	current, err := q.store.ByKey(ctx, q.scope, head.Key)
	if err != nil {
		return err
	}
	if current.ID != head.ID || current.State != core.Queued {
		return core.ErrState
	}
	if err = q.store.CheckAccess(ctx, current.Binding(q.scope)); err != nil {
		return err
	}
	task, err := q.host.Lookup(ctx, p, head.DomainTask)
	if err != nil {
		return err
	}
	r := task.Intent.request(p)
	if r.Key != head.Key || r.DomainTask != head.DomainTask || r.Account != head.Account {
		return core.ErrConflict
	}
	if !q.admit(p, r) {
		return core.ErrAccess
	}
	snapshot := func(context.Context, Principal, string) (ProjectTask, error) { return task, nil }
	r.Source, r.Import, err = DomainResolver(snapshot, q.host.Frame)(ctx, r)
	if err != nil {
		return err
	}
	if !current.Matches(r) {
		return core.ErrConflict
	}
	if err = q.store.CheckAccess(ctx, current.Binding(q.scope)); err != nil {
		return err
	}
	pipe, data, refs, err := q.host.Open(ctx, r)
	if err != nil {
		if pipe != nil {
			pipe.Close()
		}
		return err
	}
	if pipe == nil {
		return core.ErrInvalid
	}
	guarded := desktopPipe{pipe, func() bool { return q.admit(p, r) }}
	return q.store.DispatchDesktop(ctx, r, data, refs, guarded)
}
