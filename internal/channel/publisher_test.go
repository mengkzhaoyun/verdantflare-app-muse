package channel

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

const catalogManifest = `schema_version: 1
channel_id: muse
channel_name: Muse
version: "0.1.13"
capabilities:
- capability_id: image.generate.muse-image-2
  type: image
  model_id: muse-image-2
  operation: image.generate
  execution_state: catalog_only
- capability_id: video.generate.muse-video-2
  type: video
  model_id: muse-video-2
  operation: video.generate
  execution_state: catalog_only
`

func catalogFixture(data string) (*CatalogPublisher, error) {
	d := Discovery{Endpoint: "https://" + registryHost, ScopeID: "test", Username: "catalog", Password: rand.Text()}
	return NewCatalogPublisher(d, core.Scope{Org: "org", User: "user", Project: "project"}, "0.1.13", strings.NewReader(data))
}

func TestPublisherManifest(t *testing.T) {
	if _, err := catalogFixture(catalogManifest); err != nil {
		t.Fatal(err)
	}
	for _, value := range []string{"", strings.Split(catalogManifest, "capabilities:")[0] + "capabilities: []", catalogManifest + "---\nother: true", strings.Repeat(" ", 65537) + catalogManifest} {
		if _, err := catalogFixture(value); err == nil {
			t.Fatal("invalid declaration")
		}
	}
	for _, pair := range [][2]string{{"0.1.13", "0.1.14"}, {"catalog_only", "enabled"}, {"catalog_only", "adapter_connected_unverified"}, {"type: video", "type: audio"}, {"muse-video-2", "other"}, {"video.generate.muse-video-2", "image.generate.muse-image-2"}, {"channel_id: muse", "channel_id: other"}} {
		if _, err := catalogFixture(strings.ReplaceAll(catalogManifest, pair[0], pair[1])); err == nil {
			t.Fatal("accepted", pair)
		}
	}
}

func TestPublisherConflict(t *testing.T) {
	p, err := catalogFixture(catalogManifest)
	if err != nil {
		t.Fatal(err)
	}
	var revoked string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		enc := json.NewEncoder(w)
		switch r.URL.Path {
		case "/v3/auth/authenticate":
			enc.Encode(map[string]string{"token": "local"})
		case "/v3/lease/grant":
			enc.Encode(map[string]any{"header": map[string]string{"revision": "82"}, "ID": "20", "TTL": "45"})
		case "/v3/kv/txn":
			enc.Encode(map[string]bool{"succeeded": false})
		case "/v3/lease/revoke":
			var q map[string]string
			json.NewDecoder(r.Body).Decode(&q)
			revoked = q["ID"]
			enc.Encode(map[string]string{})
		default:
			t.Error("unexpected route")
		}
	}))
	defer server.Close()
	p.discovery.Endpoint = server.URL
	if p.publish(t.Context()) != core.ErrConflict || revoked != "20" || p.lease != 0 {
		t.Fatal("conflict not isolated")
	}
}

