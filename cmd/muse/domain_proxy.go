package main

import (
	"context"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/domainproxy"
)

func serveDomainProxy(ctx context.Context) error {
	return domainproxy.Serve(ctx)
}
