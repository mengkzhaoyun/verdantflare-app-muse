// Package core owns Muse's local order ledger. It has no network transport.
// The host authenticates Scope and supplies verified provider evidence.
package core

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"database/sql"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strings"

	_ "modernc.org/sqlite"
)

var (
	ErrInvalid   = errors.New("invalid request")
	ErrAccess    = errors.New("not authorized")
	ErrMissing   = errors.New("not found")
	ErrConflict  = errors.New("conflicting identity or content")
	ErrState     = errors.New("invalid transition")
	ErrBusy      = errors.New("account busy or not queue head")
	ErrIntegrity = errors.New("original failed verification")
)

type Scope struct{ Org, Project, User string }
type Media string

const (
	Image Media = "image"
	Video Media = "video"
)

type State string

const (
	Queued     State = "queued"
	Unknown    State = "acceptance_unknown"
	Running    State = "running"
	Failed     State = "failed"
	Cancelled  State = "cancelled"
	Collecting State = "collecting"
	Incomplete State = "collection_failed"
	Succeeded  State = "succeeded"
)

// InputHash covers normalized business parameters, prompt and ordered input versions.
// Neither the prompt nor session credentials belong in this database.
type Request struct {
	Scope
	Key, DomainTask, Account, Model, Operation string
	Media                                      Media
	InputHash                                  string
	// Omit absent sources so that older requests keep their exact fingerprint.
	Source *ImageSource  `json:"source,omitempty"`
	Import *ProjectInput `json:"import,omitempty"`
}

// ProjectInput is resolved from a verified domain task within Request.Scope.
// It has no local parent call and cannot be used as a generated output.
type ProjectInput struct {
	Revision, Artifact, SHA256 string
	References                 []Reference `json:"references,omitempty"`
}

type Reference struct {
	Artifact string `json:"artifact_id"`
	SHA256   string `json:"sha256"`
}

func (p ProjectInput) matches(other ProjectInput) bool {
	return p.Revision == other.Revision && p.Artifact == other.Artifact &&
		p.SHA256 == other.SHA256 && slices.Equal(p.References, other.References)
}

func (p ProjectInput) valid(media Media, operation string) bool {
	if !revisionID.MatchString(p.Revision) || (len(p.References) > 0 && media != Image) {
		return false
	}
	for _, ref := range p.References {
		if !fixedID.MatchString(ref.Artifact) || !digest.MatchString(ref.SHA256) {
			return false
		}
	}
	if media == Image && operation == "generate" {
		return len(p.References) > 0 && p.Artifact == "" && p.SHA256 == ""
	}
	return fixedID.MatchString(p.Artifact) && digest.MatchString(p.SHA256) &&
		(media == Image && operation == "edit" || media == Video && operation == "generate")
}

var revisionID = regexp.MustCompile("^[0-9a-f]{8}-([0-9a-f]{4}-){3}[0-9a-f]{12}$")
var fixedID = regexp.MustCompile("^vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")

type Call struct {
	ID, Key, Account, Job, Reason string
	Media                         Media
	State                         State
	Accepted                      *bool
	epoch                         int64
	fingerprint                   string
}

type Store struct{ db *sql.DB }

var token = regexp.MustCompile("^[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}$")
var digest = regexp.MustCompile("^[0-9a-f]{64}$")

func valid(ids ...string) bool {
	for _, v := range ids {
		if !token.MatchString(v) {
			return false
		}
	}
	return true
}
func (s Scope) valid() bool { return valid(s.Org, s.Project, s.User) }
func (m Media) valid() bool { return m == Image || m == Video }
func (r Request) check() error {
	if p := r.Import; p != nil && (r.Source != nil || !p.valid(r.Media, r.Operation)) {
		return ErrInvalid
	}
	if r.Source != nil && (!valid(r.Source.ID) || r.Source.Slot < 0 || !digest.MatchString(r.Source.SHA256) ||
		!(r.Media == Image && r.Operation == "edit" || r.Media == Video && r.Operation == "generate")) {
		return ErrInvalid
	}
	if !r.Scope.valid() || !r.Media.valid() || !valid(r.Key, r.DomainTask, r.Account, r.Model, r.Operation) || !digest.MatchString(r.InputHash) {
		return ErrInvalid
	}
	return nil
}
func hash(b []byte) string            { sum := sha256.Sum256(b); return hex.EncodeToString(sum[:]) }
func (r Request) fingerprint() string { b, _ := json.Marshal(r); return hash(b) }

