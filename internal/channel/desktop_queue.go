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
	Registration func(Principal) DesktopRegistration
	Account      string
	Allowed      func(Principal, string, string) bool
	Lookup       func(context.Context, Principal, string) (ProjectTask, error)
	Frame        func(context.Context, core.Scope, string, RegisteredFrame) (core.ImageSource, error)
	Open         func(context.Context, core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error)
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
	for _, row := range q.declarations(p) {
		if row.Model == model && row.Operation == op && row.State == "enabled" {
			return q.host.Allowed(p, model, op)
		}
	}
	return false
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
	h.desktop = q
	resolve := DomainResolver(q.host.Lookup, q.host.Frame)
	h.ResolveInput = func(ctx context.Context, r core.Request) (*core.ImageSource, *core.ProjectInput, error) {
		grant, err := q.store.MediaGrantEpoch(ctx, r.Scope, r.Account, r.Media)
		if err != nil {
			return nil, nil, err
		}
		if grant == 0 {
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
	// Opening a browser and uploading a frame can outlive the project's
	// write permission. Re-resolve from the host, never the admission snapshot.
	resolve := DomainResolver(q.host.Lookup, q.host.Frame)
	guarded := desktopPipe{pipe, func() bool {
		if ctx.Err() != nil || !q.admit(p, r) {
			return false
		}
		fresh := r
		fresh.Source, fresh.Import = nil, nil
		var err error
		fresh.Source, fresh.Import, err = resolve(ctx, fresh)
		if err != nil || !current.Matches(fresh) {
			return false
		}
		return q.admit(p, r) && q.store.CheckAccess(ctx, current.Binding(q.scope)) == nil && ctx.Err() == nil
	}}
	return q.store.DispatchDesktop(ctx, r, data, refs, guarded)
}

// Collect is an explicit, read-only browser operation, independent of new
// admission. It shares the desktop lock with dispatch and never opens a sender.
func (q *DesktopQueue) Collect(ctx context.Context, media core.Media, taskID, key string, reader core.DesktopReader) error {
	return q.collect(ctx, media, taskID, key, func(r core.Request, _ ProjectTask) error { return q.store.CollectDesktop(ctx, r, reader) })
}

// CollectBoundOriginal resolves the domain task before opening the fixed
// installation socket. It is not exposed as a public request handler.
func (q *DesktopQueue) CollectBoundOriginal(ctx context.Context, media core.Media, taskID, key, controller string) error {
	return q.collect(ctx, media, taskID, key, func(r core.Request, original ProjectTask) error {
		if original.Frame != nil || len(original.References) != 0 {
			return core.ErrConflict
		}
		return q.store.CollectBoundOriginal(ctx, r, controller, func(ctx context.Context) error {
			current, err := q.host.Lookup(ctx, Principal{Scope: q.scope, Media: media}, taskID)
			if err != nil {
				return err
			}
			if current.Media != original.Media || current.Scope != original.Scope || current.Intent != original.Intent ||
				current.Kind != original.Kind || current.Purpose != original.Purpose || current.Artifact != original.Artifact ||
				current.SHA256 != original.SHA256 || current.Frame != nil || len(current.References) != 0 {
				return core.ErrConflict
			}
			return nil
		})
	})
}

func (q *DesktopQueue) CollectStream(ctx context.Context, media core.Media, taskID, key string, open core.OpenOriginal) error {
	return q.collect(ctx, media, taskID, key, func(r core.Request, _ ProjectTask) error { return q.store.CollectDesktopStream(ctx, r, open) })
}

func (q *DesktopQueue) collect(ctx context.Context, media core.Media, taskID, key string, run func(core.Request, ProjectTask) error) error {
	if !q.busy.TryLock() {
		return core.ErrBusy
	}
	defer q.busy.Unlock()
	c, err := q.store.ByKey(ctx, q.scope, key)
	if err != nil {
		return err
	}
	if c.Account != q.host.Account || c.Media != media {
		return core.ErrAccess
	}
	if err = q.store.CheckAccess(ctx, c.Binding(q.scope)); err != nil {
		return err
	}
	p := Principal{Scope: q.scope, Media: media}
	task, err := q.host.Lookup(ctx, p, taskID)
	if err != nil {
		return err
	}
	sc := task.Scope
	if task.Media != media || sc.Org != q.scope.Org || sc.User != q.scope.User || sc.Project != q.scope.Project {
		return core.ErrAccess
	}
	r := task.Intent.request(p)
	if task.Intent.Version != 1 || r.Key != key || r.DomainTask != taskID || r.Account != c.Account {
		return core.ErrConflict
	}
	return run(r, task)
}

// TextRecovery only exposes collection. It cannot attach admission routes,
// open a sender or grant media access.
type TextRecovery struct {
	queue      *DesktopQueue
	controller string
}

func NewTextRecovery(ctx context.Context, store *core.Store, sc core.Scope, account, proof, controller string, lookup func(context.Context, Principal, string) (ProjectTask, error)) (*TextRecovery, error) {
	if store == nil || controller == "" || lookup == nil {
		return nil, core.ErrInvalid
	}
	if err := store.VerifyDesktopOwner(ctx, sc, account, proof); err != nil {
		return nil, err
	}
	return &TextRecovery{controller: controller, queue: &DesktopQueue{store: store, scope: sc, host: DesktopHost{Account: account, Lookup: lookup}}}, nil
}

func (r *TextRecovery) Recover(ctx context.Context, id string) error {
	return r.WithProjectImages(nil)(ctx, id)
}

// WithProjectImages extends only the explicit original lookup. A text order
// never falls through to another reader after a failed domain check.
func (r *TextRecovery) WithProjectImages(image func(context.Context, Principal, string) (ProjectTask, error)) func(context.Context, string) error {
	q := r.queue
	return func(ctx context.Context, id string) error {
		intent, err := q.store.TextRecoveryIntent(ctx, q.scope, id)
		if err == nil {
			if intent.Account != q.host.Account {
				return core.ErrAccess
			}
			return q.CollectBoundOriginal(ctx, intent.Media, intent.DomainTask, intent.Key, r.controller)
		}
		if err != core.ErrMissing || image == nil {
			return err
		}
		intent, err = q.store.ProjectImageRecoveryIntent(ctx, q.scope, id)
		if err != nil {
			return err
		}
		if intent.Account != q.host.Account {
			return core.ErrAccess
		}
		if !q.busy.TryLock() {
			return core.ErrBusy
		}
		defer q.busy.Unlock()
		p := Principal{q.scope, core.Image}
		resolve := func(ctx context.Context) (core.Request, error) {
			task, e := image(ctx, p, intent.DomainTask)
			if e != nil {
				return core.Request{}, e
			}
			req := task.Intent.request(p)
			if req.Key != intent.Key || req.DomainTask != intent.DomainTask || req.Account != intent.Account || task.Kind != "user_import" {
				return core.Request{}, core.ErrConflict
			}
			snapshot := func(context.Context, Principal, string) (ProjectTask, error) { return task, nil }
			pin, e := ProjectResolver(snapshot)(ctx, req)
			if e != nil {
				return core.Request{}, e
			}
			if pin == nil || !pin.ValidImageInput(req.Operation) {
				return core.Request{}, core.ErrConflict
			}
			req.Import = pin
			return q.store.RecoverRequest(ctx, req)
		}
		request, err := resolve(ctx)
		if err != nil {
			return err
		}
		return q.store.CollectBoundProjectImage(ctx, request, r.controller, func(ctx context.Context) error {
			_, e := resolve(ctx)
			return e
		})
	}
}

// NewFrameRecovery builds a collection-only worker without a submission host.
func NewFrameRecovery(ctx context.Context, store *core.Store, sc core.Scope, account, proof, controller string, host DesktopHost) (func(context.Context, string) error, error) {
	if host.Frame == nil || host.Lookup == nil || host.Account != account {
		return nil, core.ErrInvalid
	}
	recovery, err := NewTextRecovery(ctx, store, sc, account, proof, controller, host.Lookup)
	if err != nil {
		return nil, err
	}
	q := recovery.queue
	return func(ctx context.Context, id string) error {
		intent, err := store.FrameRecoveryIntent(ctx, sc, id)
		if err != nil {
			return err
		}
		if intent.Account != account {
			return core.ErrAccess
		}
		return q.collect(ctx, core.Video, intent.DomainTask, intent.Key, func(r core.Request, _ ProjectTask) error {
			resolve := FrameResolver(host.Lookup, host.Frame)
			source, err := resolve(ctx, r)
			if err != nil {
				return err
			}
			original := r
			original.Source = source
			return store.CollectBoundFrame(ctx, original, controller, func(ctx context.Context) error {
				current, e := resolve(ctx, r)
				if e != nil {
					return e
				}
				if current == nil || *current != *source {
					return core.ErrConflict
				}
				return nil
			})
		})
	}, nil
}
