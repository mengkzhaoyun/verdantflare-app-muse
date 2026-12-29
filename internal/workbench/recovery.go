package workbench

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"sync"
	"sync/atomic"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// Recovery is deliberately independent of submission and catalog registration.
type RecoveryConfig struct {
	Collectors map[core.Media]channel.TextReaderBinding
	Frame      channel.TextReaderBinding
	Account    string
	Readers    map[core.Media]channel.TextReaderBinding
	Discovery  *channel.Discovery
}

type recoverySession struct {
	recoverFrame func(context.Context, string) error
	execution    http.Handler
	dispatch     func(context.Context) error
	verification string
	recover      func(context.Context, string) error
	requests     map[string]bool
}

type desktopRecovery struct {
	projectImage func(context.Context, channel.Principal, string) (channel.ProjectTask, error)
	collect      channel.CollectionNotice
	frame        *channel.DesktopHost
	attach       func(context.Context, *recoverySession, string) error
	registration func(channel.Principal) channel.DesktopRegistration
	account      string
	lookup       func(context.Context, channel.Principal, string) (channel.ProjectTask, error)
	session      atomic.Pointer[recoverySession]
	busy         sync.Mutex
}

// Old project orders need only the intent reader, never the import credential.
func (d *desktopRecovery) bindProjectHistory(sc core.Scope, cfg RecoveryConfig) error {
	if b, ok := cfg.Readers[core.Image]; ok {
		read, err := channel.NewProjectImageLookup(sc, cfg.Account, b)
		if err != nil {
			return err
		}
		d.projectImage = read
	}
	return nil
}

// ManagedWithRecovery enables only the private Studio management operation.
// There is no route on the MCP execution listener or the local workbench.
func ManagedWithRecovery(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string, cfg RecoveryConfig) (http.Handler, http.Handler, error) {
	return managedRecovery(db, sc, c, imageBudget, videoBudget, cfg, desktopSocket())
}

func managedRecovery(db *core.Store, sc core.Scope, c Credentials, imageBudget, videoBudget string, cfg RecoveryConfig, socket string) (http.Handler, http.Handler, error) {
	if socket == "" {
		return nil, nil, core.ErrInvalid
	}
	for _, binding := range cfg.Readers {
		for _, key := range []string{c.Management, c.Image, c.Video, imageBudget, videoBudget} {
			if binding.Token == key {
				return nil, nil, core.ErrInvalid
			}
		}
	}
	lookup, err := channel.NewTextLookup(sc, cfg.Account, cfg.Readers)
	if err != nil {
		return nil, nil, err
	}
	d := &desktopRecovery{account: cfg.Account, lookup: lookup}
	if err = d.bindProjectHistory(sc, cfg); err != nil {
		return nil, nil, err
	}
	if err = d.bindCollection(sc, c, cfg, imageBudget, videoBudget); err != nil {
		return nil, nil, err
	}
	if cfg.Frame != (channel.TextReaderBinding{}) {
		video, ok := cfg.Readers[core.Video]
		if !ok {
			return nil, nil, core.ErrInvalid
		}
		for _, key := range []string{c.Management, c.Image, c.Video, imageBudget, videoBudget, video.Token, cfg.Readers[core.Image].Token} {
			if cfg.Frame.Token == key {
				return nil, nil, core.ErrInvalid
			}
		}
		frames, e := channel.NewImageSourceLookup(sc, cfg.Account, cfg.Frame)
		if e != nil {
			return nil, nil, e
		}
		read, e := channel.NewSubmissionLookup(sc, cfg.Account, map[core.Media]channel.TextReaderBinding{core.Video: video})
		if e != nil {
			return nil, nil, e
		}
		d.frame = &channel.DesktopHost{Account: cfg.Account, Lookup: read, Frame: frames}
	}
	if cfg.Discovery != nil {
		if err := d.bindDiscovery(sc, cfg, c.Management, c.Image, c.Video, imageBudget, videoBudget, cfg.Frame.Token); err != nil {
			return nil, nil, err
		}
	}
	return managedHandlers(db, sc, c, imageBudget, videoBudget, nil, socket, d)
}

func (d *desktopRecovery) bindCollection(sc core.Scope, c Credentials, cfg RecoveryConfig, ib, vb string) error {
	reserved := []string{c.Management, c.Image, c.Video, ib, vb, cfg.Frame.Token}
	if cfg.Discovery != nil {
		reserved = append(reserved, cfg.Discovery.Password)
	}
	for _, b := range cfg.Readers {
		reserved = append(reserved, b.Token)
	}
	for media := range cfg.Collectors {
		if _, ok := cfg.Readers[media]; !ok {
			return core.ErrInvalid
		}
	}
	var err error
	d.collect, err = channel.NewCollectionNotice(sc, c.Station, cfg.Collectors, reserved...)
	return err
}

func (d *desktopRecovery) verified(ctx context.Context, db *core.Store, sc core.Scope, id, proof, socket string) {
	q, err := channel.NewTextRecovery(ctx, db, sc, d.account, proof, socket, d.lookup)
	if err != nil {
		d.session.Store(nil)
		return
	}
	s := &recoverySession{verification: id, recover: q.WithProjectImages(d.projectImage), requests: make(map[string]bool)}
	if d.frame != nil {
		s.recoverFrame, err = channel.NewFrameRecovery(ctx, db, sc, d.account, proof, socket, *d.frame)
		if err != nil {
			d.session.Store(nil)
			return
		}
	}
	if d.attach != nil && d.attach(ctx, s, proof) != nil {
		s.execution, s.dispatch = nil, nil
	}
	d.session.Store(s)
}

