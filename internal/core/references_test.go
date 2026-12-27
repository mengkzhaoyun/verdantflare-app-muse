package core

import "testing"

func TestOrderedReferenceRecovery(t *testing.T) {
	for _, op := range []string{"generate", "edit"} {
		t.Run(op, func(t *testing.T) {
			ctx := t.Context()
			s, path := setup(t)
			a := ReferenceData{"vfa1_00000000-0000-7000-8000-000000000001", []byte("first")}
			b := ReferenceData{"vfa1_00000000-0000-7000-8000-000000000002", []byte("second")}
			pin := ProjectInput{Revision: "00000000-0000-0000-0000-000000000004", References: []Reference{
				{b.Artifact, hash(b.Data)}, {a.Artifact, hash(a.Data)},
			}}
			var base []byte
			if op == "edit" {
				base = []byte("base")
				pin.Artifact = "vfa1_00000000-0000-7000-8000-000000000003"
				pin.SHA256 = hash(base)
			}
			plain := request(Image, op)
			plain.Operation = op
			r := plain
			r.Import = &pin
			_, err := s.Enqueue(ctx, r)
			must(t, err)
			must(t, s.Close())
			s = database(t, path)
			got, err := s.RecoverRequest(ctx, plain)
			must(t, err)
			if got.Import == nil || !got.Import.matches(pin) {
				t.Fatal("references changed")
			}
			swapped := pin
			swapped.References = []Reference{pin.References[1], pin.References[0]}
			r.Import = &swapped
			_, err = s.RecoverRequest(ctx, r)
			expect(t, err, ErrConflict)
			_, err = s.Enqueue(ctx, r)
			expect(t, err, ErrConflict)
			for _, bad := range [][]ReferenceData{nil, {a, b}, {b}, {b, a, b}, {b, {a.Artifact, b.Data}}, {b, {b.Artifact, a.Data}}} {
				_, err = s.ClaimImport(ctx, got, base, bad...)
				expect(t, err, ErrIntegrity)
			}
			_, err = s.ClaimImport(ctx, got, a.Data, b, a)
			expect(t, err, ErrIntegrity)
			_, err = s.ClaimImport(ctx, got, base, b, a)
			must(t, err)
		})
	}
}