// Matches confirms a lost response belongs to the complete original intent.
func (c Call) Matches(r Request) bool { return c.fingerprint == r.fingerprint() }

const schema = `
CREATE TABLE IF NOT EXISTS accounts(org TEXT PRIMARY KEY,account TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS grants(
 account TEXT NOT NULL REFERENCES accounts(account),media TEXT NOT NULL,enabled INTEGER NOT NULL,epoch INTEGER NOT NULL,
 PRIMARY KEY(account,media));
CREATE TABLE IF NOT EXISTS calls(
 seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT UNIQUE NOT NULL,org TEXT NOT NULL,project TEXT NOT NULL,actor TEXT NOT NULL,
 idem TEXT NOT NULL,task TEXT NOT NULL,account TEXT NOT NULL REFERENCES accounts(account),media TEXT NOT NULL,
 epoch INTEGER NOT NULL,fingerprint TEXT NOT NULL,state TEXT NOT NULL,accepted INTEGER,job TEXT NOT NULL DEFAULT '',reason TEXT NOT NULL DEFAULT '',
 UNIQUE(org,idem),UNIQUE(org,media,task));
CREATE UNIQUE INDEX IF NOT EXISTS active ON calls(account) WHERE state IN ('acceptance_unknown','running','collecting');
CREATE UNIQUE INDEX IF NOT EXISTS job_identity ON calls(account,media,job) WHERE job<>'';
CREATE INDEX IF NOT EXISTS queue ON calls(account,state,seq);
CREATE TABLE IF NOT EXISTS website_receipts(
 call_id TEXT PRIMARY KEY REFERENCES calls(id),thread_hash TEXT NOT NULL,
 job_hash TEXT NOT NULL,receipt_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outputs(
 call_id TEXT NOT NULL REFERENCES calls(id),slot INTEGER NOT NULL,mime TEXT NOT NULL,size INTEGER NOT NULL,sha TEXT NOT NULL,
 content BLOB,PRIMARY KEY(call_id,slot));
CREATE TABLE IF NOT EXISTS image_sources(
 child TEXT PRIMARY KEY REFERENCES calls(id),parent TEXT NOT NULL,slot INTEGER NOT NULL,sha TEXT NOT NULL,
 FOREIGN KEY(parent,slot) REFERENCES outputs(call_id,slot));
CREATE TABLE IF NOT EXISTS project_inputs(
 child TEXT PRIMARY KEY REFERENCES calls(id),revision TEXT NOT NULL,artifact TEXT NOT NULL,sha TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS project_references(
 child TEXT NOT NULL REFERENCES project_inputs(child),position INTEGER NOT NULL,
 artifact TEXT NOT NULL,sha TEXT NOT NULL,PRIMARY KEY(child,position));
`

