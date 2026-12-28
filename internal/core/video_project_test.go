package core

import (
	"bytes"
	"context"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestVideoProjectRecovery(t *testing.T) {
	originalBytes, silent := []byte("original"), []byte("delivery")
	if dir := os.Getenv("MUSE_LOCAL_FIXTURES"); dir != "" {
		var e error
		originalBytes, e = os.ReadFile(filepath.Join(dir, "V4-iceland-original.mp4"))
		must(t, e)
		silent, e = os.ReadFile(filepath.Join(dir, "V4-iceland.mp4"))
		must(t, e)
		if hash(originalBytes) != "2622add7f1a7f25e1bf510303c769ee3b78e2a55a0385e64e2875c3c0e288ca7" || hash(silent) != "acd4364014de4bc19f336c0214593353a5f3d82a521690e910b5f00b58368eac" {
			t.Fatal("unexpected V4 content")
		}
		t.Log("V4 original and silent delivery fingerprints confirmed")
	}
	ctx := t.Context()
	s, db := setup(t)
	r := request(Video, "video-project")
	r.Model = "muse-video-2"
	b := start(t, s, r)
	job := WebsiteJob{Org: r.Org, User: r.User, Account: r.Account, Media: Video, Job: "00000000-0000-5000-8000-000000000001"}
	path := "workspace/video-projects/" + job.Job + "/media-generation-test-0.mp4"
	reads := 0
	body := silent
	p := VideoProject{Owner: job, Paths: []string{path}, Original: original(Video, originalBytes),
		Read: func(_ context.Context, j WebsiteJob, src string) ([]byte, error) {
			reads++
			if j != job || src != path {
				t.Fatal("wrong project")
			}
			return body, nil
		}}
	expect(t, s.RecoverOriginals(ctx, r, p), ErrState)
	must(t, s.RecordReceipt(ctx, b, job.Job, ""))
	for _, paths := range [][]string{nil, {path, path}, {path, path + "2"}, {strings.Replace(path, job.Job, "other", 1)}, {path + "?key=value"}, {path + "/../movie.mp4"}, {"/" + path}, {strings.Replace(path, "media-generation", "../media-generation", 1)}} {
		bad := p
		bad.Paths = paths
		if s.RecoverOriginals(ctx, r, bad) == nil {
			t.Fatal("unbound file accepted")
		}
	}
	for _, change := range []func(*WebsiteJob){func(x *WebsiteJob) { x.Account = "other" }, func(x *WebsiteJob) { x.User = "other" }, func(x *WebsiteJob) { x.Org = "other" }, func(x *WebsiteJob) { x.Job = "another" }, func(x *WebsiteJob) { x.Media = Image }} {
		bad := p
		change(&bad.Owner)
		expect(t, s.RecoverOriginals(ctx, r, bad), ErrConflict)
	}
	_, _, _, err := p.Fetch(ctx, job, 1)
	expect(t, err, ErrInvalid)
	if reads != 0 {
		t.Fatal("unexpected download")
	}
	expect(t, s.RecoverOriginals(ctx, r, p), ErrIntegrity)
	must(t, s.Close())
	s = database(t, db)
	changed := p
	changed.Original = original(Video, silent)
	expect(t, s.RecoverOriginals(ctx, r, changed), ErrConflict)
	body = originalBytes
	must(t, s.RecoverOriginals(ctx, r, p))
	must(t, s.RecoverOriginals(ctx, r, p))
	_, got, err := s.Read(ctx, r.Scope, b.ID, 0)
	must(t, err)
	if !bytes.Equal(got, originalBytes) || reads != 2 {
		t.Fatal("wrong original or repeated collection")
	}
}
