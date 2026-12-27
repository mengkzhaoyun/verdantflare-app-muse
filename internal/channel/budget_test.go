package channel

import (
	"encoding/json"
	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
	"path/filepath"
	"testing"
)

func TestBudgetScope(t *testing.T) {
	h := testHost(t, filepath.Join(t.TempDir(), "orders.db"))
	const endpoint = "/v1/budget"
	const listing = `{"action":"list","operation":"video.generate"}`
	const order = `{"action":"quote","operation":"video.generate","model_id":"muse-video-2","count":3,"spec":{"resolution":"720p","duration_seconds":5,"reference_count":1}}`
	call(t, h.Routes(), "", endpoint, listing, 403)
	call(t, h.Routes(), "image", endpoint, listing, 422)
	call(t, h.Routes(), "video", endpoint, order, 422)
	h.EnabledModel = func(Principal, string, string) bool { return true }
	api := h.Routes()
	call(t, api, "video", endpoint, listing, 200)
	var body map[string]any
	must(t, json.Unmarshal(call(t, api, "video", endpoint, order, 200).Body.Bytes(), &body))
	if body["status"] != "unknown" || body["source"] != "muse" || body["count"] != float64(3) || body["unit"] != nil || body["amount"] != nil {
		t.Fatal(body)
	}
	call(t, api, "image", endpoint, `{"action":"quote","operation":"image.edit","model_id":"muse-image-2","count":1,"spec":{"size":"1024x1024"}}`, 200)
	for _, bad := range []string{order[:len(order)-1] + `,"prompt":"private"}`, order[:len(order)-1] + `,"count":2}`, order[:len(order)-1] + `,"points":null}`} {
		call(t, api, "video", endpoint, bad, 422)
	}
	must(t, h.Store.SetGrant(t.Context(), "org", "account", core.Video, false))
	call(t, api, "video", endpoint, order, 422)
}
