from io import BytesIO

import numpy as np
from PIL import Image

from app.services.spherex_cube import render_preview_png


def test_png_preserves_array_orientation_and_mask():
    plane = np.arange(64, dtype=np.float32).reshape(8, 8)
    plane[0, 0] = np.nan
    png = render_preview_png(plane)

    with Image.open(BytesIO(png)) as image:
        rgba = image.convert("RGBA")
        assert rgba.size == (8, 8)
        # Pixel coordinates follow the source array's row and column order.
        assert rgba.getpixel((0, 0))[3] == 0
        assert rgba.getpixel((1, 0))[3] == 255
        assert rgba.getpixel((0, 1))[3] == 255
        assert rgba.getpixel((7, 7))[3] == 255
        assert rgba.getpixel((7, 7))[0] > rgba.getpixel((1, 0))[0]
        assert rgba.getpixel((1, 0))[0] < rgba.getpixel((0, 1))[0]
