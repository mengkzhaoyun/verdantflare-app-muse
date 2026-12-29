package channel

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"io"
	"net/http"
	"slices"
	"strconv"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// NewProjectOriginalReader binds one Image installation. The caller cannot
// supply an origin, a Studio path or a mutable file selector.
func NewProjectOriginalReader(sc core.Scope, account string, b TextReaderBinding) (func(context.Context, core.Request) ([]byte, []core.ReferenceData, error), error) {
	if !validReader(core.Image, b) || !lookupID.MatchString(sc.Org) || !lookupID.MatchString(sc.User) || !lookupID.MatchString(sc.Project) || !lookupID.MatchString(account) {
		return nil, core.ErrInvalid
	}
	client, err := domainClient()
	if err != nil {
		return nil, err
	}
	client.Timeout = 3 * time.Minute
	return func(ctx context.Context, r core.Request) ([]byte, []core.ReferenceData, error) {
		p := r.Import
		if r.Scope != sc || r.Account != account || r.Media != core.Image || r.Model != "muse-image-2" || r.Source != nil || p == nil || !p.ValidImageInput(r.Operation) || !lookupID.MatchString(r.DomainTask) || !lookupID.MatchString(r.Key) || !lookupDigest.MatchString(r.InputHash) {
			return nil, nil, core.ErrAccess
		}
		purpose := "reference"
		if r.Operation == "edit" {
			purpose = "edit"
		}
		fields := []string{"project-original-v1", sc.Org, sc.User, sc.Project, "image", account, r.DomainTask, r.Key, r.InputHash, purpose, p.Revision}
		index := 0
		fetch := func(id, digest string) ([]byte, error) {
			payload, _ := json.Marshal(append(fields, strconv.Itoa(index), id, digest))
			index++
			req, err := http.NewRequestWithContext(ctx, "POST", b.Origin+"/internal/muse/project-original", bytes.NewReader(payload))
			if err != nil {
				return nil, core.ErrInvalid
			}
			req.Header.Set("Authorization", "Bearer "+b.Token)
			req.Header.Set("Content-Type", "application/json")
			res, err := client.Do(req)
			if err != nil {
				return nil, core.ErrAccess
			}
			defer res.Body.Close()
			if res.StatusCode != 200 || res.ContentLength <= 0 || res.ContentLength > 256<<20 || !slices.Equal(res.Header.Values("Cache-Control"), []string{"no-store"}) || !slices.Equal(res.Header.Values("Content-Type"), []string{"application/octet-stream"}) || len(res.Header.Values("Content-Encoding")) != 0 {
				return nil, core.ErrAccess
			}
			data, err := io.ReadAll(io.LimitReader(res.Body, res.ContentLength+1))
			sum := sha256.Sum256(data)
			if err != nil || int64(len(data)) != res.ContentLength || hex.EncodeToString(sum[:]) != digest {
				return nil, core.ErrIntegrity
			}
			return data, nil
		}
		var data []byte
		if p.Artifact != "" {
			original, e := fetch(p.Artifact, p.SHA256)
			if e != nil {
				return nil, nil, e
			}
			data = original
		}
		var refs []core.ReferenceData
		for _, ref := range p.References {
			original, e := fetch(ref.Artifact, ref.SHA256)
			if e != nil {
				return nil, nil, e
			}
			refs = append(refs, core.ReferenceData{Artifact: ref.Artifact, Data: original})
		}
		return data, refs, nil
	}, nil
}
