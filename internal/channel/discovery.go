package channel

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

const (
	registryHost = "etcd.verdantflare-station.svc.cluster.local:2379"
	museOrigin   = "http://muse-channel.verdantflare-app.svc.cluster.local:8000"
)

type Discovery struct {
	Endpoint, ScopeID, Username, Password string
}

var discoveryScope = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

// Registration reads only the installed Muse prefix. No endpoint, identity or
// declaration comes from a task. Do not cache a positive lease across checks.
func (d Discovery) Registration(sc core.Scope, version string) (func(Principal) DesktopRegistration, error) {
	if (d.Endpoint != "http://"+registryHost && d.Endpoint != "https://"+registryHost) ||
		!discoveryScope.MatchString(d.ScopeID) || strings.TrimSpace(d.Username) == "" || d.Password == "" ||
		version == "" || sc.Org == "" || sc.User == "" || sc.Project == "" {
		return nil, core.ErrInvalid
	}
	client := privateClient()
	return func(p Principal) DesktopRegistration {
		if p.Scope != sc || (p.Media != core.Image && p.Media != core.Video) {
			return DesktopRegistration{}
		}
		ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
		defer cancel()
		return d.read(ctx, client, version)
	}, nil
}

func (d Discovery) post(ctx context.Context, client *http.Client, path, token string, in, out any) bool {
	body, err := json.Marshal(in)
	if err != nil {
		return false
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, d.Endpoint+"/v3/"+path, bytes.NewReader(body))
	if err != nil {
		return false
	}
	req.Header.Set("Content-Type", "application/json")
	if token != "" {
		req.Header.Set("Authorization", token)
	}
	res, err := client.Do(req)
	if err != nil {
		return false
	}
	defer res.Body.Close()
	if res.StatusCode != 200 || res.Header.Get("Content-Encoding") != "" {
		return false
	}
	const max = 2 << 20
	data, err := io.ReadAll(io.LimitReader(res.Body, max+1))
	if err != nil || len(data) > max {
		return false
	}
	obj, ok := budgetObject(data)
	return ok && obj["error"] == nil && obj["code"] == nil && json.Unmarshal(data, out) == nil
}

type instanceRecord struct {
	Schema       int                  `json:"schema_version"`
	Service      string               `json:"service_identity"`
	Version      string               `json:"version"`
	Origin       string               `json:"execution_url"`
	Generation   int64                `json:"generation"`
	Capabilities []DesktopDeclaration `json:"capabilities"`
}

func (d Discovery) read(ctx context.Context, client *http.Client, version string) DesktopRegistration {
	var empty DesktopRegistration
	token := d.authenticate(ctx, client)
	if token == "" {
		return empty
	}
	prefix := "/verdantflare/channels/v1/" + d.ScopeID + "/muse/"
	var response struct {
		More bool `json:"more"`
		KVs  []struct {
			Key   []byte `json:"key"`
			Value []byte `json:"value"`
			Lease string `json:"lease"`
		} `json:"kvs"`
	}
	// etcd's JSON gateway encodes bytes as base64 and int64 values as strings.
	if !d.post(ctx, client, "kv/range", token, map[string]any{"key": []byte(prefix), "range_end": []byte(strings.TrimSuffix(prefix, "/") + "0"), "limit": 512}, &response) ||
		response.More || len(response.KVs) > 512 {
		return empty
	}
	var status struct {
		State    string    `json:"state"`
		Observed time.Time `json:"observed_at"`
	}
	var current instanceRecord
	var lease, active string
	var conflict bool
	seen := map[string]bool{}
	for _, kv := range response.KVs {
		k := string(kv.Key)
		if seen[k] || !strings.HasPrefix(k, prefix) {
			return empty
		}
		seen[k] = true
		if _, ok := budgetObject(kv.Value); !ok {
			return empty
		}
		switch {
		case k == prefix+"status":
			if json.Unmarshal(kv.Value, &status) != nil {
				return empty
			}
			lease = kv.Lease
		case strings.HasPrefix(k, prefix+"instances/"):
			var record instanceRecord
			if !discoveryScope.MatchString(strings.TrimPrefix(k, prefix+"instances/")) ||
				json.Unmarshal(kv.Value, &record) != nil || record.Generation < 1 {
				return empty
			}
			if record.Generation > current.Generation {
				current, active, conflict = record, kv.Lease, false
			} else if record.Generation == current.Generation {
				conflict = true
			}
		}
	}
	id, err := strconv.ParseInt(lease, 10, 64)
	if err != nil || id == 0 || strconv.FormatInt(id, 10) != lease || active != lease || conflict || status.State != "enabled" ||
		current.Schema != 1 || current.Service != "muse" || current.Version != version || current.Origin != museOrigin ||
		current.Capabilities == nil || len(current.Capabilities) > 64 {
		return empty
	}
	var ttl struct {
		ID  string `json:"ID"`
		TTL int64  `json:"TTL,string"`
	}
	if !d.post(ctx, client, "lease/timetolive", token, map[string]string{"ID": lease}, &ttl) ||
		ttl.ID != lease || ttl.TTL <= 0 {
		return empty
	}
	if age := time.Since(status.Observed); age < 0 || age >= 5*time.Minute {
		return empty
	}
	return DesktopRegistration{Channel: "muse", LeaseValid: true, Capabilities: current.Capabilities}
}

func (d Discovery) authenticate(ctx context.Context, client *http.Client) string {
	var auth struct {
		Token string `json:"token"`
	}
	if !d.post(ctx, client, "auth/authenticate", "", map[string]string{"name": d.Username, "password": d.Password}, &auth) ||
		auth.Token == "" || len(auth.Token) > 16384 || strings.ContainsAny(auth.Token, " \r\n\t") {
		return ""
	}
	return auth.Token
}
