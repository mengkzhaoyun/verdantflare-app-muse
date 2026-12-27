package channel

import (
	"context"
	"errors"
	"strings"
	"testing"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

func TestProjectResolver(t *testing.T) {
	ctx := t.Context()
	scope := core.Scope{Org: "org", Project: "p", User: "u"}
	task := ProjectTask{Media: core.Image, Kind: "user_import", Purpose: "edit", Artifact: "vfa1_00000000-0000-7000-8000-000000000001", SHA256: strings.Repeat("1", 64)}
	task.Scope.Org, task.Scope.Project, task.Scope.User, task.Scope.Revision = "org", "p", "u", "00000000-0000-0000-0000-000000000004"
	task.Intent = intent{Version: 1, Task: "task", Key: "key", Account: "account", Model: "muse-image-2", Operation: "edit", Digest: strings.Repeat("2", 64)}
	principal := Principal{scope, core.Image}
	original := task.Intent.request(principal)
	resolve := ProjectResolver(func(_ context.Context, p Principal, id string) (ProjectTask, error) {
		if p != principal || id != "task" {
			return ProjectTask{}, core.ErrAccess
		}
		return task, nil
	})
	pin, err := resolve(ctx, original)
	must(t, err)
	if pin.Artifact != task.Artifact || pin.Revision != task.Scope.Revision || pin.SHA256 != task.SHA256 {
		t.Fatal("wrong projection")
	}
	for _, change := range []func(*ProjectTask){
		func(p *ProjectTask) { p.Scope.Org = "other" }, func(p *ProjectTask) { p.Scope.User = "other" },
		func(p *ProjectTask) { p.Scope.Project = "other" }, func(p *ProjectTask) { p.Media = core.Video },
		func(p *ProjectTask) { p.Kind = "generated" }, func(p *ProjectTask) { p.Purpose = "first_frame" },
		func(p *ProjectTask) { p.Intent.Version++ }, func(p *ProjectTask) { p.Intent.Task = "other" },
		func(p *ProjectTask) { p.Intent.Key = "other" }, func(p *ProjectTask) { p.Intent.Account = "other" },
		func(p *ProjectTask) { p.Intent.Model = "other" }, func(p *ProjectTask) { p.Intent.Operation = "generate" },
		func(p *ProjectTask) { p.Intent.Digest = strings.Repeat("3", 64) },
	} {
		before := task
		change(&task)
		if got, e := resolve(ctx, original); got != nil || !(errors.Is(e, core.ErrAccess) || errors.Is(e, core.ErrConflict)) {
			t.Fatal("mismatch admitted")
		}
		task = before
	}
	if _, e := ProjectResolver(nil)(ctx, original); !errors.Is(e, core.ErrAccess) {
		t.Fatal("missing lookup admitted")
	}
}

func TestTextResolver(t *testing.T) {
	ctx := t.Context()
	for _, media := range []core.Media{core.Image, core.Video} {
		principal := Principal{core.Scope{Org: "org", Project: "p", User: "u"}, media}
		task := ProjectTask{Media: media, Kind: "text", Purpose: "generate"}
		task.Scope.Org, task.Scope.Project, task.Scope.User = "org", "p", "u"
		task.Intent = intent{Version: 1, Task: "task", Key: "key", Account: "account",
			Model: "muse-" + string(media) + "-2", Operation: "generate", Digest: strings.Repeat("a", 64)}
		req := task.Intent.request(principal)
		resolve := ProjectResolver(func(_ context.Context, p Principal, id string) (ProjectTask, error) {
			return task, nil
		})
		if pin, err := resolve(ctx, req); err != nil || pin != nil {
			t.Fatal("text input should have no pinned artifact")
		}
		for _, change := range []func(*ProjectTask){
			func(p *ProjectTask) { p.Scope.Revision = "revision" },
			func(p *ProjectTask) { p.Artifact = "artifact" },
			func(p *ProjectTask) { p.SHA256 = strings.Repeat("b", 64) },
			func(p *ProjectTask) { p.Purpose = "first_frame" },
			func(p *ProjectTask) { p.Intent.Operation = "edit" },
		} {
			before := task
			change(&task)
			if _, err := resolve(ctx, req); !errors.Is(err, core.ErrConflict) {
				t.Fatal("unexpected input was accepted as text")
			}
			task = before
		}
	}
}

func TestRegisteredFrameResolver(t *testing.T) {
	ctx := t.Context()
	scope := core.Scope{Org: "org", Project: "p", User: "u"}
	task := ProjectTask{Media: core.Video, Kind: "task_output", Purpose: "first_frame"}
	task.Scope.Org, task.Scope.Project, task.Scope.User = "org", "p", "u"
	task.Intent = intent{Version: 1, Task: "video", Account: "account", Key: "key", Operation: "generate", Model: "muse-video-2", Digest: strings.Repeat("3", 64)}
	frame := RegisteredFrame{ImageTask: "imgtask-1234567890abcdef", Slot: 1, Artifact: "vfa1_00000000-0000-7000-8000-000000000001", SHA256: strings.Repeat("4", 64)}
	task.Frame = &frame
	actor := Principal{scope, core.Video}
	req := task.Intent.request(actor)
	lookup := func(_ context.Context, p Principal, id string) (ProjectTask, error) {
		if p != actor || id != "video" {
			return ProjectTask{}, core.ErrAccess
		}
		return task, nil
	}
	calls := 0
	source := core.ImageSource{ID: "image-call", Slot: 1, SHA256: frame.SHA256}
	resolve := FrameResolver(lookup, func(_ context.Context, sc core.Scope, account string, selection RegisteredFrame) (core.ImageSource, error) {
		calls++
		if sc != scope || account != "account" || selection != frame {
			return core.ImageSource{}, core.ErrAccess
		}
		return source, nil
	})
	if got, err := resolve(ctx, req); err != nil || got == nil || *got != source {
		t.Fatal("lost image selection")
	}
	if _, err := ProjectResolver(lookup)(ctx, req); !errors.Is(err, core.ErrConflict) {
		t.Fatal("accepted as import")
	}
	for _, change := range []func(*ProjectTask){
		func(p *ProjectTask) { p.Scope.User = "other" }, func(p *ProjectTask) { p.Scope.Org = "other" },
		func(p *ProjectTask) { p.Scope.Project = "other" }, func(p *ProjectTask) { p.Intent.Digest = "changed" },
		func(p *ProjectTask) { p.Intent.Account = "other" }, func(p *ProjectTask) { p.Kind = "text" },
		func(p *ProjectTask) { p.Frame = nil }, func(p *ProjectTask) { p.Artifact = frame.Artifact },
	} {
		old := task
		change(&task)
		if got, err := resolve(ctx, req); err == nil || got != nil {
			t.Fatal("wrong video admitted")
		}
		task = old
	}
	if calls != 1 {
		t.Fatal("read image before validating video")
	}
	source.Slot = 0
	if _, err := resolve(ctx, req); !errors.Is(err, core.ErrConflict) {
		t.Fatal("accepted different slot")
	}
	source.Slot = 1
	source.SHA256 = strings.Repeat("5", 64)
	if _, err := resolve(ctx, req); !errors.Is(err, core.ErrConflict) {
		t.Fatal("accepted different bytes")
	}
}

func TestDomainResolverUsesSingleSnapshot(t *testing.T) {
	ctx := t.Context()
	actor := Principal{Scope: core.Scope{Org: "org", Project: "project", User: "user"}, Media: core.Video}
	task := ProjectTask{Media: core.Video, Kind: "text", Purpose: "generate"}
	task.Scope.Org, task.Scope.Project, task.Scope.User = "org", "project", "user"
	task.Intent = intent{Version: 1, Task: "video", Account: "account", Key: "key", Operation: "generate", Model: "muse-video-2", Digest: strings.Repeat("3", 64)}
	req := task.Intent.request(actor)
	reads := 0
	resolve := DomainResolver(func(_ context.Context, p Principal, id string) (ProjectTask, error) {
		reads++
		if p != actor || id != "video" {
			t.Fatal("wrong snapshot")
		}
		return task, nil
	}, nil)
	if s, p, e := resolve(ctx, req); s != nil || p != nil || e != nil || reads != 1 {
		t.Fatal("text not resolved")
	}
	task.Kind, task.Purpose = "task_output", "first_frame"
	if _, _, e := resolve(ctx, req); !errors.Is(e, core.ErrAccess) || reads != 2 {
		t.Fatal("missing Image host allowed")
	}
	task.Kind = "user_import"
	task.Artifact = "vfa1_00000000-0000-7000-8000-000000000001"
	task.SHA256 = strings.Repeat("a", 64)
	task.Scope.Revision = "00000000-0000-7000-8000-000000000002"
	if s, p, e := resolve(ctx, req); s != nil || p == nil || p.Artifact != task.Artifact || e != nil || reads != 3 {
		t.Fatal("import not resolved")
	}
	task.Kind = "unknown"
	if _, _, e := resolve(ctx, req); !errors.Is(e, core.ErrConflict) || reads != 4 {
		t.Fatal("unexpected text fallback")
	}
}
