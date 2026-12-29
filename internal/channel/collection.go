package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"strconv"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// CollectionNotice can only address installed domain services.
type CollectionNotice func(context.Context, core.Call, int, string) error

func NewCollectionNotice(sc core.Scope, station string, bindings map[core.Media]TextReaderBinding, reserved ...string) (CollectionNotice, error) {
	if len(bindings) == 0 {
		return nil, nil
	}
	if !lookupID.MatchString(station) {
		return nil, core.ErrInvalid
	}
	fixed := make(map[core.Media]TextReaderBinding)
	seen := map[string]bool{}
	for _, token := range reserved {
		seen[token] = true
	}
	for media, b := range bindings {
		if !validReader(media, b) || seen[b.Token] {
			return nil, core.ErrInvalid
		}
		fixed[media] = b
		seen[b.Token] = true
	}
	client, err := domainClient()
	if err != nil {
		return nil, err
	}
	client.Timeout = 3 * time.Minute
	return func(ctx context.Context, call core.Call, slot int, id string) error {
		binding, ok := fixed[call.Media]
		if !ok || !lookupID.MatchString(call.ID) || slot < 0 || !lookupID.MatchString(id) {
			return core.ErrInvalid
		}
		raw, _ := json.Marshal([]string{string(call.Media), call.ID, strconv.Itoa(slot)})
		req, err := http.NewRequestWithContext(ctx, "POST", binding.Origin+"/internal/muse/collect", bytes.NewReader(raw))
		if err != nil {
			return core.ErrInvalid
		}
		for k, v := range map[string]string{"Authorization": "Bearer " + binding.Token, "X-Station-Id": station, "X-Organization-Id": sc.Org, "X-Project-Id": sc.Project, "X-User-Id": sc.User, "X-Request-Id": id, "Content-Type": "application/json"} {
			req.Header.Set(k, v)
		}
		resp, err := client.Do(req)
		if err != nil {
			return core.ErrAccess
		}
		defer resp.Body.Close()
		if resp.StatusCode != 204 || resp.Header.Get("Cache-Control") != "no-store" {
			return core.ErrAccess
		}
		return nil
	}, nil
}
