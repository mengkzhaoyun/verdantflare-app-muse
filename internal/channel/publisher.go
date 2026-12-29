package channel

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/json"
	"io"
	"net/http"
	"strconv"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"gopkg.in/yaml.v3"
)

// CatalogPublisher has one owner, one private lease and no execution rights.
// Every refresh replaces the lease on both keys in the same etcd transaction.
type CatalogPublisher struct {
	discovery        Discovery
	client           *http.Client
	status, instance string
	entry            instanceRecord
	lease, revision  int64
}

func NewCatalogPublisher(d Discovery, sc core.Scope, version string, manifest io.Reader) (*CatalogPublisher, error) {
	if _, err := d.Registration(sc, version); err != nil || manifest == nil {
		return nil, core.ErrInvalid
	}
	data, err := io.ReadAll(io.LimitReader(manifest, 65537))
	if err != nil || len(data) > 65536 {
		return nil, core.ErrInvalid
	}
	var chart struct {
		Schema       int                  `yaml:"schema_version"`
		ID           string               `yaml:"channel_id"`
		Name         string               `yaml:"channel_name"`
		Version      string               `yaml:"version"`
		Capabilities []DesktopDeclaration `yaml:"capabilities"`
	}
	dec := yaml.NewDecoder(bytes.NewReader(data))
	dec.KnownFields(true)
	if dec.Decode(&chart) != nil || dec.Decode(new(any)) != io.EOF || chart.Schema != 1 || chart.ID != "muse" || chart.Name != "Muse" || chart.Version != version || len(chart.Capabilities) == 0 {
		return nil, core.ErrInvalid
	}
	for _, row := range chart.Capabilities {
		if row.State != "catalog_only" && row.State != "disabled" {
			return nil, core.ErrInvalid
		}
	}
	snapshot := DesktopRegistration{Channel: "muse", LeaseValid: true, Capabilities: chart.Capabilities}
	if len(declared(snapshot, core.Image))+len(declared(snapshot, core.Video)) != len(chart.Capabilities) {
		return nil, core.ErrInvalid
	}
	prefix := "/verdantflare/channels/v1/" + d.ScopeID + "/muse/"
	return &CatalogPublisher{discovery: d, client: privateClient(), status: prefix + "status", instance: prefix + "instances/" + rand.Text(),
		entry: instanceRecord{Schema: 1, Service: "muse", Version: version, Origin: museOrigin, Capabilities: chart.Capabilities}}, nil
}

func (p *CatalogPublisher) revoke(token string, id int64) {
	if id == 0 {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if token == "" {
		token = p.discovery.authenticate(ctx, p.client)
	}
	if token != "" {
		p.discovery.post(ctx, p.client, "lease/revoke", token, map[string]string{"ID": strconv.FormatInt(id, 10)}, &struct{}{})
	}
}

func (p *CatalogPublisher) publish(ctx context.Context) error {
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()
	token := p.discovery.authenticate(ctx, p.client)
	if token == "" {
		return core.ErrAccess
	}
	var grant struct {
		ID     int64 `json:"ID,string"`
		TTL    int64 `json:"TTL,string"`
		Header struct {
			Revision int64 `json:"revision,string"`
		} `json:"header"`
	}
	if !p.discovery.post(ctx, p.client, "lease/grant", token, map[string]string{"TTL": "45"}, &grant) || grant.ID == 0 || grant.ID == p.lease || grant.TTL != 45 || grant.Header.Revision <= 0 {
		return core.ErrState
	}
	if p.entry.Generation == 0 {
		p.entry.Generation = grant.Header.Revision
	}
	compare := func(key string) any {
		return map[string]any{"key": []byte(key), "target": "MOD", "result": "EQUAL", "mod_revision": strconv.FormatInt(p.revision, 10)}
	}
	put := func(key string, v any) any {
		data, _ := json.Marshal(v)
		return map[string]any{"request_put": map[string]any{"key": []byte(key), "value": data, "lease": strconv.FormatInt(grant.ID, 10)}}
	}
	status := map[string]any{"state": "enabled", "reason_code": "catalog_only", "observed_at": time.Now().UTC(), "revision": grant.Header.Revision}
	txn := map[string]any{"compare": []any{compare(p.status), compare(p.instance)}, "success": []any{put(p.instance, p.entry), put(p.status, status)}}
	var result struct {
		Succeeded bool `json:"succeeded"`
		Header    struct {
			Revision int64 `json:"revision,string"`
		} `json:"header"`
	}
	if !p.discovery.post(ctx, p.client, "kv/txn", token, txn, &result) || !result.Succeeded || result.Header.Revision <= p.revision {
		p.revoke(token, grant.ID)
		return core.ErrConflict
	}
	previous := p.lease
	p.lease, p.revision = grant.ID, result.Header.Revision
	p.revoke(token, previous)
	return nil
}

// Run stops on loss of ownership or an ambiguous write. Recovery and login
// remain available even if publication stops. Never take over another lease.
func (p *CatalogPublisher) Run(ctx context.Context, ready func(context.Context) error) error {
	defer p.client.CloseIdleConnections()
	defer func() { p.revoke("", p.lease) }()
	ticker := time.NewTicker(15 * time.Second)
	defer ticker.Stop()
	for {
		if ctx.Err() != nil {
			return nil
		}
		if err := ready(ctx); err != nil {
			return err
		}
		if err := p.publish(ctx); err != nil {
			return err
		}
		select {
		case <-ctx.Done():
			return nil
		case <-ticker.C:
		}
	}
}
