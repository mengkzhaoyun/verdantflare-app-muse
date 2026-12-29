package main

import (
	"context"
	"crypto/rand"
	"net/http/httptest"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestRecoveryConfiguration(t *testing.T) {
	db, err := core.Open(t.Context(), filepath.Join(t.TempDir(), "orders.db"))
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	key := func() string { return rand.Text() + rand.Text() }
	management := key()
	for k, v := range map[string]string{
		"CHANNEL_DISCOVERY_ETCD_URL": "", "CHANNEL_DISCOVERY_SCOPE_ID": "", "ETCD_USERNAME": "", "ETCD_PASSWORD": "",
		"MUSE_STATION": "station", "MUSE_MANAGEMENT_TOKEN": management, "MUSE_IMAGE_TOKEN": key(), "MUSE_VIDEO_TOKEN": key(),
		"MUSE_IMAGE_BUDGET_TOKEN": key(), "MUSE_VIDEO_BUDGET_TOKEN": key(), "MUSE_DESKTOP": "enabled",
		"MUSE_IMAGE_FRAME_ORIGIN": "", "MUSE_IMAGE_FRAME_TOKEN": "", "MUSE_ACCOUNT": "account", "MUSE_IMAGE_LOOKUP_TOKEN": "", "MUSE_VIDEO_LOOKUP_TOKEN": "", "MUSE_IMAGE_LOOKUP_ORIGIN": "", "MUSE_VIDEO_LOOKUP_ORIGIN": "",
	} {
		t.Setenv(k, v)
	}
	status := func() int {
		ui, _, step, e := managedRoutes(db, sc)
		if e != nil {
			t.Fatal(e)
		}
		if step != nil {
			t.Fatal("recovery started a sender")
		}
		req := httptest.NewRequest("POST", "/internal/muse/recover-text", strings.NewReader(`["call","abcdefff-0000-4000-8000-000000000001"]`))
		for k, v := range map[string]string{"Authorization": "Bearer " + management, "X-Station-Id": "station", "X-Organization-Id": sc.Org, "X-User-Id": sc.User, "X-Request-Id": "request", "Content-Type": "application/json"} {
			req.Header.Set(k, v)
		}
		rr := httptest.NewRecorder()
		ui.ServeHTTP(rr, req)
		return rr.Code
	}
	if got := status(); got != 404 && got != 405 {
		t.Fatal("unexpected default recovery route", got)
	}
	t.Setenv("MUSE_IMAGE_LOOKUP_ORIGIN", "https://image")
	if _, _, _, err = managedRoutes(db, sc); err == nil {
		t.Fatal("partial binding")
	}
	t.Setenv("MUSE_IMAGE_LOOKUP_TOKEN", key())
	if status() != 409 {
		t.Fatal("missing verification")
	}
	t.Setenv("MUSE_IMAGE_FRAME_ORIGIN", "https://private.frame")
	t.Setenv("MUSE_IMAGE_FRAME_TOKEN", key())
	if _, _, _, err = managedRoutes(db, sc); err == nil {
		t.Fatal("frame without video")
	}
	t.Setenv("MUSE_VIDEO_LOOKUP_ORIGIN", "https://video")
	t.Setenv("MUSE_VIDEO_LOOKUP_TOKEN", key())
	if status() != 409 {
		t.Fatal("dual-domain startup")
	}
	t.Setenv("CHANNEL_DISCOVERY_ETCD_URL", "http://etcd.verdantflare-station.svc.cluster.local:2379")
	if _, _, _, err = managedRoutes(db, sc); err == nil {
		t.Fatal("partial discovery")
	}
	t.Setenv("CHANNEL_DISCOVERY_SCOPE_ID", "test")
	t.Setenv("ETCD_USERNAME", "reader")
	t.Setenv("ETCD_PASSWORD", management)
	if _, _, _, err = managedRoutes(db, sc); err == nil {
		t.Fatal("reused credentials")
	}
	t.Setenv("ETCD_PASSWORD", key())
	if status() != 409 {
		t.Fatal("discovery must preserve recovery gate")
	}
	for _, mode := range []string{"managed-image", "managed-video", "managed-both"} {
		t.Setenv("MUSE_SUBMISSION", mode)
		t.Setenv("MUSE_ORDER_TLS_PORT", "8443")
		t.Setenv("MUSE_IMAGE_COLLECT_ORIGIN", "")
		t.Setenv("MUSE_IMAGE_COLLECT_TOKEN", "")
		t.Setenv("MUSE_VIDEO_COLLECT_ORIGIN", "")
		t.Setenv("MUSE_VIDEO_COLLECT_TOKEN", "")
		if _, _, _, e := managedRoutes(db, sc); e == nil {
			t.Fatal("missing collector", mode)
		}
		if mode != "managed-video" {
			t.Setenv("MUSE_IMAGE_COLLECT_ORIGIN", "https://image")
			t.Setenv("MUSE_IMAGE_COLLECT_TOKEN", key())
		}
		if mode != "managed-image" {
			t.Setenv("MUSE_VIDEO_COLLECT_ORIGIN", "https://video")
			t.Setenv("MUSE_VIDEO_COLLECT_TOKEN", key())
		}
		if filepath.IsAbs("/run/muse/control.sock") {
			if _, _, step, e := managedRoutes(db, sc); e != nil || step == nil || step(t.Context()) != core.ErrAccess {
				t.Fatal("expected inactive scoped queue", mode, e)
			}
		}
	}
	t.Setenv("MUSE_SUBMISSION", "managed")
	t.Setenv("MUSE_ORDER_TLS_PORT", "")
	if _, _, _, e := managedRoutes(db, sc); e == nil {
		t.Fatal("plaintext order transport")
	}
	t.Setenv("MUSE_ORDER_TLS_PORT", "8443")
	_, _, step, e := managedRoutes(db, sc)
	if !filepath.IsAbs("/run/muse/control.sock") {
		// Windows cannot start the fixed Linux installation socket.
		if e != core.ErrInvalid || step != nil {
			t.Fatal("relative controller accepted")
		}
		return
	}
	if e != nil || step == nil || step(t.Context()) != core.ErrAccess {
		t.Fatal("expected inactive queue", e)
	}
	t.Setenv("MUSE_IMAGE_ORIGINAL_ORIGIN", "https://original")
	t.Setenv("MUSE_IMAGE_ORIGINAL_TOKEN", management)
	if _, _, _, e := managedRoutes(db, sc); e == nil {
		t.Fatal("shared original credential")
	}
	t.Setenv("MUSE_IMAGE_ORIGINAL_TOKEN", key())
	if _, _, step, e = managedRoutes(db, sc); e != nil || step == nil {
		t.Fatal("missing project queue", e)
	}
	t.Setenv("MUSE_SUBMISSION", "enabled")
	if _, _, _, e := managedRoutes(db, sc); e == nil {
		t.Fatal("unknown mode")
	}
}

func TestCatalogPublisherOptIn(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	t.Setenv("MUSE_CATALOG_PUBLISH", "")
	if p, e := catalogPublisher(sc); p != nil || e != nil {
		t.Fatal("default startup published")
	}
	t.Setenv("MUSE_CATALOG_PUBLISH", "enabled")
	if _, e := catalogPublisher(sc); e == nil {
		t.Fatal("executable catalog accepted")
	}
	t.Setenv("MUSE_CATALOG_PUBLISH", "read-only")
	t.Setenv("MUSE_DESKTOP", "enabled")
	t.Setenv("ETCD_USERNAME", "reader")
	t.Setenv("MUSE_CATALOG_USERNAME", "writer")
	t.Setenv("CHANNEL_DISCOVERY_ETCD_URL", "https://etcd.verdantflare-station.svc.cluster.local:2379")
	t.Setenv("CHANNEL_DISCOVERY_SCOPE_ID", "test")
	t.Setenv("ETCD_PASSWORD", "same")
	t.Setenv("MUSE_CATALOG_PASSWORD", "same")
	if _, e := catalogPublisher(sc); e != core.ErrInvalid {
		t.Fatal("shared credential")
	}
}

func TestCatalogCannotReuseCollectionCredentials(t *testing.T) {
	password := rand.Text() + rand.Text()
	if isolatedCatalogPassword("") || !isolatedCatalogPassword(password) {
		t.Fatal("catalog password validation")
	}
	for _, role := range []string{
		"ETCD_PASSWORD", "MUSE_MANAGEMENT_TOKEN", "MUSE_IMAGE_FRAME_TOKEN",
		"MUSE_IMAGE_TOKEN", "MUSE_VIDEO_TOKEN", "MUSE_IMAGE_LOOKUP_TOKEN", "MUSE_VIDEO_LOOKUP_TOKEN",
		"MUSE_IMAGE_INPUT_TOKEN", "MUSE_VIDEO_INPUT_TOKEN", "MUSE_IMAGE_BUDGET_TOKEN", "MUSE_VIDEO_BUDGET_TOKEN",
		"MUSE_IMAGE_COLLECT_TOKEN", "MUSE_VIDEO_COLLECT_TOKEN", "MUSE_IMAGE_ORIGINAL_TOKEN", "MUSE_IMAGE_STUDIO_TOKEN", "MUSE_IMAGE_IMPORT_TOKEN",
	} {
		t.Run(role, func(t *testing.T) {
			t.Setenv(role, password)
			if isolatedCatalogPassword(password) {
				t.Fatal("catalog publication accepted a shared password")
			}
		})
	}
}

func TestDesktopQueueSerialShutdown(t *testing.T) {
	ctx, cancel := context.WithTimeout(t.Context(), 5*time.Second)
	defer cancel()
	started := make(chan struct{})
	done := make(chan struct{})
	count := 0
	go func() {
		defer close(done)
		runDesktopQueue(ctx, time.Millisecond, func(step context.Context) error {
			count++
			switch count {
			case 1:
				return core.ErrAccess
			case 2:
				return core.ErrMissing
			case 3:
				close(started)
			}
			<-step.Done()
			return step.Err()
		})
	}()
	select {
	case <-started:
		cancel()
	case <-ctx.Done():
		t.Fatal("no dispatch")
	}
	select {
	case <-done:
	case <-time.After(time.Second):
		t.Fatal("queue ignored shutdown")
	}
	if count != 3 {
		t.Fatal("unexpected dispatch count", count)
	}
}
