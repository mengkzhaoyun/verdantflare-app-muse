package main

import (
	"context"
	"crypto/tls"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/workbench"
	"log"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"time"
)

func serveManaged(ctx context.Context, db *core.Store, sc core.Scope) error {
	management, execution, step, err := managedRoutes(db, sc)
	if err != nil {
		return err
	}
	publisher, err := catalogPublisher(sc)
	if err != nil {
		return errors.New("invalid catalog publisher configuration")
	}
	host := os.Getenv("MUSE_BIND")
	if host == "" {
		host = "127.0.0.1"
	}
	listen := func(key, port string) (net.Listener, error) {
		if v := os.Getenv(key); v != "" {
			port = v
		}
		return net.Listen("tcp4", net.JoinHostPort(host, port))
	}
	api, err := listen("MUSE_EXECUTION_PORT", "8000")
	if err != nil {
		return errors.New("execution listener unavailable")
	}
	defer api.Close()
	ui, err := listen("MUSE_MANAGEMENT_PORT", "8001")
	if err != nil {
		return errors.New("management listener unavailable")
	}
	defer ui.Close()
	orders, err := orderListener(host)
	if err != nil {
		return errors.New("invalid order listener configuration")
	}
	if step != nil && orders == nil {
		return core.ErrInvalid
	}
	var orderAPI http.Handler
	if orders != nil {
		defer orders.Close()
		execution, orderAPI = workbench.SplitOrderTransport(execution)
	}
	done := make(chan error, 3)
	start := func(l net.Listener, h http.Handler) *http.Server {
		s := &http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second}
		go func() { done <- s.Serve(l) }()
		return s
	}
	servers := []*http.Server{start(api, execution), start(ui, management)}
	if orders != nil {
		servers = append(servers, start(orders, orderAPI))
	}
	if publisher != nil {
		run, stop := context.WithCancel(ctx)
		stopped := make(chan struct{})
		go func() {
			defer close(stopped)
			if publisher.Run(run, db.Ready) != nil && run.Err() == nil {
				log.Print("Muse catalog publication stopped")
			}
		}()
		defer func() { stop(); <-stopped }()
	}
	run, stopQueue := context.WithCancel(ctx)
	if step != nil {
		stopped := make(chan struct{})
		go func() {
			defer close(stopped)
			runDesktopQueue(run, 3*time.Second, step)
		}()
		defer func() { <-stopped }()
	}
	log.Printf("Muse execution=%s management=%s", api.Addr(), ui.Addr())
	select {
	case <-ctx.Done():
	case <-done:
		err = errors.New("managed listener stopped")
	}
	stopQueue()
	shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for _, s := range servers {
		if s.Shutdown(shutdown) != nil {
			s.Close()
			err = errors.New("shutdown timeout")
		}
	}
	return err
}

func orderListener(host string) (net.Listener, error) {
	port := os.Getenv("MUSE_ORDER_TLS_PORT")
	cert, key := os.Getenv("MUSE_ORDER_TLS_CERT"), os.Getenv("MUSE_ORDER_TLS_KEY")
	if port == "" && cert == "" && key == "" {
		return nil, nil
	}
	n, err := strconv.ParseUint(port, 10, 16)
	if err != nil || n == 0 || strconv.FormatUint(n, 10) != port || !filepath.IsAbs(cert) || !filepath.IsAbs(key) || cert == key {
		return nil, core.ErrInvalid
	}
	pair, err := tls.LoadX509KeyPair(cert, key)
	if err != nil {
		return nil, core.ErrInvalid
	}
	return tls.Listen("tcp4", net.JoinHostPort(host, port), &tls.Config{
		MinVersion: tls.VersionTLS12, Certificates: []tls.Certificate{pair},
	})
}

// Wait for each step before scheduling the next one. Only the ledger can
// select a queued order. Claimed or uncertain calls cannot be dispatched again.
func runDesktopQueue(ctx context.Context, interval time.Duration, step func(context.Context) error) {
	timer := time.NewTimer(interval)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-timer.C:
			if ctx.Err() != nil {
				return
			}
			err := step(ctx)
			delay := interval
			if err != nil && !errors.Is(err, core.ErrBusy) && !errors.Is(err, core.ErrMissing) && !errors.Is(err, core.ErrAccess) {
				// An unavailable host must not produce a tight retry loop.
				delay = 10 * interval
			}
			timer.Reset(delay)
		}
	}
}

