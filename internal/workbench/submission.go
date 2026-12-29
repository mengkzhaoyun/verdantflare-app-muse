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
	projects                                    *ProjectImageHost
}

var submissionDigest = regexp.MustCompile("^[0-9a-f]{64}$")

// open implements DesktopHost.Open. The preamble only locates the domain
// record. DispatchDesktop must still authorize every step before the click.
func (s desktopSender) open(ctx context.Context, r core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
	if !filepath.IsAbs(s.controller) || !sessionID.MatchString(s.verification) || !sessionID.MatchString(s.revision) ||
		s.scope != r.Scope || s.account != r.Account ||
		(r.Media != core.Image && r.Media != core.Video) || r.Model != "muse-"+string(r.Media)+"-2" ||
		(r.Operation != "generate" && !(r.Operation == "edit" && r.Import != nil)) || !submissionDigest.MatchString(r.InputHash) {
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
	var data []byte
	var refs []core.ReferenceData
	if p := r.Import; p != nil {
		if r.Media != core.Image || r.Source != nil || s.projects == nil || s.projects.Read == nil ||
			!p.ValidImageInput(r.Operation) {
			return nil, nil, nil, core.ErrAccess
		}
		purpose := "reference"
		if r.Operation == "edit" {
			purpose = "edit"
		}
		header[0] = "submit-project-v1"
		header = append(header, purpose, p.Revision)
		var err error
		data, refs, err = s.projects.Read(ctx, r)
		if err != nil {
			return nil, nil, nil, err
		}
	}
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
	return conn, data, refs, nil
}

// ProjectImageHost belongs to the installation. Read retrieves
// the pinned project revision and ordered inputs, never the latest versions.
type ProjectImageHost struct {
	Read func(context.Context, core.Request) ([]byte, []core.ReferenceData, error)
}

// SubmissionConfig is supplied by the installation. Registration and Allowed
// must be live policy checks, never flags from the MCP request or desktop UI.
type SubmissionConfig struct {
	RecoveryConfig
	Projects         channel.TextReaderBinding
	Registration     func(channel.Principal) channel.DesktopRegistration
	Allowed          func(channel.Principal, string, string) bool
	controllerPolicy bool
	creation         map[core.Media]bool
}

// ManagedBrowserQueue uses live registration and the installed controller's
// response adapter. Neither an environment switch nor a status poll binds an owner.
func ManagedBrowserQueue(db *core.Store, sc core.Scope, c Credentials, ib, vb string, recovery RecoveryConfig, projects channel.TextReaderBinding, mode string) (http.Handler, http.Handler, func(context.Context) error, error) {
	if recovery.Discovery == nil {
		return nil, nil, nil, core.ErrInvalid
	}
	cfg := SubmissionConfig{RecoveryConfig: recovery, Projects: projects, controllerPolicy: true}
	if err := cfg.selectCreation(mode, ib, vb); err != nil {
		return nil, nil, nil, err
	}
	return managedSubmission(db, sc, c, ib, vb, cfg, desktopSocket())
}

// An installation may keep reading both domains while accepting new work in only one.
func (cfg *SubmissionConfig) selectCreation(mode, ib, vb string) error {
	selected := map[core.Media]bool{}
	switch mode {
	case "managed": // Existing installations still rely on the live adapter policy.
		cfg.creation = nil
		return nil
	case "managed-image":
		selected[core.Image] = true
	case "managed-video":
		selected[core.Video] = true
	case "managed-both":
		selected[core.Image], selected[core.Video] = true, true
	default:
		return core.ErrInvalid
	}
	for media := range selected {
		reader, collector := cfg.Readers[media], cfg.Collectors[media]
		if reader.Token == "" || reader.Origin == "" || collector.Token == "" || reader.Origin != collector.Origin ||
			(media == core.Image && ib == "") || (media == core.Video && vb == "") {
			return core.ErrInvalid
		}
	}
	cfg.creation = selected
	return nil
}

func (cfg SubmissionConfig) allowsCreation(media core.Media) bool {
	return (media == core.Image || media == core.Video) && (cfg.creation == nil || cfg.creation[media])
}

// ManagedWithSubmission returns a private single-step worker, not an HTTP
// action. Login, creation, startup and recovery never invoke the worker.
func ManagedWithSubmission(db *core.Store, sc core.Scope, c Credentials, ib, vb string, cfg SubmissionConfig) (http.Handler, http.Handler, func(context.Context) error, error) {
	return managedSubmission(db, sc, c, ib, vb, cfg, desktopSocket())
}

func managedSubmission(db *core.Store, sc core.Scope, c Credentials, ib, vb string, cfg SubmissionConfig, socket string) (http.Handler, http.Handler, func(context.Context) error, error) {
	if !filepath.IsAbs(socket) || (cfg.Registration == nil) == (cfg.Discovery == nil) || (cfg.Allowed == nil) != cfg.controllerPolicy {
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
	var projects *ProjectImageHost
	if cfg.Projects != (channel.TextReaderBinding{}) {
		read, e := channel.NewProjectOriginalReader(sc, cfg.Account, cfg.Projects)
		if e != nil {
			return nil, nil, nil, e
		}
		projects = &ProjectImageHost{Read: read}
		imageLookup, e := channel.NewProjectImageLookup(sc, cfg.Account, cfg.Readers[core.Image])
		if e != nil {
			return nil, nil, nil, core.ErrInvalid
		}
		fallback := lookup
		lookup = func(ctx context.Context, p channel.Principal, id string) (channel.ProjectTask, error) {
			if p.Media != core.Image {
				return fallback(ctx, p, id)
			}
			if p.Scope != sc || !recoveryID.MatchString(id) {
				return channel.ProjectTask{}, core.ErrAccess
			}
			return imageLookup(ctx, p, id)
		}
	}
	reserved := map[string]bool{c.Management: true, c.Image: true, c.Video: true, ib: true, vb: true}
	for _, b := range cfg.Readers {
		if reserved[b.Token] {
			return nil, nil, nil, core.ErrInvalid
		}
		reserved[b.Token] = true
	}
	host := channel.DesktopHost{Account: cfg.Account, Registration: cfg.Registration, Lookup: lookup}
	if projects != nil {
		if reserved[cfg.Projects.Token] {
			return nil, nil, nil, core.ErrInvalid
		}
		for _, b := range cfg.Collectors {
			if b.Token == cfg.Projects.Token {
				return nil, nil, nil, core.ErrInvalid
			}
		}
		reserved[cfg.Projects.Token] = true
	}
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
	if err = d.bindProjectHistory(sc, cfg.RecoveryConfig); err != nil {
		return nil, nil, nil, err
	}
	if err = d.bindCollection(sc, c, cfg.RecoveryConfig, ib, vb); err != nil {
		return nil, nil, nil, err
	}
	if host.Frame != nil {
		d.frame = &channel.DesktopHost{Account: cfg.Account, Lookup: lookup, Frame: host.Frame}
	}
	if cfg.Discovery != nil {
		if err := d.bindDiscovery(sc, cfg.RecoveryConfig, c.Management, c.Image, c.Video, ib, vb, cfg.Frame.Token, cfg.Projects.Token); err != nil {
			return nil, nil, nil, err
		}
		host.Registration = d.registration
	}
	client, scope := desktopClient(sc, socket)
	payload, _ := json.Marshal(map[string]string{"scope": scope})
	d.attach = func(ctx context.Context, s *recoverySession, proof string) error {
		h := host
		h.Allowed = func(p channel.Principal, model, op string) bool {
			if d.session.Load() != s || !cfg.allowsCreation(p.Media) {
				return false
			}
			if !cfg.controllerPolicy {
				return cfg.Allowed(p, model, op)
			}
			if p.Scope != sc || model != "muse-"+string(p.Media)+"-2" || (op == "image.edit" && projects == nil) {
				return false
			}
			if _, ok := cfg.Readers[p.Media]; !ok {
				return false
			}
			check, cancel := context.WithTimeout(context.Background(), 2*time.Second)
			defer cancel()
			_, status := controllerRevision(check, client, payload, s.verification, op)
			return status == http.StatusOK && d.session.Load() == s
		}
		h.Open = func(ctx context.Context, r core.Request) (io.ReadWriteCloser, []byte, []core.ReferenceData, error) {
			if !cfg.allowsCreation(r.Media) {
				return nil, nil, nil, core.ErrAccess
			}
			operation := ""
			if cfg.controllerPolicy {
				operation = string(r.Media) + "." + r.Operation
			}
			revision, status := controllerRevision(ctx, client, payload, s.verification, operation)
			if status != http.StatusOK || d.session.Load() != s {
				return nil, nil, nil, core.ErrAccess
			}
			sender := desktopSender{projects: projects, controller: socket, scope: sc, account: cfg.Account, verification: s.verification, revision: revision}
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
