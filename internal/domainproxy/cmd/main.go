// Command muse-domain-proxy serves only the configured private media routes.
package main

import (
	"context"
	"log"
	"os"
	"os/signal"
	"syscall"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/domainproxy"
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if len(os.Args) != 1 || domainproxy.Serve(ctx) != nil {
		log.Fatal("private media proxy unavailable")
	}
}