// Open opens one persistent database. All read/modify/write sequences acquire
// an immediate transaction, including across independent worker processes.
func Open(ctx context.Context, path string) (*Store, error) {
	if path == "" {
		return nil, ErrInvalid
	}
	abs, err := filepath.Abs(path)
	if err != nil {
		return nil, err
	}
	if err = os.MkdirAll(filepath.Dir(abs), 0700); err != nil {
		return nil, err
	}
	f, err := os.OpenFile(abs, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	if err = f.Close(); err != nil {
		return nil, err
	}
	p := filepath.ToSlash(abs)
	if !strings.HasPrefix(p, "/") {
		p = "/" + p
	}
	u := url.URL{Scheme: "file", Path: p, RawQuery: "_txlock=immediate&_pragma=busy_timeout(10000)&_pragma=foreign_keys(1)&_pragma=synchronous(FULL)"}
	db, err := sql.Open("sqlite", u.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	if _, err = db.ExecContext(ctx, schema); err != nil {
		db.Close()
		return nil, err
	}
	return &Store{db}, nil
}
func (s *Store) Close() error { return s.db.Close() }
func (s *Store) write(ctx context.Context, fn func(*sql.Tx) error) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if err = fn(tx); err != nil {
		return err
	}
	return tx.Commit()
}

// SetGrant is for trusted account administration only. Revoking one medium
// does not cancel the other. Old queued intents never inherit a new grant.
func (s *Store) SetGrant(ctx context.Context, org, account string, m Media, on bool) error {
	return s.setGrant(ctx, org, account, m, on, true)
}

// SetBoundGrant cannot provision a new account, even if the original binding
// disappears between controller verification and the write transaction.
func (s *Store) SetBoundGrant(ctx context.Context, sc Scope, account string, m Media, on bool) error {
	if !sc.valid() || !strings.HasPrefix(account, "muse_") || !digest.MatchString(strings.TrimPrefix(account, "muse_")) {
		return ErrInvalid
	}
	return s.setGrant(ctx, sc.Org, account, m, on, false)
}

func (s *Store) setGrant(ctx context.Context, org, account string, m Media, on, provision bool) error {
	if !valid(org, account) || !m.valid() {
		return ErrInvalid
	}
	return s.write(ctx, func(tx *sql.Tx) error {
		if on && provision {
			if _, err := tx.Exec("INSERT OR IGNORE INTO accounts VALUES(?,?)", org, account); err != nil {
				return err
			}
		}
		var n int
		if err := tx.QueryRow("SELECT count(*) FROM accounts WHERE org=? AND account=?", org, account).Scan(&n); err != nil {
			return err
		}
		if n != 1 {
			return ErrAccess
		}
		_, err := tx.Exec(`INSERT INTO grants VALUES(?,?,?,1) ON CONFLICT(account,media) DO UPDATE SET enabled=excluded.enabled,epoch=epoch+1 WHERE enabled<>excluded.enabled`, account, m, on)
		if err != nil || on {
			return err
		}
		// A committed manifest proves generation has ended. Revocation
		// prevents the reader from recording an interrupted transfer, so
		// release that slot here without touching running or unknown jobs.
		if _, err = tx.ExecContext(ctx, `UPDATE calls SET state=?,reason='collection_failed'
 WHERE account=? AND media=? AND state=? AND accepted=1 AND job<>''
 AND EXISTS (SELECT 1 FROM outputs WHERE call_id=calls.id)`, Incomplete, account, m, Collecting); err != nil {
			return err
		}
		_, err = tx.Exec("UPDATE calls SET state='cancelled',accepted=0,reason='revoked' WHERE account=? AND media=? AND state='queued'", account, m)
		if err == nil && m == Image {
			_, err = tx.ExecContext(ctx, `UPDATE calls SET state='cancelled',accepted=0,reason='revoked'
 WHERE account=? AND state='queued' AND id IN (SELECT child FROM image_sources)`, account)
		}
		return err
	})
}
func epoch(tx *sql.Tx, org, account string, m Media) (int64, error) {
	var v int64
	err := tx.QueryRow("SELECT epoch FROM grants JOIN accounts USING(account) WHERE org=? AND account=? AND media=? AND enabled=1", org, account, m).Scan(&v)
	if errors.Is(err, sql.ErrNoRows) {
		return 0, ErrAccess
	}
	return v, err
}
func authorized(tx *sql.Tx, scope Scope, c Call) error {
	v, err := epoch(tx, scope.Org, c.Account, c.Media)
	if err != nil {
		return err
	}
	if v != c.epoch {
		return ErrAccess
	}
	return nil
}

type queryer interface {
	QueryRowContext(context.Context, string, ...any) *sql.Row
}

func lookup(ctx context.Context, q queryer, sc Scope, field, value string) (Call, error) {
	if !sc.valid() || !valid(value) {
		return Call{}, ErrInvalid
	}
	var c Call
	err := q.QueryRowContext(ctx, `SELECT id,idem,account,media,state,accepted,job,reason,epoch,fingerprint FROM calls WHERE org=? AND project=? AND actor=? AND `+field+"=?", sc.Org, sc.Project, sc.User, value).Scan(&c.ID, &c.Key, &c.Account, &c.Media, &c.State, &c.Accepted, &c.Job, &c.Reason, &c.epoch, &c.fingerprint)
	if errors.Is(err, sql.ErrNoRows) {
		return Call{}, ErrMissing
	}
	return c, err
}
func (s *Store) Get(ctx context.Context, sc Scope, id string) (Call, error) {
	return lookup(ctx, s.db, sc, "id", id)
}
func (s *Store) ByKey(ctx context.Context, sc Scope, key string) (Call, error) {
	return lookup(ctx, s.db, sc, "idem", key)
}

func (s *Store) Enqueue(ctx context.Context, r Request) (Call, error) {
	return s.enqueue(ctx, r, 0)
}

// EnqueueAtEpoch binds admission to the grant observed before host lookups.
func (s *Store) EnqueueAtEpoch(ctx context.Context, r Request, expected int64) (Call, error) {
	if expected <= 0 {
		return Call{}, ErrAccess
	}
	return s.enqueue(ctx, r, expected)
}

func (s *Store) enqueue(ctx context.Context, r Request, expected int64) (Call, error) {
	if err := r.check(); err != nil {
		return Call{}, err
	}
	var c Call
	err := s.write(ctx, func(tx *sql.Tx) error {
		if expected != 0 {
			current, err := epoch(tx, r.Org, r.Account, r.Media)
			if err != nil {
				return err
			}
			if current != expected {
				return ErrAccess
			}
		}
		old, e := lookup(ctx, tx, r.Scope, "idem", r.Key)
		if e == nil {
			if old.fingerprint != r.fingerprint() {
				return ErrConflict
			}
			c = old
			return nil
		}
		if !errors.Is(e, ErrMissing) {
			return e
		}
		v, e := epoch(tx, r.Org, r.Account, r.Media)
		if e != nil {
			return e
		}
		if _, e = loadSource(ctx, tx, r); e != nil {
			return e
		}
		id := "muse_" + rand.Text()
		res, e := tx.Exec(`INSERT INTO calls(id,org,project,actor,idem,task,account,media,epoch,fingerprint,state)
 VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO NOTHING`, id, r.Org, r.Project, r.User, r.Key, r.DomainTask, r.Account, r.Media, v, r.fingerprint(), Queued)
		if e != nil {
			return e
		}
		n, e := res.RowsAffected()
		if e != nil {
			return e
		}
		if n != 1 {
			return ErrConflict
		}
		if p := r.Import; p != nil {
			if _, e = tx.ExecContext(ctx, "INSERT INTO project_inputs(child,revision,artifact,sha) VALUES(?,?,?,?)", id, p.Revision, p.Artifact, p.SHA256); e != nil {
				return e
			}
			for pos, ref := range p.References {
				if _, e = tx.ExecContext(ctx, "INSERT INTO project_references(child,position,artifact,sha) VALUES(?,?,?,?)", id, pos, ref.Artifact, ref.SHA256); e != nil {
					return e
				}
			}
		}
		if src := r.Source; src != nil {
			if _, e = tx.ExecContext(ctx, "INSERT INTO image_sources(child,parent,slot,sha) VALUES(?,?,?,?)", id, src.ID, src.Slot, src.SHA256); e != nil {
				return e
			}
		}
		c, e = lookup(ctx, tx, r.Scope, "id", id)
		return e
	})
	if err != nil {
		return Call{}, err
	}
	return c, nil
}

// Claim grants the only handoff for this intent. A crash immediately after
// commit is indistinguishable from a lost reply, so start in Unknown.
func (s *Store) Claim(ctx context.Context, r Request) (Call, error) {
	c, _, err := s.claim(ctx, r, nil, nil)
	return c, err
}

// ClaimSource returns the exact original only to the worker that committed
// the handoff. A failed or repeated claim never yields source bytes.
func (s *Store) ClaimSource(ctx context.Context, r Request) (Call, []byte, error) {
	if r.Source == nil {
		return Call{}, nil, ErrInvalid
	}
	return s.claim(ctx, r, nil, nil)
}

type ReferenceData struct {
	Artifact string
	Data     []byte
}

// ClaimImport requires the verified bytes again at handoff, never at recovery.
func (s *Store) ClaimImport(ctx context.Context, r Request, data []byte, refs ...ReferenceData) (Call, error) {
	if r.Import == nil {
		return Call{}, ErrInvalid
	}
	c, _, err := s.claim(ctx, r, data, refs)
	return c, err
}

func (s *Store) claim(ctx context.Context, r Request, data []byte, refs []ReferenceData) (Call, []byte, error) {
	if err := r.check(); err != nil {
		return Call{}, nil, err
	}
	if p := r.Import; p != nil {
		if len(refs) != len(p.References) || (p.Artifact == "" && len(data) != 0) ||
			(p.Artifact != "" && (len(data) == 0 || hash(data) != p.SHA256)) {
			return Call{}, nil, ErrIntegrity
		}
		for i, ref := range refs {
			if ref.Artifact != p.References[i].Artifact || len(ref.Data) == 0 || hash(ref.Data) != p.References[i].SHA256 {
				return Call{}, nil, ErrIntegrity
			}
		}
	}
	var c Call
	var source []byte
	err := s.write(ctx, func(tx *sql.Tx) error {
		old, e := lookup(ctx, tx, r.Scope, "idem", r.Key)
		if e != nil {
			return e
		}
		if old.fingerprint != r.fingerprint() {
			return ErrConflict
		}
		if old.State != Queued {
			return ErrState
		}
		if e = authorized(tx, r.Scope, old); e != nil {
			return e
		}
		var head string
		e = tx.QueryRow(`SELECT id FROM calls WHERE account=? AND state IN ('queued','acceptance_unknown','running','collecting') ORDER BY (state='queued'),seq LIMIT 1`, r.Account).Scan(&head)
		if e != nil {
			return e
		}
		if head != old.ID {
			return ErrBusy
		}
		source, e = loadSource(ctx, tx, r)
		if e != nil {
			return e
		}
		if _, e = tx.ExecContext(ctx, "UPDATE calls SET state=?,reason='submission_unknown' WHERE id=?", Unknown, head); e != nil {
			return e
		}
		c, e = lookup(ctx, tx, r.Scope, "id", head)
		return e
	})
	if err != nil {
		return Call{}, nil, err
	}
	return c, source, nil
}

// ImageSource identifies an immutable output in the same local ledger.
type ImageSource struct {
	ID     string `json:"id"`
	Slot   int    `json:"slot"`
	SHA256 string `json:"sha256"`
}

func loadSource(ctx context.Context, tx *sql.Tx, r Request) ([]byte, error) {
	src := r.Source
	if src == nil {
		return nil, nil
	}
	parent, err := lookup(ctx, tx, r.Scope, "id", src.ID)
	if err != nil {
		return nil, err
	}
	if parent.Media != Image || parent.Account != r.Account || parent.State != Succeeded {
		return nil, ErrInvalid
	}
	if err = authorized(tx, r.Scope, parent); err != nil {
		return nil, err
	}
	meta, data, err := readSlot(ctx, tx, r.Scope, src.ID, src.Slot)
	if err != nil {
		return nil, err
	}
	if !meta.valid(Image) || meta.SHA256 != src.SHA256 || !meta.matches(data) {
		return nil, ErrIntegrity
	}
	return data, nil
}
