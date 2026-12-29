package main

import (
	"context"
	"errors"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/channel"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/workbench"
	"log"
	"net"
	"net/http"
	"os"
	"time"
)

func serveManaged(ctx context.Context, db *core.Store, sc core.Scope) error {
	management, execution, err := managedRoutes(db, sc)
	if err != nil {
		return err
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
	done := make(chan error, 2)
	start := func(l net.Listener, h http.Handler) *http.Server {
		s := &http.Server{Handler: h, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 30 * time.Second, IdleTimeout: 30 * time.Second}
		go func() { done <- s.Serve(l) }()
		return s
	}
	a, b := start(api, execution), start(ui, management)
	log.Printf("Muse execution=%s management=%s", api.Addr(), ui.Addr())
	select {
	case <-ctx.Done():
	case <-done:
		err = errors.New("managed listener stopped")
	}
	shutdown, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	for _, s := range []*http.Server{a, b} {
		if s.Shutdown(shutdown) != nil {
			s.Close()
			err = errors.New("shutdown timeout")
		}
	}
	return err
}

func managedRoutes(db *core.Store, sc core.Scope) (http.Handler, http.Handler, error) {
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
	if os.Getenv("CHANNEL_DISCOVERY_ETCD_URL") != "" || os.Getenv("CHANNEL_DISCOVERY_SCOPE_ID") != "" {
		cfg.Discovery = &channel.Discovery{Endpoint: os.Getenv("CHANNEL_DISCOVERY_ETCD_URL"), ScopeID: os.Getenv("CHANNEL_DISCOVERY_SCOPE_ID"), Username: os.Getenv("ETCD_USERNAME"), Password: os.Getenv("ETCD_PASSWORD")}
	}
	if len(cfg.Readers) == 0 && cfg.Discovery == nil {
		return workbench.ManagedWithBudget(db, sc, c, imageBudget, videoBudget)
	}
	return workbench.ManagedWithRecovery(db, sc, c, imageBudget, videoBudget, cfg)
}