// Only a fresh, disposable loopback etcd created by the local test harness.
func TestPublisherLocalEtcd(t *testing.T) {
	binary := os.Getenv("MUSE_TEST_ETCD_BINARY")
	if binary == "" {
		t.Skip("requires local etcd binary")
	}
	reserve := func() net.Listener {
		ln, err := net.Listen("tcp4", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		return ln
	}
	a, b := reserve(), reserve()
	origin, peer := "http://"+a.Addr().String(), "http://"+b.Addr().String()
	name := "muse-" + rand.Text()
	cmd := exec.CommandContext(t.Context(), binary, "--data-dir", t.TempDir(), "--name", name, "--initial-cluster", name+"="+peer,
		"--listen-client-urls", origin, "--advertise-client-urls", origin, "--listen-peer-urls", peer, "--initial-advertise-peer-urls", peer,
		"--initial-cluster-token", rand.Text(), "--log-level", "error")
	cmd.Env = []string{"PATH=/usr/bin:/bin"}
	cmd.Stderr = os.Stderr
	a.Close()
	b.Close()
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	defer func() { cmd.Process.Signal(os.Interrupt); cmd.Wait() }()
	client := privateClient()
	defer client.CloseIdleConnections()
	for i := 0; ; i++ {
		if i == 100 {
			t.Fatal("local etcd unavailable")
		}
		res, e := client.Post(origin+"/v3/cluster/member/list", "application/json", strings.NewReader("{}"))
		if e == nil {
			body, _ := io.ReadAll(io.LimitReader(res.Body, 16384))
			res.Body.Close()
			if res.StatusCode == 200 && strings.Contains(string(body), name) {
				break
			}
		}
		time.Sleep(100 * time.Millisecond)
	}
	p, err := catalogFixture(catalogManifest)
	if err != nil {
		t.Fatal(err)
	}
	d := &p.discovery
	d.Endpoint = origin
	d.Username = "root"
	ctx := t.Context()
	writer := *d
	writer.Username, writer.Password = "catalog-writer", rand.Text()
	reader := *d
	reader.Username, reader.Password = "catalog-reader", rand.Text()
	for _, req := range []struct {
		path string
		body map[string]string
	}{
		{"auth/user/add", map[string]string{"name": "root", "password": d.Password}},
		{"auth/user/grant", map[string]string{"user": "root", "role": "root"}},
		{"auth/role/add", map[string]string{"name": writer.Username}},
		{"auth/role/add", map[string]string{"name": reader.Username}},
		{"auth/user/add", map[string]string{"name": writer.Username, "password": writer.Password}},
		{"auth/user/add", map[string]string{"name": reader.Username, "password": reader.Password}},
		{"auth/user/grant", map[string]string{"user": writer.Username, "role": writer.Username}},
		{"auth/user/grant", map[string]string{"user": reader.Username, "role": reader.Username}},
	} {
		if !d.post(ctx, p.client, req.path, "", req.body, &struct{}{}) {
			t.Fatal(req.path)
		}
	}
	prefix := strings.TrimSuffix(p.status, "status")
	for role, perm := range map[string]string{reader.Username: "READ", writer.Username: "READWRITE"} {
		arg := map[string]any{"name": role, "perm": map[string]any{"permType": perm, "key": []byte(prefix), "range_end": []byte(strings.TrimSuffix(prefix, "/") + "0")}}
		if !d.post(ctx, p.client, "auth/role/grant", "", arg, &struct{}{}) {
			t.Fatal("role grant")
		}
	}
	if !d.post(ctx, p.client, "auth/enable", "", map[string]string{}, &struct{}{}) {
		t.Fatal("enable auth")
	}
	restricted, _ := catalogFixture(catalogManifest)
	restricted.discovery = reader
	if restricted.publish(ctx) == nil {
		t.Fatal("reader published")
	}
	*d = writer
	if err = p.publish(ctx); err != nil {
		t.Fatal("first", err)
	}
	defer func() { p.revoke("", p.lease) }()
	verify := func(want bool) {
		t.Helper()
		v := reader.read(ctx, p.client, p.entry.Version)
		if v.LeaseValid != want || want && len(v.Capabilities) != 2 {
			t.Fatal("lease mismatch", want)
		}
	}
	verify(true)
	other, _ := catalogFixture(catalogManifest)
	other.discovery = *d
	if other.publish(ctx) != core.ErrConflict {
		t.Fatal("second owner")
	}
	verify(true)
	old, rev := p.lease, p.revision
	if err = p.publish(ctx); err != nil || old == p.lease || rev >= p.revision {
		t.Fatal("refresh", err)
	}
	verify(true)
	t.Log("waiting for the unrefreshed lease to expire")
	time.Sleep(46 * time.Second)
	verify(false)
	if err = p.publish(ctx); err != core.ErrConflict {
		t.Fatal("expired owner reacquired lease")
	}
	next, _ := catalogFixture(catalogManifest)
	next.discovery = *d
	run, cancel := context.WithCancel(ctx)
	if err = next.publish(run); err != nil || next.entry.Generation <= p.entry.Generation {
		t.Fatal("restart", err)
	}
	verify(true)
	cancel()
	if err = next.Run(run, func(context.Context) error { return nil }); err != nil {
		t.Fatal(err)
	}
	verify(false)
}
