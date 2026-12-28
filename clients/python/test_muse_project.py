from dataclasses import replace
from hashlib import sha256
import unittest

from muse_project import PinnedMedia, ProjectMismatch, ProjectScope, read_project_media


class ProjectTest(unittest.TestCase):
    def setUp(self):
        self.scope = ProjectScope("org", "owner", "project", "revision")
        self.data = b"verified media"
        self.version = "00000000-0000-7000-8000-000000000001"
        self.pin = PinnedMedia("media/a.webp", "vfa1_" + self.version,
                               sha256(self.data).hexdigest(), len(self.data), "image/webp")
        self.ref = dict(store_id="store", artifact_id="asset", version_id=self.version)
        self.member = dict(path=self.pin.path, role="image", content_ref=self.ref)
        self.opened = dict(project_id="project", revision_id="revision",
                           head_revision_id="newer", can_write=True,
                           access_sources=[dict(kind="ownership", role="owner")],
                           manifest=dict(project_id="project", files=[self.member]))
        self.meta = dict(self.ref, created_by="owner", organization_id="org",
                         sha256=self.pin.sha256, size=len(self.data), mime=self.pin.mime,
                         source=dict(kind="user_import", project_id="project"))
        self.receipt = dict(status="hit", artifact_id=self.pin.artifact_id,
                            size=len(self.data), mime=self.pin.mime, sha256=self.pin.sha256)
        self.target = ("/v2/artifacts/" + self.version + "/content?store_id=store&artifact_id=asset"
                       "&project_id=project&project_revision_id=revision")
        self.requests = []
        self.transfers = 0

    def call(self, name, args):
        self.requests.append(name)
        if name == "artifact.lookup":
            self.assertEqual(args, dict(project_id="project", artifact_id=self.pin.artifact_id))
            return self.receipt
        if name == "project.open":
            self.assertEqual(args, dict(project_id="project", revision_id="revision", require_write=True))
            return self.opened
        self.assertEqual(name, "artifact.read")
        if args["mode"] == "metadata":
            self.assertEqual(args["access"], dict(project_id="project", project_revision_id="revision"))
            self.assertEqual(args["content_ref"], self.ref)
            return dict(mode="metadata", version=self.meta)
        self.assertEqual(args, dict(project_id="project", revision_id="revision",
                                    mode="download", artifact_id=self.pin.artifact_id))
        return dict(self.receipt, content_path=self.target)

    def get(self, target, stream, size):
        self.transfers += 1
        self.assertEqual(target, self.target)
        self.assertEqual(size, self.pin.size)
        stream.write(self.data[:3])
        stream.write(self.data[3:])

    def read(self, purpose="first_frame"):
        return read_project_media(self.call, self.get, self.scope, self.pin, purpose=purpose)

    def test_pinned_revision_not_head(self):
        for purpose in ("first_frame", "reference", "edit", "review"):
            with self.read(purpose) as stream:
                self.assertEqual(stream.read(), self.data)
            self.assertTrue(stream.closed)
        self.assertEqual(self.transfers, 4)

    def test_video_is_not_an_input_image(self):
        self.pin = replace(self.pin, path="media/a.mp4", mime="video/mp4")
        self.member.update(path=self.pin.path, role="video")
        self.meta["mime"] = self.receipt["mime"] = "video/mp4"
        for purpose in ("edit", "reference", "first_frame"):
            with self.assertRaises(ProjectMismatch):
                self.read(purpose)
        self.assertFalse(self.requests)
        with self.read("review") as stream:
            self.assertEqual(stream.read(), self.data)

    def test_wrong_version_or_scope_before_download(self):
        for record, key, wrong in (
            (self.receipt, "artifact_id", "different"),
            (self.receipt, "status", "pending"),
            (self.opened, "access_sources", []),
            (self.opened, "can_write", False),
            (self.opened, "revision_id", "newer"),
            (self.opened["manifest"], "project_id", "another"),
            (self.opened["manifest"], "files", []),
            (self.opened["manifest"], "files", [self.member, self.member]),
            (self.member, "role", "video"),
            (self.ref, "version_id", "different"),
            (self.meta, "created_by", "other"),
            (self.meta, "organization_id", "other"),
            (self.meta, "store_id", "other"),
            (self.meta, "artifact_id", "other"),
            (self.meta, "sha256", "0" * 64),
            (self.meta, "size", True),
            (self.meta["source"], "project_id", "other"),
            (self.meta["source"], "kind", "generated"),
        ):
            with self.subTest(key=key, wrong=wrong):
                original = record[key]
                record[key] = wrong
                try:
                    with self.assertRaises(ProjectMismatch):
                        self.read()
                finally:
                    record[key] = original
        self.assertEqual(self.transfers, 0)

    def test_no_fallback_or_redirect(self):
        valid = self.target
        for wrong in (valid.replace("asset", "other"), valid + "&project_id=project",
                      valid.replace("=revision", "=latest"), "https://example.invalid" + valid,
                      valid.replace(self.version, "other"), valid + "#fragment"):
            self.target = wrong
            with self.assertRaises(ProjectMismatch):
                self.read()
        self.assertEqual(self.transfers, 0)

    def test_corrupt_or_truncated_content_never_returned(self):
        valid = self.data
        for wrong in (valid[:-1], valid + b"!", b"X" + valid[1:]):
            self.data = wrong
            with self.assertRaises(ProjectMismatch):
                self.read()
        self.assertEqual(self.transfers, 3)
