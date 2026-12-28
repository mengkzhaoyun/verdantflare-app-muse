"""Decode an original still without changing its bytes or preserving private tags."""
from dataclasses import dataclass
from fractions import Fraction
from io import BytesIO
import warnings


@dataclass(frozen=True)
class ImageOriginal:
    """Trusted manifest entry supplied independently of the download response."""
    call_id: str
    slot: int
    sha256: str
    size: int
    width: int
    height: int

    def check(self, call, slot, digest, size, info):
        if (any(type(v) is not int for v in (self.slot, self.size, self.width, self.height))
                or (self.call_id, self.slot, self.sha256, self.size, self.width, self.height)
                != (call, slot, digest, size, info["width"], info["height"])):
            raise ValueError("image_manifest_mismatch")


def inspect_image(data, mime):
    try:
        from PIL import Image, ImageFile
    except ImportError:
        raise ValueError("image_decoder_unavailable") from None
    if ImageFile.LOAD_TRUNCATED_IMAGES:
        raise ValueError("image_decoder_not_strict")
    formats = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}
    if not isinstance(data, bytes) or not data or mime not in formats:
        raise ValueError("invalid_image")
    if ((mime == "image/webp" and int.from_bytes(data[4:8], "little") + 8 != len(data))
            or (mime == "image/png" and not data.endswith(b"\x00\x00\x00\x00IEND\xaeB\x60\x82"))
            or (mime == "image/jpeg" and not data.endswith(b"\xff\xd9"))):
        raise ValueError("invalid_image")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(data), formats=[formats[mime]]) as check:
                check.verify()
            with Image.open(BytesIO(data), formats=[formats[mime]]) as image:
                if image.format != formats[mime] or getattr(image, "n_frames", 1) != 1:
                    raise ValueError
                image.load()
                width, height = image.size
                orientation = image.getexif().get(274, 1)
                if type(orientation) is not int or not 1 <= orientation <= 8:
                    raise ValueError
                ratio = Fraction(height, width) if orientation >= 5 else Fraction(width, height)
                return dict(mime=mime, width=width, height=height, orientation=orientation,
                            aspect_ratio=f"{ratio.numerator}:{ratio.denominator}")
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError,
            Image.DecompressionBombWarning, ArithmeticError, TypeError, IndexError):
        raise ValueError("invalid_image") from None
