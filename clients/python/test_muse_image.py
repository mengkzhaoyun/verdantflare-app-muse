import os
from io import BytesIO
from pathlib import Path
import unittest
from hashlib import sha256
from unittest.mock import patch

import httpx
from PIL import Image

from muse_image import inspect_image
from muse_orders import Orders


def sample(fmt, orientation=1):
    with Image.new("RGB", (16, 8)) as image, BytesIO() as output:
        exif = Image.Exif()
        exif[274] = orientation
        image.save(output, format=fmt, exif=exif)
        return output.getvalue()


class ImageTest(unittest.TestCase):
    def test_static_files_and_display_orientation(self):
        for mime, fmt in (("image/png", "PNG"), ("image/webp", "WEBP"), ("image/jpeg", "JPEG")):
            for orientation, aspect in ((1, "2:1"), (6, "1:2")):
                data = sample(fmt, orientation)
                info = inspect_image(data, mime)
                self.assertEqual(info, dict(mime=mime, width=16, height=8,
                                            orientation=orientation, aspect_ratio=aspect))
                for broken in (data[:-1], data[:len(data)//2]):
                    with self.assertRaisesRegex(ValueError, "invalid_image"):
                        inspect_image(broken, mime)

    def test_header_valid_but_payload_mismatched(self):
        for data in (sample("PNG"), b"bad", sample("WEBP")[:-5]):
            def response(request):
                return httpx.Response(200, content=data, headers={
                    "X-Schema-Version": "1", "X-Call-ID": "call", "X-Output-Index": "0",
                    "Content-Type": "image/webp", "X-Content-SHA256": sha256(data).hexdigest()})
            with httpx.Client(base_url="https://local.invalid", transport=httpx.MockTransport(response)) as client:
                with self.assertRaisesRegex(ValueError, "invalid_image"):
                    Orders(client, "image").result("call")

    def test_non_static_and_unsafe_decoder(self):
        with Image.new("RGB", (8, 8)) as a, Image.new("RGB", (8, 8), "white") as b, BytesIO() as stream:
            a.save(stream, format="PNG", append_images=[b], save_all=True)
            with self.assertRaisesRegex(ValueError, "invalid_image"):
                inspect_image(stream.getvalue(), "image/png")
        data = sample("PNG")
        with patch("PIL.ImageFile.LOAD_TRUNCATED_IMAGES", True), self.assertRaisesRegex(
                ValueError, "image_decoder_not_strict"):
            inspect_image(data, "image/png")
        with patch("PIL.Image.MAX_IMAGE_PIXELS", 1), self.assertRaisesRegex(ValueError, "invalid_image"):
            inspect_image(data, "image/png")

    @unittest.skipUnless(os.getenv("MUSE_LOCAL_FIXTURES"), "requires archived Muse images")
    def test_archived_images(self):
        for name, width, height, ratio in (("I2-tekapo.webp", 1280, 1920, "2:3"),
                                           ("I3-lake.webp", 2048, 1152, "16:9"),
                                           ("I4-gold.webp", 2048, 1152, "16:9"),
                                           ("I5-iceland.webp", 2048, 1152, "16:9")):
            data = (Path(os.environ["MUSE_LOCAL_FIXTURES"]) / name).read_bytes()
            info = inspect_image(data, "image/webp")
            self.assertEqual((info["width"], info["height"], info["aspect_ratio"]), (width, height, ratio))
            with self.assertRaisesRegex(ValueError, "invalid_image"):
                inspect_image(data[:len(data)//2], "image/webp")
