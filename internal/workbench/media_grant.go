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

	client, scope := desktopClient(sc, socket)
	data, _ := json.Marshal(map[string]string{"scope": scope})
	req, err := http.NewRequestWithContext(ctx, "POST", "http://controller/status", bytes.NewReader(data))
	if err != nil {
		return core.ErrAccess
	}
	res, err := client.Do(req)
	if err != nil {
		return core.ErrAccess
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
		!sessionID.MatchString(st.Revision) || !sessionID.MatchString(st.VerificationID) ||
		db.VerifyDesktopOwner(ctx, sc, account, st.Proof) != nil {
		return core.ErrAccess
	}
	return db.SetBoundGrant(ctx, sc, account, media, true)
}
