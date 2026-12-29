package channel

import (
	"context"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// DesktopRegistration is a read-only snapshot supplied by the trusted host
// for the current principal. The source must verify the installation lease.
// A missing registration cannot be inferred from a healthy service.
type DesktopRegistration struct {
	Channel      string               `json:"channel_id"`
	LeaseValid   bool                 `json:"lease_valid"`
	Capabilities []DesktopDeclaration `json:"capabilities"`
}

type DesktopDeclaration struct {
	ID        string     `json:"capability_id" yaml:"capability_id"`
	Media     core.Media `json:"type" yaml:"type"`
	Model     string     `json:"model_id" yaml:"model_id"`
	Operation string     `json:"operation" yaml:"operation"`
	State     string     `json:"execution_state" yaml:"execution_state"`
}

type DesktopEntry struct {
	DesktopDeclaration
	Name   string   `json:"display_name"`
	Schema struct{} `json:"parameter_schema"`
}

func (q *DesktopQueue) declarations(p Principal) []DesktopDeclaration {
	if q == nil || p.Scope != q.scope || (p.Media != core.Image && p.Media != core.Video) || q.host.Registration == nil {
		return nil
	}
	return declared(q.host.Registration(p), p.Media)
}

func declared(snapshot DesktopRegistration, media core.Media) []DesktopDeclaration {
	if snapshot.Channel != "muse" || !snapshot.LeaseValid || len(snapshot.Capabilities) > 64 {
		return nil
	}
	seen := make(map[string]bool)
	operations := make(map[string]bool)
	var result []DesktopDeclaration
	for _, row := range snapshot.Capabilities {
		if !option.MatchString(row.ID) || seen[row.ID] {
			return nil
		}
		seen[row.ID] = true
		if row.Media != media {
			continue
		}
		if row.Model != "muse-"+string(media)+"-2" || operations[row.Operation] ||
			!(row.Operation == string(media)+".generate" || (media == core.Image && row.Operation == "image.edit")) {
			return nil
		}
		switch row.State {
		case "enabled", "disabled", "catalog_only", "adapter_connected_unverified":
		default:
			return nil
		}
		operations[row.Operation] = true
		result = append(result, row)
	}
	return result
}

// ReadDirectory deliberately has no admission, dispatch or browser callbacks.
func ReadDirectory(ctx context.Context, store *core.Store, sc core.Scope, account string, p Principal, read func(Principal) DesktopRegistration) ([]DesktopEntry, error) {
	q := DesktopQueue{store: store, scope: sc, host: DesktopHost{Account: account, Registration: read}}
	return q.Directory(ctx, p)
}

// Directory projects only the authenticated medium. The public model list
// remains read-only through the separate real-generation acceptance step.
func (q *DesktopQueue) Directory(ctx context.Context, p Principal) ([]DesktopEntry, error) {
	empty := []DesktopEntry{}
	if q == nil {
		return empty, nil
	}
	if p.Scope != q.scope {
		return nil, core.ErrAccess
	}
	before, err := q.store.MediaGrantEpoch(ctx, p.Scope, q.host.Account, p.Media)
	if err != nil || before == 0 {
		return empty, err
	}
	rows := q.declarations(p)
	after, err := q.store.MediaGrantEpoch(ctx, p.Scope, q.host.Account, p.Media)
	if err != nil || before != after {
		return empty, err
	}
	name := "Muse Image 2"
	if p.Media == core.Video {
		name = "Muse Video 2"
	}
	out := make([]DesktopEntry, 0, len(rows))
	for _, row := range rows {
		if row.State != "disabled" {
			row.State = "catalog_only"
		}
		out = append(out, DesktopEntry{DesktopDeclaration: row, Name: name})
	}
	return out, nil
}

func (q *DesktopQueue) canQuote(ctx context.Context, p Principal, model, operation string) (bool, error) {
	if p.Scope != q.scope {
		return false, core.ErrAccess
	}
	before, err := q.store.MediaGrantEpoch(ctx, p.Scope, q.host.Account, p.Media)
	if err != nil || before == 0 || !q.enabled(p, model, operation) {
		return false, err
	}
	after, err := q.store.MediaGrantEpoch(ctx, p.Scope, q.host.Account, p.Media)
	return before == after, err
}
