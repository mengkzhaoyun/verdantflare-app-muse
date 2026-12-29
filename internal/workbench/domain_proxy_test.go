package workbench

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/domainproxy"
)

// Each private Uvicorn process has its own TLS listener. All httptest listeners
// use the same local test root, never installed in the system trust store.
func proxyReader(t *testing.T, media core.Media, mode, origin string, stop func()) (string, func()) {
	t.Helper()
	ok := false
	defer func() {
		if !ok {
			stop()
		}
	}()
	roles := map[string]string{"lookup": "LOOKUP", "input": "INPUT", "frame": "FRAME", "notify": "COLLECT"}
	role := roles[mode]
	if role == "" || !strings.HasPrefix(origin, "http://127.0.0.1:") {
		t.Fatal("unexpected local reader")
	}
	upstream := strings.TrimPrefix(origin, "http://127.0.0.1:")
	s := httptest.NewUnstartedServer(nil)
	_, port, err := net.SplitHostPort(s.Listener.Addr().String())
	check(t, err)
	cfg := map[string]string{"MUSE_PROXY_DOMAIN": string(media), "MUSE_PROXY_PORT": port, "MUSE_PROXY_" + role + "_PORT": upstream}
	handler, err := domainproxy.New(func(k string) string { return cfg[k] })
	check(t, err)
	var hits atomic.Int32
	s.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		handler.ServeHTTP(w, r)
	})
	s.StartTLS()
	file := filepath.Join(t.TempDir(), "proxy.pem")
	check(t, os.WriteFile(file, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: s.Certificate().Raw}), 0600))
	t.Setenv("MUSE_DOMAIN_CA_FILE", file)
	ok = true
	return s.URL, func() {
		s.Close()
		stop()
		if hits.Load() == 0 {
			t.Error("unused TLS route", media, role)
		}
		t.Log("domain HTTPS", media, role, hits.Load())
	}
}

func testInputClient(t *testing.T) *http.Client {
	t.Helper()
	if os.Getenv("MUSE_TEST_DOMAIN_TLS") != "1" {
		return http.DefaultClient
	}
	roots := x509.NewCertPool()
	data, err := os.ReadFile(os.Getenv("MUSE_DOMAIN_CA_FILE"))
	check(t, err)
	if !roots.AppendCertsFromPEM(data) {
		t.Fatal("test certificate unavailable")
	}
	return &http.Client{Transport: &http.Transport{DisableKeepAlives: true, TLSClientConfig: &tls.Config{RootCAs: roots}}}
}

func trustOrderServer(t *testing.T, server *httptest.Server) {
	t.Helper()
	file := filepath.Join(t.TempDir(), "orders.pem")
	check(t, os.WriteFile(file, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: server.Certificate().Raw}), 0600))
	t.Setenv("MUSE_ORDER_CA_FILE", file)
}
