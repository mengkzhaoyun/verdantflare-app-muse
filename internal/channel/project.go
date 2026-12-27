package channel

import (
	"context"
	"regexp"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// ProjectTask is a private projection from the authorized domain task store.
// It is never populated from a caller's HTTP body or prompt.
type ProjectTask struct {
	Media  core.Media
	Intent intent
	Scope  struct {
		Org      string `json:"organization_id"`
		User     string `json:"user_id"`
		Project  string `json:"project_id"`
		Revision string `json:"revision_id"`
	}
	Kind, Purpose string
	Artifact      string `json:"artifact_id"`
	SHA256        string
	References    []core.Reference
	Frame         *RegisteredFrame
}

// RegisteredFrame is the exact selection held by Video, independent of the
// Image host's authorized mapping to the original channel slot.
type RegisteredFrame struct {
	ImageTask string `json:"image_task"`
	Artifact  string `json:"artifact_id"`
	Slot      int
	SHA256    string
}

// DomainResolver reads exactly one authorized snapshot per admission. A missing
// or invalid source must not turn into a text request.
func DomainResolver(lookup func(context.Context, Principal, string) (ProjectTask, error),
	image func(context.Context, core.Scope, string, RegisteredFrame) (core.ImageSource, error)) func(context.Context, core.Request) (*core.ImageSource, *core.ProjectInput, error) {
	return func(ctx context.Context, req core.Request) (*core.ImageSource, *core.ProjectInput, error) {
		if lookup == nil {
			return nil, nil, core.ErrAccess
		}
		task, err := lookup(ctx, Principal{req.Scope, req.Media}, req.DomainTask)
		if err != nil {
			return nil, nil, err
		}
		snapshot := func(context.Context, Principal, string) (ProjectTask, error) { return task, nil }
		if task.Kind == "task_output" {
			src, err := FrameResolver(snapshot, image)(ctx, req)
			return src, nil, err
		}
		pin, err := ProjectResolver(snapshot)(ctx, req)
		return nil, pin, err
	}
}

// ProjectResolver handles verified text tasks and pinned imports. Lookup must use the
// authenticated principal and load the original domain task independently.
func ProjectResolver(lookup func(context.Context, Principal, string) (ProjectTask, error)) func(context.Context, core.Request) (*core.ProjectInput, error) {
	return func(ctx context.Context, r core.Request) (*core.ProjectInput, error) {
		if lookup == nil {
			return nil, core.ErrAccess
		}
		p := Principal{r.Scope, r.Media}
		task, err := lookup(ctx, p, r.DomainTask)
		if err != nil {
			return nil, err
		}
		sc := task.Scope
		if task.Media != p.Media || sc.Org != p.Scope.Org || sc.Project != p.Scope.Project || sc.User != p.Scope.User {
			return nil, core.ErrAccess
		}
		if task.Intent.Version != 1 || task.Intent.request(p) != r {
			return nil, core.ErrConflict
		}
		if task.Frame != nil {
			return nil, core.ErrConflict
		}
		if task.Kind == "text" && r.Operation == "generate" && task.Purpose == "generate" &&
			sc.Revision == "" && task.Artifact == "" && task.SHA256 == "" && len(task.References) == 0 {
			return nil, nil
		}
		if task.Kind != "user_import" {
			return nil, core.ErrConflict
		}
		if !(p.Media == core.Image && r.Operation == "edit" && task.Purpose == "edit" ||
			p.Media == core.Image && r.Operation == "generate" && task.Purpose == "reference" && len(task.References) > 0 && task.Artifact == "" && task.SHA256 == "" ||
			p.Media == core.Video && r.Operation == "generate" && task.Purpose == "first_frame" && len(task.References) == 0) {
			return nil, core.ErrConflict
		}
		return &core.ProjectInput{Revision: sc.Revision, Artifact: task.Artifact, SHA256: task.SHA256, References: task.References}, nil
	}
}

var frameVersion = regexp.MustCompile(`^vfa1_[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$`)
var frameTask = regexp.MustCompile(`^imgtask-[0-9a-f]{16}$`)

// FrameResolver is for first-frame admissions only. The Image callback must
// independently check the current result permission and original account.
func FrameResolver(video func(context.Context, Principal, string) (ProjectTask, error),
	image func(context.Context, core.Scope, string, RegisteredFrame) (core.ImageSource, error)) func(context.Context, core.Request) (*core.ImageSource, error) {
	return func(ctx context.Context, req core.Request) (*core.ImageSource, error) {
		if video == nil || image == nil || req.Media != core.Video || req.Operation != "generate" {
			return nil, core.ErrAccess
		}
		actor := Principal{req.Scope, req.Media}
		task, err := video(ctx, actor, req.DomainTask)
		if err != nil {
			return nil, err
		}
		sc := task.Scope
		if sc.Org != req.Org || sc.Project != req.Project || sc.User != req.User {
			return nil, core.ErrAccess
		}
		frame := task.Frame
		if task.Media != core.Video || task.Intent.Version != 1 || task.Intent.request(actor) != req ||
			task.Kind != "task_output" || task.Purpose != "first_frame" || sc.Revision != "" ||
			task.Artifact != "" || task.SHA256 != "" || len(task.References) != 0 || frame == nil ||
			!frameVersion.MatchString(frame.Artifact) || !frameTask.MatchString(frame.ImageTask) || frame.Slot < 0 {
			return nil, core.ErrConflict
		}
		source, err := image(ctx, req.Scope, req.Account, *frame)
		if err != nil {
			return nil, err
		}
		if source.ID == "" || source.Slot != frame.Slot || source.SHA256 != frame.SHA256 {
			return nil, core.ErrConflict
		}
		return &source, nil
	}
}
