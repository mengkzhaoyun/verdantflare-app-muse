import unittest
from unittest.mock import Mock, patch

from muse_managed import dispatch_managed, managed_reader
from muse_project import ProjectScope


class ManagedTest(unittest.TestCase):
    def test_order_trust_rejects_plaintext_and_invalid_roots(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        base = dict(media="image", token="x"*32, scope=ProjectScope("org", "owner", "project", "rev"))
        with TemporaryDirectory() as root, patch("muse_managed.httpx.Client") as client:
            bad = Path(root) / "bad.pem"
            bad.write_bytes(b"broken")
            for origin, ca in (("https://private", "relative.pem"), ("https://private", str(bad)),
                               ("http://127.0.0.1", str(bad)), ("https://private", str(bad)+".missing")):
                with patch.dict("os.environ", MUSE_ORDER_CA_FILE=ca), self.assertRaises((ValueError, OSError)):
                    with managed_reader(origin=origin, **base):
                        self.fail("unexpected client")
            client.assert_not_called()

    def test_submission_checks_host_before_read_and_again_before_post(self):
        cfg = dict(origin="https://muse.internal", media="image", token="x" * 32,
                   scope=ProjectScope("org", "owner", "project", "rev"), task="task", account="account")
        journal, store = Mock(), Mock()
        with patch("muse_managed.httpx.Client") as client:
            for denied in (False, None, 1):
                with self.assertRaisesRegex(ValueError, "project_access_denied"):
                    dispatch_managed(journal, store, authorize=Mock(return_value=denied), **cfg)
            journal.dispatch.assert_not_called()
            client.assert_not_called()
            journal.dispatch.side_effect = lambda _, orders, submit, **kw: submit(orders)
            with self.assertRaisesRegex(ValueError, "project_access_denied"):
                dispatch_managed(journal, store, authorize=Mock(side_effect=[True, False]), **cfg)
            journal.load.assert_not_called()
            client.return_value.__enter__.return_value.post.assert_not_called()

    def test_invalid_binding_before_transport(self):
        base = dict(origin="https://muse.internal", media="image", token="x" * 32,
                    scope=ProjectScope("org", "owner", "project", "rev"))
        with patch("muse_managed.httpx.Client") as client:
            for field, values in {
                "origin": ["http://remote", "http://127.0.0.1:65536", "https://user@host",
                           "https://host/path", "https://host?token", "https://host#fragment"],
                "token": ["x" * 31, "x" * 32 + "\n"],
                "scope": [ProjectScope("org", "", "project", "rev")],
                "media": ["management", "image-mcp"],
            }.items():
                for value in values:
                    with self.subTest(field=field), self.assertRaises(ValueError):
                        with managed_reader(**dict(base, **{field: value})):
                            self.fail("accepted invalid binding")
            client.assert_not_called()
