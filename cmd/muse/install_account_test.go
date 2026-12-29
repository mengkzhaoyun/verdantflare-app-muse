package main

import (
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"strings"
	"testing"
)

func TestInstaller(t *testing.T) {
	const pod = "muse-channel-abcde-12345"
	account := "muse_" + strings.Repeat("b", 64)
	for _, scenario := range []string{"verify", "create", "existing", "replaced", "wrong-owner", "unmanaged", "not-ready", "missing", "malformed", "truncated"} {
		t.Run(scenario, func(t *testing.T) {
			writes, reads, execs := 0, 0, 0
			run := func(input []byte, args ...string) ([]byte, error) {
				switch args[0] {
				case "get":
					kind, name := args[1], args[2]
					meta := map[string]any{"name": name, "namespace": namespace, "uid": name, "labels": map[string]string{"app.kubernetes.io/name": "muse-channel", "apps.verdantflare.com/managed": "true"}}
					switch kind {
					case "pod":
						reads++
						if scenario == "replaced" && reads == 2 {
							meta["uid"] = "other"
						}
						meta["ownerReferences"] = []any{map[string]any{"name": "muse-channel-abcde", "uid": "muse-channel-abcde", "kind": "ReplicaSet", "controller": true}}
					case "ReplicaSet":
						meta["ownerReferences"] = []any{map[string]any{"name": "muse-channel", "uid": "muse-channel", "kind": "Deployment", "controller": scenario != "wrong-owner"}}
					case "Deployment":
						if scenario != "unmanaged" {
							meta["annotations"] = map[string]string{"station.verdantflare.com/app-id": "muse"}
						}
					default:
						t.Fatal("unexpected read")
					}
					return json.Marshal(map[string]any{"metadata": meta, "status": map[string]any{"phase": "Running", "containerStatuses": []any{map[string]any{"name": "browser", "ready": true}, map[string]any{"name": "gateway", "ready": scenario != "not-ready"}}}})
				case "exec":
					execs++
					if strings.Join(args, " ") != "exec -i "+pod+" -c gateway -- /muse seal-installation" {
						t.Fatal("exec boundary")
					}
					if scenario == "missing" {
						return nil, errInstallation
					}
					if len(input) < 2 || int(binary.BigEndian.Uint16(input)) != len(input)-2 {
						t.Fatal("invalid frame")
					}
					k, err := x509.ParsePKCS1PublicKey(input[2:])
					if err != nil {
						t.Fatal(err)
					}
					data := account + "\n"
					if scenario == "malformed" {
						data += data
					}
					blob, err := rsa.EncryptOAEP(sha256.New(), rand.Reader, k, []byte(data), []byte(purpose))
					if scenario == "truncated" {
						blob = blob[:30]
					}
					return blob, err
				case "create":
					writes++
					if strings.Join(args, " ") != "create -f - -o name" {
						t.Fatal("non-create or exposed argument")
					}
					var obj struct {
						Kind, Type     string
						Immutable      bool
						Metadata, Data map[string]string
					}
					if json.Unmarshal(input, &obj) != nil || obj.Kind != "Secret" || obj.Type != "Opaque" || !obj.Immutable || len(obj.Data) != 1 || obj.Metadata["name"] != "muse-installation-account" || obj.Metadata["namespace"] != namespace || obj.Data["MUSE_ACCOUNT"] != base64.StdEncoding.EncodeToString([]byte(account)) {
						t.Fatal("bad secret")
					}
					if scenario == "existing" {
						return nil, errors.New("private details")
					}
					return []byte("ok"), nil
				}
				t.Fatal("unexpected action")
				return nil, nil
			}
			action := "create"
			if scenario == "verify" {
				action = "verify"
			}
			err := installAccount(run, pod, action)
			if (err == nil) != (scenario == "create" || scenario == "verify") || err != nil && err != errInstallation {
				t.Fatal("wrong result")
			}
			if writes > 1 || (writes == 1) != (scenario == "create" || scenario == "existing") {
				t.Fatal("unsafe write")
			}
			if execs > 1 || (execs == 0) != (scenario == "unmanaged" || scenario == "not-ready" || scenario == "wrong-owner") {
				t.Fatal("wrong target")
			}
		})
	}
	if installAccount(nil, "--other", "verify") == nil || installAccount(nil, pod, "replace") == nil {
		t.Fatal("invalid command")
	}
}