func (s *recoverySession) claim(request string) bool {
	// The desktop lock serializes claims. A new verification discards this set.
	if s.requests[request] {
		return false
	}
	s.requests[request] = true
	return true
}

var recoveryID = regexp.MustCompile("^[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}$")

func (d *desktopRecovery) handler(client *http.Client, scope string, frame bool) http.Handler {
	return d.operation(client, scope, frame, nil)
}

func (d *desktopRecovery) collectionHandler(client *http.Client, scope string, db *core.Store, sc core.Scope) http.Handler {
	return d.operation(client, scope, false, func(ctx context.Context, id string, slot int, request string) error {
		call, err := db.Get(ctx, sc, id)
		if err != nil || call.Account != d.account || d.collect == nil {
			return core.ErrAccess
		}
		if _, _, err = db.WorkOriginal(ctx, sc, id, slot); err != nil {
			return err
		}
		return d.collect(ctx, call, slot, request)
	})
}

func (d *desktopRecovery) operation(client *http.Client, scope string, frame bool, collect func(context.Context, string, int, string) error) http.Handler {
	payload, _ := json.Marshal(map[string]string{"scope": scope})
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		request := single(r, "X-Request-Id")
		var args []string
		count := 2
		if collect != nil {
			count = 3
		}
		dec := json.NewDecoder(http.MaxBytesReader(w, r.Body, 512))
		if r.URL.RawQuery != "" || single(r, "Content-Type") != "application/json" || !recoveryID.MatchString(request) ||
			dec.Decode(&args) != nil || dec.Decode(new(any)) != io.EOF || len(args) != count || !recoveryID.MatchString(args[0]) || !sessionID.MatchString(args[1]) {
			w.WriteHeader(http.StatusBadRequest)
			return
		}
		slot := 0
		if collect != nil {
			var err error
			slot, err = strconv.Atoi(args[2])
			if err != nil || slot < 0 || strconv.Itoa(slot) != args[2] {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
		}
		s := d.session.Load()
		if s == nil || !d.busy.TryLock() {
			w.WriteHeader(http.StatusConflict)
			return
		}
		defer d.busy.Unlock()
		revision, status := idleRevision(r.Context(), client, payload, s.verification)
		if status != http.StatusOK {
			w.WriteHeader(status)
			return
		}
		if revision != args[1] || d.session.Load() != s || !s.claim(request) {
			w.WriteHeader(http.StatusConflict)
			return
		}
		if collect != nil {
			if collect(r.Context(), args[0], slot, request) != nil {
				w.WriteHeader(http.StatusConflict)
				return
			}
			w.WriteHeader(http.StatusNoContent)
			return
		}
		recoverOrder := s.recover
		if frame {
			recoverOrder = s.recoverFrame
		}
		if recoverOrder == nil || recoverOrder(r.Context(), args[0]) != nil {
			w.WriteHeader(http.StatusConflict)
			return
		}
		// Status and original availability are read through existing order APIs.
		w.WriteHeader(http.StatusNoContent)
	})
}

// Both recovery and new orders must consult the controller after takeover.
// An omitted open field is not evidence that the viewer has closed.
func idleRevision(ctx context.Context, client *http.Client, payload []byte, verification string) (string, int) {
	return controllerRevision(ctx, client, payload, verification, "")
}

func controllerRevision(ctx context.Context, client *http.Client, payload []byte, verification, operation string) (string, int) {
	req, err := http.NewRequestWithContext(ctx, "POST", "http://controller/status", bytes.NewReader(payload))
	if err != nil {
		return "", http.StatusServiceUnavailable
	}
	res, err := client.Do(req)
	if err != nil {
		return "", http.StatusServiceUnavailable
	}
	defer res.Body.Close()
	var current struct {
		Open           *bool    `json:"open"`
		Session        string   `json:"session_id"`
		Revision       string   `json:"revision"`
		State          string   `json:"state"`
		Proxy          bool     `json:"proxy"`
		Checked        int64    `json:"checked_at"`
		VerificationID string   `json:"verification_id"`
		Operations     []string `json:"sender_operations"`
	}
	raw, err := io.ReadAll(io.LimitReader(res.Body, 2049))
	if err != nil || len(raw) > 2048 || res.StatusCode != 200 || json.Unmarshal(raw, &current) != nil ||
		current.Open == nil || *current.Open || current.Session != "" || current.State != "idle" ||
		current.Checked <= 0 || !current.Proxy || !sessionID.MatchString(current.Revision) ||
		current.VerificationID != verification || !sessionID.MatchString(verification) {
		return "", http.StatusConflict
	}
	if operation != "" {
		seen := map[string]bool{}
		for _, op := range current.Operations {
			if seen[op] || (op != "image.generate" && op != "image.edit" && op != "video.generate") {
				return "", http.StatusConflict
			}
			seen[op] = true
		}
		if !seen[operation] {
			return "", http.StatusConflict
		}
	}
	return current.Revision, http.StatusOK
}

func (d *desktopRecovery) bindDiscovery(sc core.Scope, cfg RecoveryConfig, keys ...string) error {
	for _, k := range keys {
		if k == cfg.Discovery.Password {
			return core.ErrInvalid
		}
	}
	read, err := cfg.Discovery.Registration(sc, studioVersion)
	if err != nil {
		return err
	}
	allowed := map[core.Media]bool{}
	for media, b := range cfg.Readers {
		if b.Token == cfg.Discovery.Password {
			return core.ErrInvalid
		}
		allowed[media] = true
	}
	d.registration = func(p channel.Principal) channel.DesktopRegistration {
		s := d.session.Load()
		if s != nil && allowed[p.Media] {
			snapshot := read(p)
			if d.session.Load() == s {
				return snapshot
			}
		}
		return channel.DesktopRegistration{}
	}
	return nil
}
