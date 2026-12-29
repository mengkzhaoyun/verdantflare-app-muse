package channel

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestCollectionNoticeBoundary(t *testing.T) {
	sc := core.Scope{Org: "org", User: "owner", Project: "project"}
	token := strings.Repeat("n", 40)
	var hits atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.RequestURI() != "/internal/muse/collect" || r.Method != "POST" || r.Header.Get("Authorization") != "Bearer "+token {
			t.Error("unexpected request")
		}
		switch hits.Add(1) {
		case 1:
			http.Redirect(w, r, "/elsewhere", http.StatusTemporaryRedirect)
		case 2:
			w.WriteHeader(http.StatusNoContent)
		default:
			t.Error("unexpected retry")
		}
	}))
	defer srv.Close()
	good := TextReaderBinding{Origin: srv.URL, Token: token}
	for _, b := range []TextReaderBinding{{Origin: "http://example.invalid", Token: token}, {Origin: srv.URL + "/other", Token: token}, {Origin: srv.URL, Token: "short"}} {
		if _, e := NewCollectionNotice(sc, "station", map[core.Media]TextReaderBinding{core.Image: b}); e == nil {
			t.Fatal("invalid target")
		}
	}
	if _, e := NewCollectionNotice(sc, "station", map[core.Media]TextReaderBinding{core.Image: good, core.Video: good}); e == nil {
		t.Fatal("shared credential")
	}
	bindings := map[core.Media]TextReaderBinding{core.Image: good}
	notify, e := NewCollectionNotice(sc, "station", bindings)
	if e != nil {
		t.Fatal(e)
	}
	bindings[core.Video] = good
	if notify(t.Context(), core.Call{ID: "call", Media: core.Video}, 0, "id") == nil || hits.Load() != 0 {
		t.Fatal("wrong domain")
	}
	for _, id := range []string{"redirect", "cacheable"} {
		if notify(t.Context(), core.Call{ID: "call", Media: core.Image}, 0, id) == nil {
			t.Fatal("accepted invalid response")
		}
	}
	if hits.Load() != 2 {
		t.Fatal("request count")
	}
}
