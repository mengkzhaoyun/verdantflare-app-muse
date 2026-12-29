package workbench

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// ManageMediaGrant is restricted to the local administrator command. No HTTP
// handler or browser action may use it to grant access on sign-in.
func ManageMediaGrant(ctx context.Context, db *core.Store, sc core.Scope, account string, media core.Media, action string) error {
	return manageMediaGrant(ctx, db, sc, account, media, action, desktopSocket())
}

func manageMediaGrant(ctx context.Context, db *core.Store, sc core.Scope, account string, media core.Media, action, socket string) error {
	if media != core.Image && media != core.Video {
		return core.ErrInvalid
	}
	if action == "revoke" {
		return db.SetBoundGrant(ctx, sc, account, media, false)
	}
	if action != "enable" || socket == "" {
		return core.ErrInvalid
	}

	if account == "" {
		return core.ErrAccess
	}
	if _, err := verifiedInstallationAccount(ctx, db, sc, account, socket); err != nil {
		return err
	}
	return db.SetBoundGrant(ctx, sc, account, media, true)
}

// InstallationAccount is only for the local installation process. It cannot
// register a new account, confirm a candidate or grant either medium.
func InstallationAccount(ctx context.Context, db *core.Store, sc core.Scope, configured string) (string, error) {
	return verifiedInstallationAccount(ctx, db, sc, configured, desktopSocket())
}

func verifiedInstallationAccount(ctx context.Context, db *core.Store, sc core.Scope, configured, socket string) (string, error) {
	if socket == "" {
		return "", core.ErrAccess
	}
	client, scope := desktopClient(sc, socket)
	data, _ := json.Marshal(map[string]string{"scope": scope})
	req, err := http.NewRequestWithContext(ctx, "POST", "http://controller/installation", bytes.NewReader(data))
	if err != nil {
		return "", core.ErrAccess
	}
	res, err := client.Do(req)
	if err != nil {
		return "", core.ErrAccess
	}
	defer res.Body.Close()
	var st struct {
		desktopState
		Proof          string `json:"account_proof"`
		VerificationID string `json:"verification_id"`
	}
	dec := json.NewDecoder(io.LimitReader(res.Body, 2048))
	if res.StatusCode != http.StatusOK || dec.Decode(&st) != nil || dec.Decode(new(any)) != io.EOF ||
		!st.Open || !st.Proxy || st.State != "verified" || st.Checked <= 0 || !sessionID.MatchString(st.Session) ||
		!sessionID.MatchString(st.Revision) || !sessionID.MatchString(st.VerificationID) {
		return "", core.ErrAccess
	}
	account, err := db.BoundDesktopAccount(ctx, sc, st.Proof)
	if err != nil || configured != "" && configured != account {
		return "", core.ErrAccess
	}
	return account, nil
}
