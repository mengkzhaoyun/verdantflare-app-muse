package main

import (
	"context"
	"crypto/tls"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/domainproxy"
	"io"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

var errProxy = errors.New("invalid private proxy")

func serveDomainProxy(ctx context.Context) error {
	p, err := domainproxy.New(os.Getenv)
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
