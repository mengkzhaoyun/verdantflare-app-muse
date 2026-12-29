package main

import (
	"github.com/verdantflarehub/verdantflare-app-muse/internal/domainproxy"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
)

func TestDomainProxyConfiguration(t *testing.T) {
	cfg := map[string]string{"MUSE_PROXY_DOMAIN": "image", "MUSE_PROXY_PORT": "8443", "MUSE_PROXY_INPUT_PORT": "9001"}
	get := func(key string) string { return cfg[key] }
	for _, key := range []string{"MUSE_PROXY_INPUT_PORT", "MUSE_PROXY_PORT", "MUSE_PROXY_DOMAIN"} {
		old := cfg[key]
		for _, bad := range []string{"", "0", "01", "65536", "http://example.invalid", "127.0.0.1:80", "-1"} {
			cfg[key] = bad
			if _, err := domainproxy.New(get); err == nil {
				t.Fatal("unsafe config", key)
			}
		}
		cfg[key] = old
	}
	for _, bad := range []string{"8443", "9001"} {
		cfg["MUSE_PROXY_LOOKUP_PORT"] = bad
		if _, err := domainproxy.New(get); err == nil {
			t.Fatal("reused port")
		}
	}
	cfg["MUSE_PROXY_LOOKUP_PORT"] = "9002"
	cfg["MUSE_PROXY_DOMAIN"] = "video"
	if _, err := domainproxy.New(get); err != nil {
		t.Fatal(err)
	}
	cfg["MUSE_PROXY_ORIGINAL_PORT"] = "9003"
	if _, err := domainproxy.New(get); err == nil {
		t.Fatal("video exposed project originals")
	}
	delete(cfg, "MUSE_PROXY_ORIGINAL_PORT")
	cfg["MUSE_PROXY_FRAME_PORT"] = "9003"
	if _, err := domainproxy.New(get); err == nil {
		t.Fatal("video exposed image frame")
	}
}

func TestDomainProxyTLS(t *testing.T) {
	cfg := map[string]string{"MUSE_PROXY_DOMAIN": "image", "MUSE_PROXY_PORT": "8443"}
	var count atomic.Int32
	const auth = "Bearer 01234567890123456789012345678901"
	ids := []string{"X-Station-Id", "X-User-Id", "X-Organization-Id", "X-Project-Id", "X-Request-Id"}
	for role, path := range map[string]string{"LOOKUP": "text-intent", "INPUT": "text-input", "FRAME": "image-frame", "COLLECT": "collect"} {
		up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			count.Add(1)
			if r.RequestURI != "/internal/muse/"+path || r.Method != "POST" || r.Header.Get("Authorization") != auth ||
				r.Header.Get("Cookie") != "" || r.Header.Get("X-Forwarded-For") != "" || r.Header.Get("Content-Type") != "application/json" {
				t.Error("unexpected forwarded request")
			}
			for _, name := range ids {
				if (path == "collect") != (r.Header.Get(name) == "id") {
					t.Error("wrong identity headers")
				}
			}
			w.Header().Set("Cache-Control", "no-store")
			w.Header().Set("Content-Type", "application/json")
			w.Header().Set("Set-Cookie", "ignored")
			b, _ := io.ReadAll(r.Body)
			switch string(b) {
			case "redirect":
				http.Redirect(w, r, "/other", 307)
			case "secret":
				http.Error(w, "private", 403)
			case "encoded":
				w.Header().Set("Content-Encoding", "gzip")
				io.WriteString(w, "private")
			case "large":
				io.WriteString(w, strings.Repeat("x", 65537))
			case "cache":
				w.Header().Del("Cache-Control")
				io.WriteString(w, "private")
			case "[]":
				if path == "collect" {
					w.WriteHeader(204)
				} else {
					io.WriteString(w, "[]")
				}
			default:
				t.Error("wrong body")
			}
		}))
		defer up.Close()
		cfg["MUSE_PROXY_"+role+"_PORT"] = strings.TrimPrefix(up.URL, "http://127.0.0.1:")
	}
	p, err := domainproxy.New(func(k string) string { return cfg[k] })
	if err != nil {
		t.Fatal(err)
	}
	srv := httptest.NewTLSServer(p)
	defer srv.Close()
	send := func(path, body, fault string, want int) {
		t.Helper()
		req, e := http.NewRequest("POST", srv.URL+"/internal/muse/"+path, strings.NewReader(body))
		if e != nil {
			t.Fatal(e)
		}
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Authorization", auth)
		req.Header.Set("Cookie", "private")
		req.Header.Set("X-Forwarded-For", "private")
		for _, name := range ids {
			req.Header.Set(name, "id")
		}
		switch fault {
		case "dup":
			req.Header.Add("Authorization", auth)
		case "encoding":
			req.Header.Set("Content-Encoding", "gzip")
		case "get":
			req.Method = "GET"
		case "identity":
			req.Header.Add("X-User-Id", "other")
		}
		res, e := srv.Client().Do(req)
		if e != nil {
			t.Fatal(e)
		}
		defer res.Body.Close()
		got, e := io.ReadAll(res.Body)
		expected := ""
		if want == 200 {
			expected = "[]"
		}
		if e != nil || res.StatusCode != want || string(got) != expected || res.Header.Get("Cache-Control") != "no-store" || res.Header.Get("Set-Cookie") != "" {
			t.Fatalf("proxy response %s %s status %d length %d", path, fault, res.StatusCode, len(got))
		}
	}
	for _, path := range []string{"text-intent", "text-input", "image-frame"} {
		send(path, "[]", "", 200)
	}
	send("collect", "[]", "", 204)
	for _, fault := range []string{"redirect", "encoded", "large", "cache"} {
		send("text-input", fault, "", 502)
	}
	send("text-intent", "secret", "", 403)
	for _, path := range []string{"text-input?owner=x", "%74ext-input", "../collect", "submit", "collect/"} {
		send(path, "[]", "", 403)
	}
	for _, fault := range []string{"get", "dup", "encoding", "identity"} {
		send("collect", "[]", fault, 403)
	}
	send("collect", strings.Repeat("x", 513), "", 400)
	send("text-input", strings.Repeat("x", 2049), "", 400)
	if count.Load() != 9 {
		t.Fatal("unintended forwarding or retry", count.Load())
	}
}
