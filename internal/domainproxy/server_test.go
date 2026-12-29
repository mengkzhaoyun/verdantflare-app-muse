package domainproxy

import (
	"context"
	"path/filepath"
	"testing"
)

func TestPrivateListenerRefusesInvalidInstallation(t *testing.T) {
	for _, key := range []string{"LOOKUP", "INPUT", "FRAME", "ORIGINAL", "COLLECT"} {
		t.Setenv("MUSE_PROXY_"+key+"_PORT", "")
	}
	t.Setenv("MUSE_PROXY_PORT", "9443")
	t.Setenv("MUSE_PROXY_INPUT_PORT", "8912")
	t.Setenv("MUSE_PROXY_DOMAIN", "image")
	root := t.TempDir()
	cert := filepath.Join(root, "tls.crt")
	t.Setenv("MUSE_PROXY_CERT", cert)
	t.Setenv("MUSE_PROXY_KEY", filepath.Join(root, "tls.key"))
	for _, host := range []string{"0.0.0.0", "::", "127.0.0.1:9443", "example.invalid", "203.0.113.1"} {
		t.Setenv("MUSE_PROXY_BIND", host)
		if Serve(context.Background()) != errProxy {
			t.Fatal("invalid address accepted")
		}
	}
	t.Setenv("MUSE_PROXY_BIND", "127.0.0.1")
	for _, key := range []string{"", "relative", cert} {
		t.Setenv("MUSE_PROXY_KEY", key)
		if Serve(context.Background()) != errProxy {
			t.Fatal("invalid key path accepted")
		}
	}
}
