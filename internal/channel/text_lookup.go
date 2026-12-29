package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// TextReaderBinding is supplied by the installation, never by the order.
type TextReaderBinding struct{ Origin, Token string }

var lookupID = regexp.MustCompile("^[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}$")
var lookupOrigin = regexp.MustCompile("^(https://[a-zA-Z0-9][a-zA-Z0-9.-]*|http://127[.]0[.]0[.]1)(:[1-9][0-9]{0,4})?$")
var lookupToken = regexp.MustCompile("^[!-~]{32,512}$")
var lookupDigest = regexp.MustCompile("^[a-f0-9]{64}$")

// NewTextLookup supplies DesktopHost.Lookup. No credential or endpoint is
// selected by the prompt, task record or caller. A single domain may be enabled.
func NewTextLookup(sc core.Scope, account string, bindings map[core.Media]TextReaderBinding) (func(context.Context, Principal, string) (ProjectTask, error), error) {
	for _, v := range []string{sc.Org, sc.User, sc.Project, account} {
		if !lookupID.MatchString(v) {
			return nil, core.ErrInvalid
		}
	}
	fixed := make(map[core.Media]TextReaderBinding)
	for media, b := range bindings {
		u, err := url.Parse(b.Origin)
		if (media != core.Image && media != core.Video) || err != nil || !lookupOrigin.MatchString(b.Origin) || !lookupToken.MatchString(b.Token) {
			return nil, core.ErrInvalid
		}
		if port := u.Port(); port != "" {
			n, e := strconv.Atoi(port)
			if e != nil || n > 65535 {
				return nil, core.ErrInvalid
			}
		}
		for _, other := range fixed {
			if b.Token == other.Token {
				return nil, core.ErrInvalid
			}
		}
		fixed[media] = b
	}
	if len(fixed) == 0 {
		return nil, core.ErrInvalid
	}
	client := &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableCompression: true, MaxResponseHeaderBytes: 8192, IdleConnTimeout: 30 * time.Second}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
	return func(ctx context.Context, p Principal, id string) (ProjectTask, error) {
		var task ProjectTask
		b, ok := fixed[p.Media]
		if !ok || p.Scope != sc || !lookupID.MatchString(id) {
			return task, core.ErrAccess
		}
		fields := []string{"text-v1", sc.Org, sc.User, sc.Project, string(p.Media), account, id}
		data, _ := json.Marshal(fields)
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, b.Origin+"/internal/muse/text-intent", bytes.NewReader(data))
		if err != nil {
			return task, core.ErrInvalid
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", "Bearer "+b.Token)
		response, err := client.Do(req)
		if err != nil {
			return task, core.ErrAccess
		}
		defer response.Body.Close()
		if response.StatusCode != 200 || !slices.Equal(response.Header.Values("Content-Type"), []string{"application/json"}) || len(response.Header.Values("Content-Encoding")) != 0 {
			return task, core.ErrAccess
		}
		raw, err := io.ReadAll(io.LimitReader(response.Body, 8193))
		var pair []json.RawMessage
		var echo []string
		if err != nil || len(raw) > 8192 || json.Unmarshal(raw, &pair) != nil || len(pair) != 2 || json.Unmarshal(pair[0], &echo) != nil || !slices.Equal(echo, fields) {
			return task, core.ErrInvalid
		}
		in, err := decode(bytes.NewReader(pair[1]))
		if err != nil || in.Task != id || in.Account != account || in.Operation != "generate" || in.Model != "muse-"+string(p.Media)+"-2" || !lookupID.MatchString(in.Key) || !lookupDigest.MatchString(in.Digest) {
			return task, core.ErrConflict
		}
		task.Scope.Org, task.Scope.User, task.Scope.Project = sc.Org, sc.User, sc.Project
		task.Media, task.Kind, task.Purpose, task.Intent = p.Media, "text", "generate", in
		return task, nil
	}, nil
}
