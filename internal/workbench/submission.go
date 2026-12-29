package workbench

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"path/filepath"
	"regexp"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// The installation owns the socket directory. Only an idle controller
// verified in this gateway session may prepare an in-memory handoff.
type desktopSender struct {
	controller, verification, revision, account string
	scope                                       core.Scope
}

var submissionDigest = regexp.MustCompile("^[0-9a-f]{64}$")

// open implements DesktopHost.Open. The preamble only locates the domain
// record. DispatchDesktop must still authorize every step before the click.
func (s desktopSender) open(ctx context.Context, r core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
	if !filepath.IsAbs(s.controller) || !sessionID.MatchString(s.verification) || !sessionID.MatchString(s.revision) ||
		s.scope != r.Scope || s.account != r.Account || r.Import != nil ||
		(r.Media != core.Image && r.Media != core.Video) || r.Model != "muse-"+string(r.Media)+"-2" ||
		r.Operation != "generate" || !submissionDigest.MatchString(r.InputHash) {
		return nil, nil, nil, core.ErrAccess
	}
	for _, id := range []string{r.Org, r.User, r.Project, r.Account, r.Key, r.DomainTask} {
		if !recoveryID.MatchString(id) {
			return nil, nil, nil, core.ErrInvalid
		}
	}
	identity, _ := json.Marshal([]string{r.Org, r.User, r.Project})
	scope := fmt.Sprintf("%x", sha256.Sum256(identity))
	header := []string{"submit-text-v1", scope, s.verification, s.revision, string(r.Media), r.Account, r.DomainTask, r.Key, r.InputHash}
	if r.Source != nil {
		if r.Media != core.Video || !submissionDigest.MatchString(r.Source.SHA256) || r.Source.Slot < 0 || !recoveryID.MatchString(r.Source.ID) {
			return nil, nil, nil, core.ErrAccess
		}
		header[0] = "submit-frame-v1"
		header = append(header, r.Source.SHA256)
	}
	dialer := net.Dialer{Timeout: 5 * time.Second}
	conn, err := dialer.DialContext(ctx, "unix", filepath.Join(filepath.Dir(s.controller), "submit.sock"))
	if err != nil {
		return nil, nil, nil, err
	}
	stop := context.AfterFunc(ctx, func() { conn.Close() })
	defer stop()
	if err = conn.SetDeadline(time.Now().Add(3 * time.Minute)); err == nil {
		err = json.NewEncoder(conn).Encode(header)
	}
	if err != nil {
		conn.Close()
		return nil, nil, nil, err
	}
	return conn, nil, nil, nil
}

// SubmissionConfig is supplied by the installation. Registration and Allowed
// must be live policy checks, never flags from the MCP request or desktop UI.
type SubmissionConfig struct {
	RecoveryConfig
	Registration func(channel.Principal) channel.DesktopRegistration
	Allowed      func(channel.Principal, string, string) bool
}

// ManagedWithSubmission returns a private single-step worker, not an HTTP
// action. Login, creation, startup and recovery never invoke the worker.
func ManagedWithSubmission(db *core.Store, sc core.Scope, c Credentials, ib, vb string, cfg SubmissionConfig) (http.Handler, http.Handler, func(context.Context) error, error) {
	return managedSubmission(db, sc, c, ib, vb, cfg, desktopSocket())
}

func managedSubmission(db *core.Store, sc core.Scope, c Credentials, ib, vb string, cfg SubmissionConfig, socket string) (http.Handler, http.Handler, func(context.Context) error, error) {
	if !filepath.IsAbs(socket) || (cfg.Registration == nil) == (cfg.Discovery == nil) || cfg.Allowed == nil {
		return nil, nil, nil, core.ErrInvalid
	}
	history, err := channel.NewTextLookup(sc, cfg.Account, cfg.Readers)
	if err != nil {
		return nil, nil, nil, err
	}
	lookup, err := channel.NewSubmissionLookup(sc, cfg.Account, cfg.Readers)
	if err != nil {
		return nil, nil, nil, err
	}
	reserved := map[string]bool{c.Management: true, c.Image: true, c.Video: true, ib: true, vb: true}
	for _, b := range cfg.Readers {
		if reserved[b.Token] {
			return nil, nil, nil, core.ErrInvalid
		}
		reserved[b.Token] = true
	}
	host := channel.DesktopHost{Account: cfg.Account, Registration: cfg.Registration, Lookup: lookup}
	if cfg.Frame != (channel.TextReaderBinding{}) {
		if _, ok := cfg.Readers[core.Video]; !ok || reserved[cfg.Frame.Token] {
			return nil, nil, nil, core.ErrInvalid
		}
		host.Frame, err = channel.NewImageSourceLookup(sc, cfg.Account, cfg.Frame)
		if err != nil {
			return nil, nil, nil, err
		}
	}
	d := &desktopRecovery{account: cfg.Account, lookup: history}
	if err = d.bindCollection(sc, c, cfg.RecoveryConfig, ib, vb); err != nil {
		return nil, nil, nil, err
	}
	if host.Frame != nil {
		d.frame = &channel.DesktopHost{Account: cfg.Account, Lookup: lookup, Frame: host.Frame}
	}
	if cfg.Discovery != nil {
		if err := d.bindDiscovery(sc, cfg.RecoveryConfig, c.Management, c.Image, c.Video, ib, vb, cfg.Frame.Token); err != nil {
			return nil, nil, nil, err
		}
		host.Registration = d.registration
	}
	client, scope := desktopClient(sc, socket)
	payload, _ := json.Marshal(map[string]string{"scope": scope})
	d.attach = func(ctx context.Context, s *recoverySession, proof string) error {
		h := host
		h.Allowed = func(p channel.Principal, model, op string) bool {
			return d.session.Load() == s && cfg.Allowed(p, model, op)
		}
		h.Open = func(ctx context.Context, r core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
			revision, status := idleRevision(ctx, client, payload, s.verification)
			if status != http.StatusOK || d.session.Load() != s {
				return nil, nil, nil, core.ErrAccess
			}
			sender := desktopSender{controller: socket, scope: sc, account: cfg.Account, verification: s.verification, revision: revision}
			return sender.open(ctx, r)
		}
		q, e := channel.NewDesktopQueue(ctx, db, sc, proof, h)
		if e != nil {
			return e
		}
		api, e := executionRoutes(db, sc, c, ib, vb, q, nil)
		if e != nil {
			return e
		}
		s.execution, s.dispatch = api, q.DispatchNext
		return nil
	}
	ui, closed, err := managedHandlers(db, sc, c, ib, vb, nil, socket, d)
	if err != nil {
		return nil, nil, nil, err
	}
	api := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if s := d.session.Load(); s != nil && s.execution != nil {
			s.execution.ServeHTTP(w, r)
			return
		}
		closed.ServeHTTP(w, r)
	})
	step := func(ctx context.Context) error {
		if !d.busy.TryLock() {
			return core.ErrBusy
		}
		defer d.busy.Unlock()
		s := d.session.Load()
		if s == nil || s.dispatch == nil {
			return core.ErrAccess
		}
		return s.dispatch(ctx)
	}
	return ui, api, step, nil
}
