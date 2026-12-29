package core

import (
	"bufio"
	"bytes"
	"context"
	"io"
	"strings"
	"testing"
)

type transferFixture struct {
	*bytes.Reader
	grants bytes.Buffer
}

func (f *transferFixture) Write(data []byte) (int, error) { return f.grants.Write(data) }
func (f *transferFixture) Close() error                   { return nil }

func TestOriginalTransferStops(t *testing.T) {
	const block = 196608
	for _, test := range []struct {
		name    string
		payload string
		deny    int
		count   int
		want    error
	}{
		{"revoked", strings.Repeat("x", block+1), 2, 1, ErrAccess},
		{"short", "x", 0, 1, io.ErrUnexpectedEOF},
		{"no-final", strings.Repeat("x", block+1), 0, 2, io.ErrUnexpectedEOF},
		{"wrong-final", strings.Repeat("x", block+1) + "[]\n", 0, 2, ErrInvalid},
	} {
		t.Run(test.name, func(t *testing.T) {
			f := &transferFixture{Reader: bytes.NewReader([]byte(test.payload))}
			checks := 0
			stream := originalTransfer{pipe: f, in: bufio.NewReader(f), size: block + 1, check: func(context.Context) error {
				checks++
				if checks == test.deny {
					return ErrAccess
				}
				return nil
			}}
			seen, _, data, err := stream.ReadOriginal(t.Context(), WebsiteJob{Media: Video}, 0)
			if seen != (DesktopEvidence{}) || data != nil || err != test.want || !bytes.Equal(f.grants.Bytes(), bytes.Repeat([]byte{1}, test.count)) {
				t.Fatal("unexpected transfer", err, f.grants.Len())
			}
		})
	}
}