func managedRoutes(db *core.Store, sc core.Scope) (http.Handler, http.Handler, func(context.Context) error, error) {
	c := workbench.Credentials{
		Station: os.Getenv("MUSE_STATION"), Management: os.Getenv("MUSE_MANAGEMENT_TOKEN"),
		Image: os.Getenv("MUSE_IMAGE_TOKEN"), Video: os.Getenv("MUSE_VIDEO_TOKEN"),
	}
	imageBudget, videoBudget := os.Getenv("MUSE_IMAGE_BUDGET_TOKEN"), os.Getenv("MUSE_VIDEO_BUDGET_TOKEN")
	cfg := workbench.RecoveryConfig{Account: os.Getenv("MUSE_ACCOUNT"), Readers: make(map[core.Media]channel.TextReaderBinding)}
	for media, prefix := range map[core.Media]string{core.Image: "MUSE_IMAGE_LOOKUP_", core.Video: "MUSE_VIDEO_LOOKUP_"} {
		origin, token := os.Getenv(prefix+"ORIGIN"), os.Getenv(prefix+"TOKEN")
		if origin != "" || token != "" {
			cfg.Readers[media] = channel.TextReaderBinding{Origin: origin, Token: token}
		}
	}
	cfg.Collectors = make(map[core.Media]channel.TextReaderBinding)
	for media, prefix := range map[core.Media]string{core.Image: "MUSE_IMAGE_COLLECT_", core.Video: "MUSE_VIDEO_COLLECT_"} {
		origin, token := os.Getenv(prefix+"ORIGIN"), os.Getenv(prefix+"TOKEN")
		if origin != "" || token != "" {
			cfg.Collectors[media] = channel.TextReaderBinding{Origin: origin, Token: token}
		}
	}
	if os.Getenv("CHANNEL_DISCOVERY_ETCD_URL") != "" || os.Getenv("CHANNEL_DISCOVERY_SCOPE_ID") != "" {
		cfg.Discovery = &channel.Discovery{Endpoint: os.Getenv("CHANNEL_DISCOVERY_ETCD_URL"), ScopeID: os.Getenv("CHANNEL_DISCOVERY_SCOPE_ID"), Username: os.Getenv("ETCD_USERNAME"), Password: os.Getenv("ETCD_PASSWORD")}
	}
	cfg.Frame = channel.TextReaderBinding{Origin: os.Getenv("MUSE_IMAGE_FRAME_ORIGIN"), Token: os.Getenv("MUSE_IMAGE_FRAME_TOKEN")}
	projects := channel.TextReaderBinding{Origin: os.Getenv("MUSE_IMAGE_ORIGINAL_ORIGIN"), Token: os.Getenv("MUSE_IMAGE_ORIGINAL_TOKEN")}
	switch mode := os.Getenv("MUSE_SUBMISSION"); mode {
	case "":
		if projects != (channel.TextReaderBinding{}) {
			return nil, nil, nil, core.ErrInvalid
		}
	case "managed", "managed-image", "managed-video", "managed-both":
		if os.Getenv("MUSE_ORDER_TLS_PORT") == "" || os.Getenv("MUSE_DESKTOP") != "enabled" || len(cfg.Readers) == 0 {
			return nil, nil, nil, core.ErrInvalid
		}
		return workbench.ManagedBrowserQueue(db, sc, c, imageBudget, videoBudget, cfg, projects, mode)
	default:
		return nil, nil, nil, core.ErrInvalid
	}
	if len(cfg.Collectors) == 0 && len(cfg.Readers) == 0 && cfg.Discovery == nil && cfg.Frame == (channel.TextReaderBinding{}) {
		ui, api, e := workbench.ManagedWithBudget(db, sc, c, imageBudget, videoBudget)
		return ui, api, nil, e
	}
	ui, api, e := workbench.ManagedWithRecovery(db, sc, c, imageBudget, videoBudget, cfg)
	return ui, api, nil, e
}

func catalogPublisher(sc core.Scope) (*channel.CatalogPublisher, error) {
	switch os.Getenv("MUSE_CATALOG_PUBLISH") {
	case "":
		return nil, nil
	case "read-only":
	default:
		return nil, core.ErrInvalid
	}
	d := channel.Discovery{Endpoint: os.Getenv("CHANNEL_DISCOVERY_ETCD_URL"), ScopeID: os.Getenv("CHANNEL_DISCOVERY_SCOPE_ID"), Username: os.Getenv("MUSE_CATALOG_USERNAME"), Password: os.Getenv("MUSE_CATALOG_PASSWORD")}
	if d.Username == os.Getenv("ETCD_USERNAME") || os.Getenv("MUSE_DESKTOP") != "enabled" ||
		os.Getenv("ETCD_USERNAME") == "" || os.Getenv("ETCD_PASSWORD") == "" {
		return nil, core.ErrInvalid
	}
	if !isolatedCatalogPassword(d.Password) {
		return nil, core.ErrInvalid
	}
	if d.Endpoint == "" || d.ScopeID == "" {
		return nil, core.ErrInvalid
	}
	f, err := os.Open("/etc/muse/channel.yaml")
	if err != nil {
		return nil, core.ErrInvalid
	}
	defer f.Close()
	return channel.NewCatalogPublisher(d, sc, workbench.InstalledVersion(), f)
}

func isolatedCatalogPassword(password string) bool {
	if password == "" || password == os.Getenv("ETCD_PASSWORD") ||
		password == os.Getenv("MUSE_MANAGEMENT_TOKEN") || password == os.Getenv("MUSE_IMAGE_FRAME_TOKEN") {
		return false
	}
	for _, prefix := range []string{"MUSE_IMAGE_", "MUSE_VIDEO_"} {
		for _, role := range []string{"TOKEN", "BUDGET_TOKEN", "LOOKUP_TOKEN", "INPUT_TOKEN", "COLLECT_TOKEN", "ORIGINAL_TOKEN", "STUDIO_TOKEN", "IMPORT_TOKEN"} {
			if password == os.Getenv(prefix+role) {
				return false
			}
		}
	}
	return true
}
