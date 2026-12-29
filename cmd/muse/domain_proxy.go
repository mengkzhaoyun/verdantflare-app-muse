package main

import (
	"bytes"
	"context"
	"crypto/tls"
	"errors"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"time"
)

var errProxy = errors.New("invalid private proxy")
var proxyBearer = regexp.MustCompile("^Bearer [!-~]{32,512}$")

type domainProxy struct {
	targets map[string]string
	client  *http.Client
}

func proxyPort(value string) bool {
	n, err := strconv.ParseUint(value, 10, 16)
	return err == nil && n > 0 && strconv.FormatUint(n, 10) == value
}

func newDomainProxy(get func(string) string) (*domainProxy, error) {
	domain, port := get("MUSE_PROXY_DOMAIN"), get("MUSE_PROXY_PORT")
	if (domain != "image" && domain != "video") || !proxyPort(port) {
		return nil, errProxy
	}
	seen := map[string]bool{port: true}
	targets := map[string]string{}
	for role, path := range map[string]string{
		"LOOKUP": "text-intent", "INPUT": "text-input", "FRAME": "image-frame", "COLLECT": "collect",
	} {
		p := get("MUSE_PROXY_" + role + "_PORT")
		if p == "" {
			continue
		}
		if !proxyPort(p) || seen[p] || (role == "FRAME" && domain != "image") {
			return nil, errProxy
		}
		seen[p] = true
		uri := "/internal/muse/" + path
		targets[uri] = "http://127.0.0.1:" + p + uri
	}
	if len(targets) == 0 {
		return nil, errProxy
	}
	return &domainProxy{targets: targets, client: &http.Client{
		Transport:     &http.Transport{DisableCompression: true, DisableKeepAlives: true, MaxResponseHeaderBytes: 8192},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}}, nil
}

func (p *domainProxy) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	w.Header().Set("Cache-Control", "no-store")
	target, ok := p.targets[r.RequestURI]
	collect := r.RequestURI == "/internal/muse/collect"
	if !ok || r.TLS == nil || r.Method != "POST" || len(r.Header.Values("Authorization")) != 1 ||
		!proxyBearer.MatchString(r.Header.Get("Authorization")) ||
		!slices.Equal(r.Header.Values("Content-Type"), []string{"application/json"}) ||
		len(r.Header.Values("Content-Encoding")) != 0 || len(r.Trailer) != 0 {
		w.WriteHeader(403)
		return
	}
	timeout, limit := 5*time.Second, int64(2048)
	if collect {
		timeout, limit = 3*time.Minute, 512
	}
	ctx, cancel := context.WithTimeout(r.Context(), timeout)
	defer cancel()
	data, err := io.ReadAll(http.MaxBytesReader(w, r.Body, limit))
	if err != nil || len(data) == 0 {
		w.WriteHeader(400)
		return
	}
	req, err := http.NewRequestWithContext(ctx, "POST", target, bytes.NewReader(data))
	if err != nil {
		w.WriteHeader(502)
		return
	}
	req.Header.Set("Authorization", r.Header.Get("Authorization"))
	req.Header.Set("Content-Type", "application/json")
	if collect {
		for _, name := range []string{"X-Station-Id", "X-Organization-Id", "X-Project-Id", "X-User-Id", "X-Request-Id"} {
			if len(r.Header.Values(name)) != 1 || r.Header.Get(name) == "" {
				w.WriteHeader(403)
				return
			}
			req.Header.Set(name, r.Header.Get(name))
		}
	}
	res, err := p.client.Do(req)
	if err != nil {
		w.WriteHeader(502)
		return
	}
	defer res.Body.Close()
	if !slices.Equal(res.Header.Values("Cache-Control"), []string{"no-store"}) || len(res.Header.Values("Content-Encoding")) != 0 {
		w.WriteHeader(502)
		return
	}
	switch res.StatusCode {
	case 400, 403, 409:
		w.WriteHeader(res.StatusCode)
		return
	case 204:
		if collect {
			w.WriteHeader(204)
			return
		}
	case 200:
		if !collect && slices.Equal(res.Header.Values("Content-Type"), []string{"application/json"}) {
			body, e := io.ReadAll(io.LimitReader(res.Body, 65537))
			if e == nil && len(body) > 0 && len(body) <= 65536 {
				w.Header().Set("Content-Type", "application/json")
				w.Write(body)
				return
			}
		}
	}
	w.WriteHeader(502)
}

func serveDomainProxy(ctx context.Context) error {
	p, err := newDomainProxy(os.Getenv)
	cert, key := os.Getenv("MUSE_PROXY_CERT"), os.Getenv("MUSE_PROXY_KEY")
	if err != nil || !filepath.IsAbs(cert) || !filepath.IsAbs(key) || cert == key {
		return errProxy
	}
	bind := os.Getenv("MUSE_PROXY_BIND")
	if bind == "" {
		bind = "127.0.0.1"
	}
	if ip := net.ParseIP(bind); ip == nil || ip.To4() == nil || !(ip.IsLoopback() || ip.IsPrivate()) {
		return errProxy
	}
	ln, err := net.Listen("tcp4", net.JoinHostPort(bind, os.Getenv("MUSE_PROXY_PORT")))
	if err != nil {
		return errProxy
	}
	defer ln.Close()
	server := &http.Server{Handler: p, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second,
		IdleTimeout: 30 * time.Second, WriteTimeout: 190 * time.Second, MaxHeaderBytes: 8192,
		TLSConfig: &tls.Config{MinVersion: tls.VersionTLS12}, ErrorLog: log.New(io.Discard, "", 0)}
	stop := context.AfterFunc(ctx, func() { server.Close() })
	defer stop()
	if err = server.ServeTLS(ln, cert, key); err != http.ErrServerClosed {
		return errProxy
	}
	return nil
}
