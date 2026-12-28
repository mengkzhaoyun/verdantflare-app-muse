import unittest
from unittest.mock import patch

from muse_managed import managed_reader
from muse_project import ProjectScope


class ManagedTest(unittest.TestCase):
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
