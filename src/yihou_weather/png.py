"""Read the exact validated bytes of an opaque NOTE4 monochrome PNG."""

import hashlib
from io import BytesIO
from pathlib import Path
import struct

from PIL import Image

MAX_PNG_BYTES = 1024 * 1024


def read_png(path: Path) -> tuple[bytes, str]:
    try:
        with path.open("rb") as stream:
            data = stream.read(MAX_PNG_BYTES + 1)
        if (len(data) > MAX_PNG_BYTES or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
                or struct.unpack_from(">IIBB", data, 16) != (400, 300, 1, 0)):
            raise ValueError
        with Image.open(BytesIO(data)) as image:
            if (image.format, image.size, image.mode) != ("PNG", (400, 300), "1"):
                raise ValueError
            if image.get_format_mimetype() == "image/apng" or "transparency" in image.info:
                raise ValueError
            image.verify()
        with Image.open(BytesIO(data)) as image:
            image.load()
    except (OSError, ValueError, struct.error, SyntaxError):
        raise ValueError("Invalid NOTE4 monochrome PNG.") from None
    return data, hashlib.sha256(data).hexdigest()


def verify_png(path: Path) -> str:
    return read_png(path)[1]
