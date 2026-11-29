"""Validate the bounded FITS reader against a live NASA/IPAC IRSA DR1 cube."""

from __future__ import annotations

import argparse
import json
from io import BytesIO
from pathlib import Path

import numpy as np
from astropy.io import fits
from astropy.wcs import WCS
from PIL import Image

from app.services.spherex_cube import (
    discover_cube_products,
    download_cube_file,
    inspect_cube,
    render_preview_png,
)


DEFAULT_FIELDS = (
    ("IRSA notebook example (Npix445)", 60.8109955, 51.3404038),
    ("TimeLens reference field", 127.69444, -39.17760),
    ("WISE 0855", 133.795, -7.245),
    ("Barnard's Star", 269.452, 4.693),
    ("Epsilon Indi", 330.84, -56.786),
)


def find_product(ra_deg: float | None, dec_deg: float | None, radius_arcsec: float):
    if (ra_deg is None) != (dec_deg is None):
        raise ValueError("--ra and --dec must be supplied together")

    fields = (
        (("requested coordinates", float(ra_deg), float(dec_deg)),)
        if ra_deg is not None
        else DEFAULT_FIELDS
    )
    attempts = []
    for label, ra, dec in fields:
        try:
            products = discover_cube_products(ra, dec, radius_arcsec)
            if products:
                return label, ra, dec, products[0]
            attempts.append(f"{label}: no DR1 cube product returned")
        except Exception as exc:
            attempts.append(f"{label}: {type(exc).__name__}: {exc}")
    raise RuntimeError("No live DR1 cube product found. " + " | ".join(attempts))


def validate_product(product: dict, channel_index: int, query_ra: float, query_dec: float):
    with download_cube_file(product["access_url"]) as cube_path:
        file_size = Path(cube_path).stat().st_size
        metadata, plane = inspect_cube(
            cube_path,
            channel_index,
            ra_deg=query_ra,
            dec_deg=query_dec,
        )
        if metadata["synthetic"] is not False:
            raise AssertionError("FITS metadata must identify an archive-backed product")
        if metadata["channel_number"] != channel_index + 1:
            raise AssertionError("Channel index and reported channel number disagree")
        if metadata["valid_pixel_count"] < 1:
            raise AssertionError("Selected channel has no finite covered pixels")
        if list(plane.shape) != metadata["image_shape"]:
            raise AssertionError("Selected FITS plane shape disagrees with metadata")

        with fits.open(cube_path, memmap=False) as hdus:
            celestial = WCS(hdus["IMAGE"].header, fobj=hdus).celestial
            if not celestial.has_celestial:
                raise AssertionError("Real IMAGE HDU does not contain celestial WCS")

        # Pick a finite pixel whose value differs from the vertically mirrored row.
        # The preview must preserve the FITS (x, y) raster order.
        height, width = plane.shape
        rows, columns = np.indices(plane.shape)
        interior = (
            np.isfinite(plane)
            & (rows >= 16)
            & (rows < height - 16)
            & (columns >= 16)
            & (columns < width - 16)
            & np.isfinite(plane[::-1, :])
        )
        contrast = np.where(interior, np.abs(plane - plane[::-1, :]), -np.inf)
        if not np.any(interior):
            raise AssertionError("No finite interior pixels are available for WCS testing")
        y, x = np.unravel_index(int(np.argmax(contrast)), plane.shape)
        if not np.isfinite(contrast[y, x]) or contrast[y, x] <= 1e-10:
            raise AssertionError("Could not find an orientation-sensitive interior pixel")
        chosen = (int(y), int(x))

        y, x = chosen
        sky = celestial.pixel_to_world(x, y)
        check_ra = float(sky.ra.deg)
        check_dec = float(sky.dec.deg)
        coordinate_metadata, _ = inspect_cube(
            cube_path,
            channel_index,
            ra_deg=check_ra,
            dec_deg=check_dec,
        )
        if coordinate_metadata["query_pixel_status"] != "available":
            raise AssertionError(
                "WCS query coordinate did not map back into the image: "
                + json.dumps({
                    "status": coordinate_metadata["query_pixel_status"],
                    "unbounded_pixel": coordinate_metadata.get("query_pixel_unbounded"),
                    "error": coordinate_metadata.get("query_pixel_error"),
                    "image_shape": plane.shape,
                }, sort_keys=True)
            )
        if not np.isclose(coordinate_metadata["query_pixel"]["x"], x, atol=1e-5):
            raise AssertionError("WCS round-trip returned the wrong PNG x pixel")
        if not np.isclose(coordinate_metadata["query_pixel"]["y"], y, atol=1e-5):
            raise AssertionError("WCS round-trip returned the wrong PNG y pixel")

        png = render_preview_png(plane)
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            raise AssertionError("Preview renderer did not produce a PNG")

        low = float(np.nanpercentile(plane, 1))
        high = float(np.nanpercentile(plane, 99))
        if high <= low:
            high = low + 1.0
        expected_gray = int(np.clip((float(plane[y, x]) - low) / (high - low), 0, 1) * 255)
        with Image.open(BytesIO(png)) as image:
            rgba = image.convert("RGBA")
            actual = rgba.getpixel((x, y))
            mirrored = rgba.getpixel((x, plane.shape[0] - 1 - y))
            if actual[3] != 255 or actual[0] != expected_gray:
                raise AssertionError("PNG pixel does not retain the FITS (x, y) value")
            if actual == mirrored:
                raise AssertionError("Chosen PNG pixel does not distinguish vertical orientation")

        return {
            "status": "passed",
            "source_archive": metadata["source_archive"],
            "product": product.get("observation_id"),
            "collection": product.get("collection"),
            "fits_file_size_bytes": file_size,
            "channel_number": metadata["channel_number"],
            "wavelength_um": metadata["wavelength_um"],
            "image_shape_y_x": metadata["image_shape"],
            "valid_pixel_count": metadata["valid_pixel_count"],
            "coverage_fraction": metadata["coverage_fraction"],
            "units": metadata["units"],
            "dataset_doi": metadata["dataset_doi"],
            "wcs_query_pixel_round_trip": {"x": x, "y": y},
            "png_pixel_order": "FITS row order preserved; no vertical flip",
            "png_bytes": len(png),
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ra", type=float, default=None, help="Optional ICRS right ascension in degrees")
    parser.add_argument("--dec", type=float, default=None, help="Optional ICRS declination in degrees")
    parser.add_argument("--radius-arcsec", type=float, default=1800.0)
    parser.add_argument("--channel-index", type=int, default=0, help="Zero-based cube channel; 50 and 51 are blank")
    args = parser.parse_args()

    if args.channel_index in (50, 51):
        parser.error("channels 51 and 52 are marked blank in DR1")
    label, ra, dec, product = find_product(args.ra, args.dec, args.radius_arcsec)
    report = validate_product(product, args.channel_index, ra, dec)
    report["query_field"] = label
    report["query_position_icrs_deg"] = {"ra": ra, "dec": dec}
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
