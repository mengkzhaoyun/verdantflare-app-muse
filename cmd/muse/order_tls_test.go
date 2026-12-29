package main

import (
	"crypto/tls"
	"crypto/x509"
	"encoding/pem"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/workbench"
)

func TestOrderTLS(t *testing.T) {
	const host = "127.0.0.1"
	for _, k := range []string{"MUSE_ORDER_TLS_PORT", "MUSE_ORDER_TLS_CERT", "MUSE_ORDER_TLS_KEY"} {
		t.Setenv(k, "")
	}
	if l, e := orderListener(host); l != nil || e != nil {
		t.Fatal("unexpected default listener")
	}
	ref := httptest.NewTLSServer(nil)
	defer ref.Close()
	pair := ref.TLS.Certificates[0]
	key, err := x509.MarshalPKCS8PrivateKey(pair.PrivateKey)
	if err != nil {
		t.Fatal(err)
	}
	write := func(name, kind string, data []byte) string {
		path := filepath.Join(t.TempDir(), name)
		if err := os.WriteFile(path, pem.EncodeToMemory(&pem.Block{Type: kind, Bytes: data}), 0600); err != nil {
			t.Fatal(err)
		}
		return path
	}
	cert := write("cert.pem", "CERTIFICATE", pair.Certificate[0])
	private := write("key.pem", "PRIVATE KEY", key)
	_, port, err := net.SplitHostPort(ref.Listener.Addr().String())
	if err != nil {
		t.Fatal(err)
	}
	reject := func() {
		t.Helper()
		if l, e := orderListener(host); e == nil || l != nil {
			t.Fatal("accepted invalid TLS configuration")
		}
	}
	t.Setenv("MUSE_ORDER_TLS_CERT", cert)
	reject()
	t.Setenv("MUSE_ORDER_TLS_KEY", private)
	for _, p := range []string{"", "0", "0001", "65536", port} {
		t.Setenv("MUSE_ORDER_TLS_PORT", p)
		reject()
	}
	ref.Close()
	t.Setenv("MUSE_ORDER_TLS_KEY", cert)
	reject()
	t.Setenv("MUSE_ORDER_TLS_KEY", private)
	l, err := orderListener(host)
	if err != nil {
		t.Fatal(err)
	}
	plain, secure := workbench.SplitOrderTransport(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(204) }))
	s := &http.Server{Handler: secure, ReadHeaderTimeout: time.Second}
	done := make(chan error, 1)
	go func() { done <- s.Serve(l) }()
	defer func() { s.Close(); <-done }()
	roots := x509.NewCertPool()
	roots.AddCert(ref.Certificate())
	client := &http.Client{Timeout: 3 * time.Second, Transport: &http.Transport{TLSClientConfig: &tls.Config{RootCAs: roots}}}
	defer client.CloseIdleConnections()
	for _, tc := range []struct {
		method, path      string
		httpCode, tlsCode int
	}{
		{"GET", "/health", 204, 404}, {"GET", "/ready", 204, 404}, {"POST", "/v1/budget", 204, 404},
		{"GET", "/v1/capabilities", 204, 404}, {"POST", "/v1/calls", 404, 204},
		{"GET", "/v1/calls/id/result", 404, 204}, {"GET", "/v1/calls/by-idempotency/key", 404, 204},
		{"GET", "/v1/calls-other", 404, 404}, {"POST", "/internal/muse/collect", 404, 404},
		{"POST", "/v1/desktop/check", 404, 404},
	} {
		req := httptest.NewRequest(tc.method, tc.path, nil)
		w := httptest.NewRecorder()
		plain.ServeHTTP(w, req)
		if w.Code != tc.httpCode {
			t.Fatal("plain", tc.path, w.Code)
		}
		w = httptest.NewRecorder()
		secure.ServeHTTP(w, req)
		if w.Code != 404 {
			t.Fatal("missing TLS", tc.path)
		}
		out, e := http.NewRequest(tc.method, "https://"+l.Addr().String()+tc.path, nil)
		if e != nil {
			t.Fatal(e)
		}
		resp, e := client.Do(out)
		if e != nil {
			t.Fatal(e)
		}
		resp.Body.Close()
		if resp.StatusCode != tc.tlsCode {
			t.Fatal("secure", tc.path, resp.StatusCode)
		}
	}
}
