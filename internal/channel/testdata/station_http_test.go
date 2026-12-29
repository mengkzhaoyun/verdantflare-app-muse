// Run as a Go test overlay in Station Artifact's internal/httpapi package.
// Requires a disposable loopback PostgreSQL cluster and local Muse fixtures.
package httpapi

import (
	"encoding/base64"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/verdantflarehub/verdantflare-station-artifact/internal/artifact"
	"github.com/verdantflarehub/verdantflare-station-artifact/internal/storage"
	"github.com/verdantflarehub/verdantflare-station-artifact/internal/testdb"
	"github.com/verdantflarehub/verdantflare-station-artifact/migrations"
)

func TestMuseOriginalLocal(t *testing.T) {
	dsn, err := url.Parse(os.Getenv("ARTIFACT_TEST_DATABASE_URL"))
	root := os.Getenv("MUSE_LOCAL_MODULE")
	if err != nil || dsn.Hostname() != "127.0.0.1" || dsn.RawQuery != "sslmode=disable" ||
		root == "" || os.Getenv("MUSE_LOCAL_FIXTURES") == "" || os.Getenv("MUSE_DOMAIN_CHECKOUT") == "" {
		t.Fatal("isolated local test configuration required")
	}
	ctx := t.Context()
	db := testdb.New(t)
	store := id()
	if err := migrations.Apply(ctx, db, store); err != nil {
		t.Fatal(err)
	}
	blobs, err := storage.NewLocal(t.TempDir(), 64<<20)
	if err != nil {
		t.Fatal(err)
	}
	defer blobs.Close()
	service, err := artifact.New(ctx, db, blobs, store, 64<<20)
	if err != nil {
		t.Fatal(err)
	}
	token := id() + id()
	handler, err := New(service, token)
	if err != nil {
		t.Fatal(err)
	}
	managed := os.Getenv("MUSE_TEST_MANAGED_STATION") == "1"
	var puts, lost atomic.Int32
	server := httptest.NewTLSServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPut {
			puts.Add(1)
			if managed {
				rec := httptest.NewRecorder()
				handler.ServeHTTP(rec, r)
				if rec.Code != http.StatusOK {
					t.Errorf("upload failed %d", rec.Code)
					w.WriteHeader(rec.Code)
					return
				}
				// Discard the response after the service has persisted the original.
				lost.Add(1)
				panic(http.ErrAbortHandler)
			}
		}
		handler.ServeHTTP(w, r)
	}))
	defer server.Close()
	cmd := exec.CommandContext(ctx, "go", "test", "-count=1", "-v", "-run", "^TestProjectLoopback$", "./internal/channel")
	if managed {
		cmd = exec.CommandContext(ctx, "go", "test", "-count=1", "-v", "-run", "^TestManagedStationChain$", "./internal/workbench")
	}
	cmd.Dir = root
	for _, item := range os.Environ() {
		key, _, _ := strings.Cut(item, "=")
		if !strings.HasPrefix(key, "PG") && !strings.HasPrefix(key, "MUSE_TEST_STATION_") && key != "ARTIFACT_TEST_DATABASE_URL" {
			cmd.Env = append(cmd.Env, item)
		}
	}
	cmd.Env = append(cmd.Env, "MUSE_TEST_STATION_URL="+server.URL, "MUSE_TEST_STATION_AUTH="+token,
		"MUSE_TEST_STATION_CERT="+base64.StdEncoding.EncodeToString(server.Certificate().Raw))
	out, err := cmd.CombinedOutput()
	t.Log(string(out))
	if err != nil {
		t.Fatal(err)
	}
	var images, videos, orders, versions, uploads int
	err = db.QueryRow(ctx, `SELECT count(*) FILTER (WHERE g.service_id='image'),count(*) FILTER (WHERE g.service_id='video'),
       count(DISTINCT g.order_id),(SELECT count(*) FROM station.artifact_versions),(SELECT count(*) FROM station.artifact_uploads)
       FROM station.artifact_generation_originals g
       JOIN station.artifact_versions v USING(organization_id,version_id)
       JOIN station.artifact_uploads u USING(organization_id,version_id,artifact_id)
       WHERE v.source->>'kind'='task_output' AND v.source->>'run_id'=g.order_id
       AND v.source->>'service_id'=g.service_id AND u.sha256=v.sha256 AND u.size=v.size
       AND u.created_by=v.created_by AND u.state='committed'`).Scan(&images, &videos, &orders, &versions, &uploads)
	if err != nil {
		t.Fatal(err)
	}
	t.Logf("protected images=%d videos=%d orders=%d versions=%d uploads=%d PUT=%d", images, videos, orders, versions, uploads, puts.Load())
	rows, err := db.Query(ctx, `SELECT v.organization_id::text,v.created_by::text,v.source->>'project_id',
            v.version_id::text,g.service_id,g.output_id FROM station.artifact_versions v
            JOIN station.artifact_generation_originals g USING(organization_id,version_id)`)
	if err != nil {
		t.Fatal(err)
	}
	defer rows.Close()
	var rejected, secondary int
	for rows.Next() {
		var org, user, project, version, media, slot string
		if err = rows.Scan(&org, &user, &project, &version, &media, &slot); err != nil {
			t.Fatal(err)
		}
		if slot == "1" && media == "image" {
			secondary++
		} else if slot != "0" {
			t.Fatal("invalid output slot")
		}
		for _, test := range []struct {
			org, project, header string
			want                 int
		}{
			{id(), project, project, 404}, {org, id(), "", 404}, {org, project, id(), 403},
		} {
			body, _ := json.Marshal(map[string]string{"project_id": test.project, "artifact_id": "vfa1_" + version})
			req := httptest.NewRequest("POST", "/v2/artifacts/media/resolve", strings.NewReader(string(body)))
			req.Header.Set("Authorization", "Bearer "+token)
			req.Header.Set("X-Request-Id", id())
			req.Header.Set("X-User-Id", user)
			req.Header.Set("X-Organization-Id", test.org)
			if test.header == "" {
				test.header = test.project
			}
			req.Header.Set("X-Project-Id", test.header)
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			handler.ServeHTTP(rec, req)
			if rec.Code != test.want {
				t.Fatalf("project access: got %d want %d", rec.Code, test.want)
			}
			rejected++
		}
	}
	if err = rows.Err(); err != nil {
		t.Fatal(err)
	}
	t.Logf("rejected cross-scope lookups=%d, second image slots=%d", rejected, secondary)
	wantImages, wantVideos, wantOrders := 3, 4, 6
	if os.Getenv("MUSE_TEST_ICELAND") == "1" {
		wantImages, wantVideos, wantOrders = 4, 6, 9
	}
	wantVersions := wantImages + wantVideos
	wantSecondary := 1
	if managed {
		wantImages, wantVideos, wantOrders, wantVersions, wantSecondary = 1, 1, 2, 2, 0
		if lost.Load() != 2 {
			t.Fatal("expected two dropped upload replies")
		}
	}
	if rejected != 3*wantVersions || secondary != wantSecondary {
		t.Fatal("incomplete scope checks")
	}
	if images != wantImages || videos != wantVideos || orders != wantOrders || versions != wantVersions || uploads != wantVersions || int(puts.Load()) != wantVersions {
		t.Fatal("unexpected original counts")
	}
}
