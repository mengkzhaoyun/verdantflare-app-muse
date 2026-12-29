package workbench

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"path/filepath"
	"regexp"
	"time"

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
