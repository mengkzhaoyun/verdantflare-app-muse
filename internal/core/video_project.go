package core

import (
	"context"
	"regexp"
	"strings"
)

// VideoProject is a read-only snapshot from one verified provider session.
// Never infer a job from a filename. The ledger must already have its receipt.
type VideoProject struct {
	Owner    WebsiteJob
	Paths    []string
	Original Original
	Read     func(context.Context, WebsiteJob, string) ([]byte, error)
}

var projectJob = regexp.MustCompile("^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
var projectMP4 = regexp.MustCompile("^[A-Za-z0-9][A-Za-z0-9_-]{0,240}[.]mp4$")

func (p VideoProject) single(job WebsiteJob) (string, error) {
	if p.Owner != job || job.Media != Video {
		return "", ErrConflict
	}
	if !projectJob.MatchString(job.Job) || len(p.Paths) != 1 || !p.Original.valid(Video) || p.Read == nil {
		return "", ErrInvalid
	}
	path := p.Paths[0]
	name, ok := strings.CutPrefix(path, "workspace/video-projects/"+job.Job+"/")
	if !ok || !projectMP4.MatchString(name) {
		return "", ErrConflict
	}
	return path, nil
}

func (p VideoProject) Lookup(ctx context.Context, job WebsiteJob) (WebsiteReceipt, error) {
	if err := ctx.Err(); err != nil {
		return WebsiteReceipt{}, err
	}
	if _, err := p.single(job); err != nil {
		return WebsiteReceipt{}, err
	}
	return WebsiteReceipt{WebsiteJob: job, State: Succeeded, Outputs: []Original{p.Original}}, nil
}

func (p VideoProject) Fetch(ctx context.Context, job WebsiteJob, slot int) (WebsiteJob, int, []byte, error) {
	if err := ctx.Err(); err != nil {
		return WebsiteJob{}, 0, nil, err
	}
	if slot != 0 {
		return WebsiteJob{}, 0, nil, ErrInvalid
	}
	path, err := p.single(job)
	if err != nil {
		return WebsiteJob{}, 0, nil, err
	}
	body, err := p.Read(ctx, job, path)
	if err != nil {
		return WebsiteJob{}, 0, nil, err
	}
	if !p.Original.matches(body) {
		return WebsiteJob{}, 0, nil, ErrIntegrity
	}
	return job, slot, body, nil
}
