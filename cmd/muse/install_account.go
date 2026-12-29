package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"regexp"
	"time"
)

var errInstallation = errors.New("installation handoff failed")
var accountLine = regexp.MustCompile("^muse_[0-9a-f]{64}\\n$")
var podName = regexp.MustCompile("^muse-channel-[a-z0-9]{1,16}-[a-z0-9]{5}$")

const namespace = "verdantflare-app"
const purpose = "muse-installation-account-v1"

// Read only the short, fixed-format line from a subprocess that independently
// verified the owner. No client-supplied account value is accepted.
func readAccount(ctx context.Context, executable string) ([]byte, error) {
	r, w, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer r.Close()
	cmd := exec.CommandContext(ctx, executable, "installation-account")
	cmd.ExtraFiles = []*os.File{w}
	err = cmd.Start()
	w.Close()
	if err != nil {
		return nil, errInstallation
	}
	data, err := io.ReadAll(io.LimitReader(r, 71))
	r.Close()
	if cmd.Wait() != nil || err != nil || !accountLine.Match(data) {
		return nil, errInstallation
	}
	return data, nil
}

func sealInstallation(ctx context.Context, src io.Reader, dst io.Writer, executable string) error {
	// The exec transport may keep stdin open until the remote process exits.
	// Read exactly one length-prefixed key without waiting for an EOF.
	var size uint16
	if binary.Read(src, binary.BigEndian, &size) != nil || size == 0 || size > 1024 {
		return errInstallation
	}
	raw := make([]byte, size)
	if _, err := io.ReadFull(src, raw); err != nil {
		return errInstallation
	}
	pub, err := x509.ParsePKCS1PublicKey(raw)
	if err != nil || pub.N.BitLen() != 3072 || pub.E != 65537 {
		return errInstallation
	}
	data, err := readAccount(ctx, executable)
	if err != nil {
		return errInstallation
	}
	sealed, err := rsa.EncryptOAEP(sha256.New(), rand.Reader, pub, data, []byte(purpose))
	if err != nil {
		return errInstallation
	}
	n, err := dst.Write(sealed)
	if err != nil || n != len(sealed) {
		return errInstallation
	}
	return nil
}

type clusterCommand func([]byte, ...string) ([]byte, error)

func clusterClient(ctx context.Context, name string) clusterCommand {
	return func(input []byte, args ...string) ([]byte, error) {
		cmd := exec.CommandContext(ctx, "kubectl", append([]string{"--context", name, "--namespace", namespace, "--request-timeout=35s"}, args...)...)
		cmd.Stdin = bytes.NewReader(input)
		return cmd.Output()
	}
}

type installedResource struct {
	Metadata struct {
		Name, Namespace, UID string
		Labels, Annotations  map[string]string
		DeletionTimestamp    *string
		OwnerReferences      []struct {
			Kind, Name, UID string
			Controller      bool
		}
	}
	Status struct {
		Phase             string
		ContainerStatuses []struct {
			Name  string
			Ready bool
		}
	}
}

func managedPod(run clusterCommand, pod string) (string, error) {
	get := func(kind, name string) (installedResource, error) {
		var r installedResource
		raw, err := run(nil, "get", kind, name, "-o", "json")
		if err != nil || json.Unmarshal(raw, &r) != nil || r.Metadata.Name != name || r.Metadata.UID == "" || r.Metadata.Namespace != namespace || r.Metadata.DeletionTimestamp != nil ||
			r.Metadata.Labels["app.kubernetes.io/name"] != "muse-channel" {
			return r, errInstallation
		}
		return r, nil
	}
	p, err := get("pod", pod)
	if err != nil || p.Status.Phase != "Running" || len(p.Status.ContainerStatuses) != 2 {
		return "", errInstallation
	}
	ready := map[string]bool{}
	for _, c := range p.Status.ContainerStatuses {
		ready[c.Name] = c.Ready
	}
	if !ready["gateway"] || !ready["browser"] {
		return "", errInstallation
	}
	current := p
	for _, kind := range []string{"ReplicaSet", "Deployment"} {
		owners := current.Metadata.OwnerReferences
		if len(owners) != 1 || owners[0].Kind != kind || !owners[0].Controller {
			return "", errInstallation
		}
		o := owners[0]
		if kind == "ReplicaSet" && !regexp.MustCompile("^muse-channel-[a-z0-9]{1,16}$").MatchString(o.Name) || kind == "Deployment" && o.Name != "muse-channel" {
			return "", errInstallation
		}
		current, err = get(kind, o.Name)
		if err != nil || current.Metadata.UID != o.UID {
			return "", errInstallation
		}
	}
	if current.Metadata.Labels["apps.verdantflare.com/managed"] != "true" || current.Metadata.Annotations["station.verdantflare.com/app-id"] != "muse" {
		return "", errInstallation
	}
	return p.Metadata.UID, nil
}

func installAccount(run clusterCommand, pod, action string) error {
	if !podName.MatchString(pod) || action != "verify" && action != "create" {
		return errInstallation
	}
	uid, err := managedPod(run, pod)
	if err != nil {
		return errInstallation
	}
	key, err := rsa.GenerateKey(rand.Reader, 3072)
	if err != nil {
		return errInstallation
	}
	raw := x509.MarshalPKCS1PublicKey(&key.PublicKey)
	frame := binary.BigEndian.AppendUint16(nil, uint16(len(raw)))
	sealed, err := run(append(frame, raw...), "exec", "-i", pod, "-c", "gateway", "--", "/muse", "seal-installation")
	if err != nil || len(sealed) != key.Size() {
		return errInstallation
	}
	line, err := rsa.DecryptOAEP(sha256.New(), rand.Reader, key, sealed, []byte(purpose))
	if err != nil || !accountLine.Match(line) {
		return errInstallation
	}
	again, err := managedPod(run, pod)
	if err != nil || again != uid {
		return errInstallation
	}
	if action == "verify" {
		return nil
	}
	secret, _ := json.Marshal(map[string]any{
		"apiVersion": "v1", "kind": "Secret", "immutable": true, "type": "Opaque",
		"metadata": map[string]string{"namespace": namespace, "name": "muse-installation-account"},
		"data":     map[string]string{"MUSE_ACCOUNT": base64.StdEncoding.EncodeToString(line[:len(line)-1])},
	})
	if _, err = run(secret, "create", "-f", "-", "-o", "name"); err != nil {
		return errInstallation
	}
	return nil
}

func installationCommand(parent context.Context, mode string, args []string) error {
	ctx, cancel := context.WithTimeout(parent, 90*time.Second)
	defer cancel()
	if len(args) == 1 && args[0] == "seal-installation" && mode == "managed" {
		return sealInstallation(ctx, os.Stdin, os.Stdout, "/muse")
	}
	if len(args) == 4 && args[0] == "install-account" && mode == "" && regexp.MustCompile("^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}$").MatchString(args[1]) {
		return installAccount(clusterClient(ctx, args[1]), args[2], args[3])
	}
	return errInstallation
}
