package channel

import (
	"bytes"
	"encoding/json"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"io"
	"net/http"
	"regexp"
)

var option = regexp.MustCompile("^[a-zA-Z0-9][a-zA-Z0-9_./:+-]{0,159}$")

// Reject duplicates and aliases before consulting the catalog.
func budgetObject(raw []byte) (map[string]json.RawMessage, bool) {
	d := json.NewDecoder(bytes.NewReader(raw))
	t, err := d.Token()
	if err != nil || t != json.Delim('{') {
		return nil, false
	}
	obj := map[string]json.RawMessage{}
	for d.More() {
		key, err := d.Token()
		name, ok := key.(string)
		var value json.RawMessage
		if err != nil || !ok || obj[name] != nil || d.Decode(&value) != nil || string(value) == "null" {
			return nil, false
		}
		obj[name] = value
	}
	t, err = d.Token()
	return obj, err == nil && t == json.Delim('}') && d.Decode(new(any)) == io.EOF
}

func (h Handler) budget(w http.ResponseWriter, r *http.Request) {
	reject := func(code, field string, status int) {
		detail := map[string]string{"code": code}
		if field != "" {
			detail["field"] = field
		}
		respond(w, status, map[string]any{"error": detail})
	}
	p, err := h.Authenticate(r)
	if err != nil || p.Scope.Org == "" || p.Scope.Project == "" || p.Scope.User == "" || (p.Media != core.Image && p.Media != core.Video) {
		reject("forbidden", "", 403)
		return
	}
	raw, err := io.ReadAll(io.LimitReader(r.Body, 4097))
	req, ok := budgetObject(raw)
	var action, op string
	if err != nil || !ok || len(raw) > 4096 || r.URL.RawQuery != "" || json.Unmarshal(req["action"], &action) != nil || (action != "list" && action != "quote") || json.Unmarshal(req["operation"], &op) != nil {
		reject("invalid_argument", "request", 422)
		return
	}
	for k := range req {
		if k != "action" && k != "operation" && !(action == "quote" && (k == "model_id" || k == "spec" || k == "count")) {
			reject("unsupported_parameter", "request", 422)
			return
		}
	}
	if op != string(p.Media)+".generate" && !(p.Media == core.Image && op == "image.edit") {
		reject("capability_not_supported", "", 422)
		return
	}
	model := "muse-" + string(p.Media) + "-2"
	var enabled bool
	if h.desktop != nil {
		enabled, err = h.desktop.canQuote(r.Context(), p, model, op)
	} else {
		enabled, err = h.Store.HasMediaGrant(r.Context(), p.Scope, p.Media)
		enabled = enabled && h.EnabledModel != nil && h.EnabledModel(p, model, op)
	}
	if err != nil {
		reject("capability_not_supported", "", 503)
		return
	}
	if action == "list" {
		rows := []map[string]any{}
		if enabled {
			rows = append(rows, map[string]any{"model_id": model, "operation": op, "unit": nil})
		}
		respond(w, 200, map[string]any{"source": "muse", "models": rows})
		return
	}
	var selected string
	var count int
	if !enabled || json.Unmarshal(req["model_id"], &selected) != nil || selected != model {
		reject("capability_not_supported", "", 422)
		return
	}
	if json.Unmarshal(req["count"], &count) != nil || count < 1 {
		reject("invalid_argument", "count", 422)
		return
	}
	spec, ok := budgetObject(req["spec"])
	if !ok {
		reject("invalid_argument", "spec", 422)
		return
	}
	for key, value := range spec {
		var str string
		var n int
		switch key {
		case "size", "resolution", "aspect_ratio":
			ok = (key != "size" || p.Media == core.Image) && json.Unmarshal(value, &str) == nil && option.MatchString(str)
		case "width", "height", "duration_seconds":
			ok = (key == "duration_seconds") == (p.Media == core.Video) && json.Unmarshal(value, &n) == nil && n > 0
		case "reference_count":
			ok = json.Unmarshal(value, &n) == nil && n >= 0
		default:
			reject("unsupported_parameter", "spec", 422)
			return
		}
		if !ok {
			reject("invalid_argument", "spec."+key, 422)
			return
		}
	}
	respond(w, 200, map[string]any{"source": "muse", "model_id": model, "operation": op, "count": count, "unit": nil, "amount": nil, "status": "unknown", "reason": "rate_unknown"})
}
