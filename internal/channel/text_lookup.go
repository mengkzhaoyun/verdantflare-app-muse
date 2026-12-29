package channel

import (
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/json"
	"io"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"slices"
	"strconv"
	"time"

	"github.com/verdantflarehub/verdantflare-app-muse/internal/core"
)

// TextReaderBinding is supplied by the installation, never by the order.
type TextReaderBinding struct{ Origin, Token string }

var lookupID = regexp.MustCompile("^[a-zA-Z0-9_][a-zA-Z0-9_.:-]{0,191}$")
var lookupOrigin = regexp.MustCompile("^(https://[a-zA-Z0-9][a-zA-Z0-9.-]*|http://127[.]0[.]0[.]1)(:[1-9][0-9]{0,4})?$")
var lookupToken = regexp.MustCompile("^[!-~]{32,512}$")
var lookupDigest = regexp.MustCompile("^[a-f0-9]{64}$")

// NewTextLookup supplies DesktopHost.Lookup. No credential or endpoint is
// selected by the prompt, task record or caller. A single domain may be enabled.
func NewTextLookup(sc core.Scope, account string, bindings map[core.Media]TextReaderBinding) (func(context.Context, Principal, string) (ProjectTask, error), error) {
	return newLookup(sc, account, bindings, false, false)
}

// NewSubmissionLookup preserves the fixed Image output for Video admission.
// Text-only recovery still uses NewTextLookup and cannot receive frame tasks.
func NewSubmissionLookup(sc core.Scope, account string, bindings map[core.Media]TextReaderBinding) (func(context.Context, Principal, string) (ProjectTask, error), error) {
	return newLookup(sc, account, bindings, true, false)
}

// NewProjectImageLookup opts the installation into Image text and import
// admission. The revision comes only from the authorized Image journal.
func NewProjectImageLookup(sc core.Scope, account string, b TextReaderBinding) (func(context.Context, Principal, string) (ProjectTask, error), error) {
	return newLookup(sc, account, map[core.Media]TextReaderBinding{core.Image: b}, false, true)
}

func newLookup(sc core.Scope, account string, bindings map[core.Media]TextReaderBinding, frames, projects bool) (func(context.Context, Principal, string) (ProjectTask, error), error) {
	for _, v := range []string{sc.Org, sc.User, sc.Project, account} {
		if !lookupID.MatchString(v) {
			return nil, core.ErrInvalid
		}
	}
	fixed := make(map[core.Media]TextReaderBinding)
	for media, b := range bindings {
		if !validReader(media, b) {
			return nil, core.ErrInvalid
		}
		for _, other := range fixed {
			if b.Token == other.Token {
				return nil, core.ErrInvalid
			}
		}
		fixed[media] = b
	}
	if len(fixed) == 0 {
		return nil, core.ErrInvalid
	}
	client, err := domainClient()
	if err != nil {
		return nil, err
	}
	return func(ctx context.Context, p Principal, id string) (ProjectTask, error) {
		var task ProjectTask
		b, ok := fixed[p.Media]
		if !ok || p.Scope != sc || !lookupID.MatchString(id) {
			return task, core.ErrAccess
		}
		fields := []string{"text-v1", sc.Org, sc.User, sc.Project, string(p.Media), account, id}
		width := 2
		if projects {
			fields[0] = "image-v1"
			width = 3
		}
		if frames && p.Media == core.Video {
			fields[0] = "video-v1"
			width = 3
		}
		pair, err := readIdentity(ctx, client, b, "/internal/muse/text-intent", fields, width)
		if err != nil {
			return task, err
		}
		in, err := decode(bytes.NewReader(pair[1]))
		if err != nil || in.Task != id || in.Account != account || (in.Operation != "generate" && !(projects && in.Operation == "edit")) || in.Model != "muse-"+string(p.Media)+"-2" || !lookupID.MatchString(in.Key) || !lookupDigest.MatchString(in.Digest) {
			return task, core.ErrConflict
		}
		task.Scope.Org, task.Scope.User, task.Scope.Project = sc.Org, sc.User, sc.Project
		task.Media, task.Kind, task.Purpose, task.Intent = p.Media, "text", "generate", in
		if width == 3 {
			var values []string
			if json.Unmarshal(pair[2], &values) != nil || values == nil {
				return ProjectTask{}, core.ErrInvalid
			}
			if projects {
				return projectImageTask(task, values)
			}
			if len(values) != 0 && len(values) != 4 {
				return ProjectTask{}, core.ErrInvalid
			}
			if len(values) == 4 {
				slot, e := strconv.Atoi(values[1])
				if e != nil || slot < 0 || strconv.Itoa(slot) != values[1] || !frameTask.MatchString(values[0]) || !frameVersion.MatchString(values[2]) || !lookupDigest.MatchString(values[3]) {
					return ProjectTask{}, core.ErrInvalid
				}
				task.Kind, task.Purpose = "task_output", "first_frame"
				task.Frame = &RegisteredFrame{ImageTask: values[0], Slot: slot, Artifact: values[2], SHA256: values[3]}
			}
		}
		return task, nil
	}, nil
}

