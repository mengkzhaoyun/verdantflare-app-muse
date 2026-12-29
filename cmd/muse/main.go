// Command muse runs a read-only, single-user workbench on loopback.
package main

import (
	"context"
	"log"
	"net"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/workbench"
)

func main() {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	sc := core.Scope{Org: os.Getenv("MUSE_ORG"), Project: os.Getenv("MUSE_PROJECT"), User: os.Getenv("MUSE_USER")}
	secret := os.Getenv("MUSE_LOCAL_SECRET")
	mode := os.Getenv("MUSE_MODE")
	if len(os.Args) > 1 && (os.Args[1] == "seal-installation" || os.Args[1] == "install-account") {
		if installationCommand(ctx, mode, os.Args[1:]) != nil {
			log.Fatal("installation command failed")
		}
		if mode == "" {
			log.Print("installation account ", os.Args[4], " succeeded")
		}
		return
	}
	if mode == "managed" && len(os.Args) == 2 && os.Args[1] == "installation-account" {
		if err := handoffAccount(ctx, sc, os.NewFile(3, "installation-pipe")); err != nil {
			log.Fatal("installation account unavailable")
		}
		return
	}
	if len(os.Args) > 1 {
		if mode != "managed" || len(os.Args) != 4 || os.Args[1] != "media-grant" {
			log.Fatal("invalid managed command")
		}
		info, err := os.Stat(os.Getenv("MUSE_DB"))
		if err != nil || !info.Mode().IsRegular() || info.Size() == 0 {
			log.Fatal("existing order ledger required")
		}
	}
	if mode == "domain-proxy" {
		if serveDomainProxy(ctx) != nil {
			log.Fatal("private domain proxy unavailable")
		}
		return
	}
	if mode != "" && mode != "local" && mode != "managed" {
		log.Fatal("invalid MUSE_MODE")
	}
	if mode != "managed" && len(secret) < 32 {
		log.Fatal("MUSE_LOCAL_SECRET must have at least 32 bytes")
	}
	db, err := core.Open(ctx, os.Getenv("MUSE_DB"))
	if err != nil {
		log.Fatal("cannot open MUSE_DB")
	}
	defer db.Close()
	if len(os.Args) == 4 {
		if err := workbench.ManageMediaGrant(ctx, db, sc, os.Getenv("MUSE_ACCOUNT"), core.Media(os.Args[2]), os.Args[3]); err != nil {
			db.Close()
			log.Fatal("media grant denied")
		}
		log.Printf("media grant %s %s", os.Args[2], os.Args[3])
		return
	}
	if _, err = db.Catalog(ctx, sc); err != nil {
		log.Fatal("check MUSE_ORG, MUSE_PROJECT, MUSE_USER and database")
	}
	if mode == "managed" {
		if err := serveManaged(ctx, db, sc); err != nil {
			log.Print(err)
			db.Close()
			os.Exit(1)
		}
		return
	}
	port := os.Getenv("MUSE_PORT")
	if port == "" {
		port = "8716"
	}
	ln, err := net.Listen("tcp4", net.JoinHostPort("127.0.0.1", port))
	if err != nil {
		log.Fatal("loopback port unavailable")
	}
	srv := http.Server{Handler: workbench.Handler(db, sc, secret), ReadHeaderTimeout: 5 * time.Second, IdleTimeout: 30 * time.Second}
	log.Print("Muse http://", ln.Addr())
	go func() { <-ctx.Done(); srv.Close() }()
	if err = srv.Serve(ln); err != nil && err != http.ErrServerClosed {
		log.Fatal("local server stopped")
	}
}