func projectImageTask(task ProjectTask, values []string) (ProjectTask, error) {
	operation := task.Intent.Operation
	if len(values) == 0 && operation == "generate" {
		return task, nil
	}
	if len(values) < 4 || len(values)%2 != 0 {
		return ProjectTask{}, core.ErrInvalid
	}
	task.Kind, task.Purpose, task.Scope.Revision = "user_import", values[0], values[1]
	values = values[2:]
	switch {
	case task.Purpose == "edit" && operation == "edit":
		task.Artifact, task.SHA256 = values[0], values[1]
		values = values[2:]
	case task.Purpose == "reference" && operation == "generate":
	default:
		return ProjectTask{}, core.ErrConflict
	}
	for len(values) > 0 {
		task.References = append(task.References, core.Reference{Artifact: values[0], SHA256: values[1]})
		values = values[2:]
	}
	pin := core.ProjectInput{Revision: task.Scope.Revision, Artifact: task.Artifact, SHA256: task.SHA256, References: task.References}
	if !pin.ValidImageInput(operation) {
		return ProjectTask{}, core.ErrInvalid
	}
	return task, nil
}

func validReader(media core.Media, b TextReaderBinding) bool {
	u, err := url.Parse(b.Origin)
	if (media != core.Image && media != core.Video) || err != nil || !lookupOrigin.MatchString(b.Origin) || !lookupToken.MatchString(b.Token) {
		return false
	}
	if port := u.Port(); port != "" {
		n, e := strconv.Atoi(port)
		if e != nil || n > 65535 {
			return false
		}
	}
	return true
}

// Domain roots must not extend trust for discovery or catalog publication.
func domainClient() (*http.Client, error) {
	client := privateClient()
	path := os.Getenv("MUSE_DOMAIN_CA_FILE")
	if path != "" {
		if !filepath.IsAbs(path) {
			return nil, core.ErrInvalid
		}
		data, err := os.ReadFile(path)
		roots := x509.NewCertPool()
		if err != nil || !roots.AppendCertsFromPEM(data) {
			return nil, core.ErrInvalid
		}
		client.Transport.(*http.Transport).TLSClientConfig = &tls.Config{RootCAs: roots, MinVersion: tls.VersionTLS12}
	}
	return client, nil
}

func privateClient() *http.Client {
	return &http.Client{Timeout: 5 * time.Second, Transport: &http.Transport{DisableCompression: true, MaxResponseHeaderBytes: 8192, IdleConnTimeout: 30 * time.Second}, CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse }}
}

func readIdentity(ctx context.Context, client *http.Client, b TextReaderBinding, path string, fields []string, width int) ([]json.RawMessage, error) {
	data, _ := json.Marshal(fields)
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, b.Origin+path, bytes.NewReader(data))
	if err != nil {
		return nil, core.ErrInvalid
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+b.Token)
	response, err := client.Do(req)
	if err != nil {
		return nil, core.ErrAccess
	}
	defer response.Body.Close()
	if response.StatusCode != 200 || !slices.Equal(response.Header.Values("Content-Type"), []string{"application/json"}) || len(response.Header.Values("Content-Encoding")) != 0 {
		return nil, core.ErrAccess
	}
	raw, err := io.ReadAll(io.LimitReader(response.Body, 8193))
	var pair []json.RawMessage
	var echo []string
	if err != nil || len(raw) > 8192 || json.Unmarshal(raw, &pair) != nil || len(pair) != width || json.Unmarshal(pair[0], &echo) != nil || !slices.Equal(echo, fields) {
		return nil, core.ErrInvalid
	}
	return pair, nil
}

// NewImageSourceLookup checks the Video selection against an independently
// authorized Image registration. Only Image supplies the parent order ID.
func NewImageSourceLookup(sc core.Scope, account string, b TextReaderBinding) (func(context.Context, core.Scope, string, RegisteredFrame) (core.ImageSource, error), error) {
	if !validReader(core.Image, b) || !lookupID.MatchString(account) || !lookupID.MatchString(sc.Org) || !lookupID.MatchString(sc.User) || !lookupID.MatchString(sc.Project) {
		return nil, core.ErrInvalid
	}
	client, err := domainClient()
	if err != nil {
		return nil, err
	}
	return func(ctx context.Context, scope core.Scope, bound string, frame RegisteredFrame) (core.ImageSource, error) {
		if scope != sc || bound != account || !frameTask.MatchString(frame.ImageTask) || !frameVersion.MatchString(frame.Artifact) || !lookupDigest.MatchString(frame.SHA256) || frame.Slot < 0 {
			return core.ImageSource{}, core.ErrAccess
		}
		fields := []string{"image-frame-v1", sc.Org, sc.User, sc.Project, "image", account, frame.Artifact}
		row, err := readIdentity(ctx, client, b, "/internal/muse/image-frame", fields, 3)
		if err != nil {
			return core.ImageSource{}, err
		}
		var values []string
		var id string
		expected := []string{frame.ImageTask, strconv.Itoa(frame.Slot), frame.Artifact, frame.SHA256}
		if json.Unmarshal(row[1], &values) != nil || !slices.Equal(values, expected) || json.Unmarshal(row[2], &id) != nil || !lookupID.MatchString(id) {
			return core.ImageSource{}, core.ErrConflict
		}
		return core.ImageSource{ID: id, Slot: frame.Slot, SHA256: frame.SHA256}, nil
	}, nil
}
