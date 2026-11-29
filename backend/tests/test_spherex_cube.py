from contextlib import contextmanager
import gzip
from io import BytesIO
from pathlib import Path

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

from app.services import spherex_cube
from app.services.spherex_cube import (
    CubeDataError,
    CubeUpstreamError,
    download_cube_file,
    inspect_cube,
    render_preview_png,
    trusted_cube_url,
)


def make_cube_fixture(*, swapped_axes: bool = False) -> bytes:
    if swapped_axes:
        image = np.zeros((8, 8, 102), dtype=np.float32)
        image[:, :, 0] = np.arange(64, dtype=np.float32).reshape(8, 8)
        nhits = np.ones((8, 8, 102), dtype=np.uint16)
        nhits[0, 0, :] = 0
        flags = np.zeros((8, 8, 102), dtype=np.uint16)
        flags[0, 0, 0] = 7
        flags[0, 1, 0] = 3
    else:
        image = np.arange(102 * 8 * 8, dtype=np.float32).reshape(102, 8, 8)
        nhits = np.ones_like(image, dtype=np.uint16)
        nhits[:, 0, 0] = 0
        flags = np.zeros_like(image, dtype=np.uint16)
        flags[0, 0, 0] = 7
        flags[0, 1, 1] = 3

    channels = fits.BinTableHDU.from_columns([
        fits.Column(name="DETECTOR", format="I", array=np.ones(102, dtype=np.int16)),
        fits.Column(name="SUBCHAN", format="I", array=np.arange(1, 103, dtype=np.int16)),
        fits.Column(name="WAVELENGTH", format="E", unit="um", array=np.linspace(0.8, 4.9, 102)),
        fits.Column(name="WL_MIN", format="E", unit="um", array=np.linspace(0.79, 4.89, 102)),
        fits.Column(name="WL_MAX", format="E", unit="um", array=np.linspace(0.81, 4.91, 102)),
        fits.Column(name="BANDWIDTH", format="E", unit="um", array=np.full(102, 0.02)),
        fits.Column(name="R", format="E", array=np.full(102, 40.0)),
        fits.Column(name="R_STD", format="E", array=np.full(102, 1.0)),
    ], name="SPECTRAL_CHANNELS")
    primary = fits.PrimaryHDU()
    primary.header["BLANKCH"] = "51,52"
    primary.header["ZODISUB"] = True
    image_hdu = fits.ImageHDU(data=image, name="IMAGE")
    if swapped_axes:
        wcs = WCS(naxis=3)
        wcs.wcs.ctype = ["WAVE", "RA---TAN", "DEC--TAN"]
        wcs.wcs.cunit = ["um", "deg", "deg"]
        wcs.wcs.crpix = [1.0, 4.5, 4.5]
        wcs.wcs.crval = [0.8, 127.6, -39.1]
        wcs.wcs.cdelt = [0.04, -0.01, 0.01]
    else:
        wcs = WCS(naxis=3)
        wcs.wcs.ctype = ["RA---TAN", "DEC--TAN", "WAVE"]
        wcs.wcs.cunit = ["deg", "deg", "um"]
        wcs.wcs.crpix = [4.5, 4.5, 1.0]
        wcs.wcs.crval = [127.6, -39.1, 0.8]
        wcs.wcs.cdelt = [-0.01, 0.01, 0.04]
    image_hdu.header.update(wcs.to_header())
    hdus = fits.HDUList([
        primary,
        image_hdu,
        fits.ImageHDU(data=nhits, name="NHITS"),
        fits.ImageHDU(data=flags, name="FLAGS"),
        channels,
    ])
    buffer = BytesIO()
    hdus.writeto(buffer)
    return buffer.getvalue()


def test_inspect_cube_returns_real_channel_metadata_and_masks_no_coverage():
    metadata, plane = inspect_cube(make_cube_fixture(), channel_index=0)

    assert metadata["synthetic"] is False
    assert metadata["channel_number"] == 1
    assert metadata["wavelength_um"] == pytest.approx(0.8)
    assert metadata["wavelength_min_um"] == pytest.approx(0.79)
    assert metadata["wavelength_max_um"] == pytest.approx(0.81)
    assert metadata["bandwidth_um"] == pytest.approx(0.02)
    assert metadata["resolving_power"] == pytest.approx(40.0)
    assert metadata["detector"] == 1
    assert metadata["subchannel"] == 1
    assert metadata["coverage_fraction"] == pytest.approx(63 / 64)
    assert metadata["flags_nonzero_pixel_count"] == 1
    assert metadata["flags_total_nonzero_pixel_count"] == 2
    assert metadata["zodiacal_light_subtracted"] is True
    assert np.isnan(plane[0, 0])
    assert np.isfinite(plane[0, 1])


def test_inspect_cube_rejects_blank_channel_from_header():
    with pytest.raises(CubeDataError, match="marked blank"):
        inspect_cube(make_cube_fixture(), channel_index=50)


def test_inspect_cube_rejects_wrong_channel_index():
    with pytest.raises(CubeDataError, match="between 0 and 101"):
        inspect_cube(make_cube_fixture(), channel_index=102)


def test_preview_is_png():
    _, plane = inspect_cube(make_cube_fixture(), channel_index=0)
    assert render_preview_png(plane).startswith(b"\x89PNG\r\n\x1a\n")


@pytest.mark.parametrize("url", [
    "http://irsa.ipac.caltech.edu/data/test.fits",
    "https://example.com/test.fits",
    "https://user@irsa.ipac.caltech.edu/test.fits",
    "https://irsa.ipac.caltech.edu:8443/test.fits",
])
def test_untrusted_cube_urls_are_rejected(url):
    with pytest.raises(CubeDataError):
        trusted_cube_url(url)


def test_official_irsa_https_url_is_accepted():
    assert trusted_cube_url(
        "https://irsa.ipac.caltech.edu/ibe/data/spherex/dr1/test.fits"
    ).startswith("https://irsa.ipac.caltech.edu/")


def test_download_cube_accepts_full_tile_over_previous_limit(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"Content-Length": str(301 * 1024 * 1024)}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield b"SIMPLE  = fake FITS payload"

    monkeypatch.setattr(spherex_cube.requests, "get", lambda *args, **kwargs: FakeResponse())

    payload = spherex_cube.download_cube(
        "https://irsa.ipac.caltech.edu/ibe/data/spherex/dr1/test.fits"
    )

    assert payload.startswith(b"SIMPLE")




def test_discover_cube_products_resolves_documented_norder5_tile_445():
    products = spherex_cube.discover_cube_products(60.8109955, 51.3404038, 30)

    assert len(products) == 1
    product = products[0]
    assert product["tile_id"] == 445
    assert product["hips_order"] == 5
    assert product["observation_id"] == "Npix445_cube"
    assert product["collection"] == "spherex_dr1_cube"
    assert product["source_archive"] == "NASA/IPAC IRSA"
    assert product["synthetic"] is False
    assert product["access_url"] == (
        "https://irsa.ipac.caltech.edu/ibe/data/spherex/dr1/"
        "hips5_cube/hips_20261026/Norder5/Dir0/Npix445_cube.fits"
    )


def test_hips_tile_resolver_matches_frontend_reference_positions():
    expected = [
        ((127.69444, -39.17760), 9822),
        ((133.795, -7.245), 10226),
        ((269.452, 4.693), 7945),
        ((330.84, -56.786), 11391),
        ((60.8109955, 51.3404038), 445),
    ]
    for (ra, dec), tile_id in expected:
        assert spherex_cube.radec_to_hips_tile(ra, dec) == tile_id


def test_hips_tile_resolver_wraps_right_ascension():
    assert spherex_cube.radec_to_hips_tile(0.0, 12.0) == (
        spherex_cube.radec_to_hips_tile(360.0, 12.0)
    )
    assert spherex_cube.radec_to_hips_tile(359.0, 12.0) == (
        spherex_cube.radec_to_hips_tile(-1.0, 12.0)
    )


def test_cube_product_uses_dir10000_for_tiles_above_9999():
    product = spherex_cube.discover_cube_products(133.795, -7.245)[0]

    assert product["tile_id"] == 10226
    assert "/Norder5/Dir10000/Npix10226_cube.fits" in product["access_url"]


def test_inspect_cube_maps_query_position_through_image_celestial_wcs():
    metadata, _ = inspect_cube(
        make_cube_fixture(),
        channel_index=0,
        ra_deg=127.6,
        dec_deg=-39.1,
    )

    assert metadata["query_pixel_status"] == "available"
    assert metadata["query_pixel"]["x"] == pytest.approx(3.5)
    assert metadata["query_pixel"]["y"] == pytest.approx(3.5)


def test_render_preview_keeps_uncovered_pixels_transparent():
    from PIL import Image

    _, plane = inspect_cube(make_cube_fixture(), channel_index=0)
    png = render_preview_png(plane)

    with Image.open(BytesIO(png)) as image:
        rgba = image.convert("RGBA")
        assert rgba.getpixel((0, 0))[3] == 0
        assert rgba.getpixel((1, 0))[3] == 255

def test_query_pixel_mapping_matches_png_pixel_coordinates_for_off_center_target():
    from PIL import Image

    payload = make_cube_fixture()
    with fits.open(BytesIO(payload)) as hdus:
        celestial_wcs = WCS(hdus["IMAGE"].header, fobj=hdus).celestial
        target = celestial_wcs.pixel_to_world(1.25, 6.2)
        ra_deg = float(target.ra.deg)
        dec_deg = float(target.dec.deg)

    metadata, plane = inspect_cube(payload, channel_index=0, ra_deg=ra_deg, dec_deg=dec_deg)
    assert metadata["query_pixel_status"] == "available"
    assert metadata["query_pixel"]["x"] == pytest.approx(1.25, abs=1e-5)
    assert metadata["query_pixel"]["y"] == pytest.approx(6.2, abs=1e-5)

    png = render_preview_png(plane)
    with Image.open(BytesIO(png)) as image:
        assert image.size == (plane.shape[1], plane.shape[0])
        assert image.size == (8, 8)



def test_inspect_cube_uses_wcs_to_find_swapped_spectral_axis():
    metadata, plane = inspect_cube(make_cube_fixture(swapped_axes=True), channel_index=0)

    assert plane.shape == (8, 8)
    assert plane[0, 1] == pytest.approx(1.0)
    assert metadata["coverage_fraction"] == pytest.approx(63 / 64)
    assert metadata["flags_nonzero_pixel_count"] == 1
    assert metadata["flags_total_nonzero_pixel_count"] == 2


def test_inspect_cube_reads_one_channel_from_a_local_fits_path(tmp_path):
    path = tmp_path / "cube.fits"
    path.write_bytes(make_cube_fixture())

    metadata, plane = inspect_cube(path, channel_index=0)

    assert metadata["channel_number"] == 1
    assert plane.shape == (8, 8)
    assert np.isfinite(plane[0, 1])


def test_compressed_image_hdu_supports_section_reads():
    compressed = fits.CompImageHDU(
        data=np.arange(102 * 8 * 8, dtype=np.float32).reshape(102, 8, 8),
        name="IMAGE",
    )

    plane = spherex_cube._extract_channel_slice(compressed, spectral_axis=0, channel_index=3)

    assert plane.shape == (8, 8)
    assert plane[0, 0] == pytest.approx(3 * 64)


def test_download_cube_file_streams_gzip_fits_and_removes_temp_file(monkeypatch):
    raw_fits = make_cube_fixture()
    compressed_fits = gzip.compress(raw_fits)

    class FakeResponse:
        status_code = 200
        headers = {"Content-Length": str(len(compressed_fits))}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size=1024):
            for offset in range(0, len(compressed_fits), 512):
                yield compressed_fits[offset:offset + 512]

    monkeypatch.setattr(spherex_cube.requests, "get", lambda *args, **kwargs: FakeResponse())

    with download_cube_file("https://irsa.ipac.caltech.edu/ibe/data/spherex/dr1/cube.fits.gz") as path:
        assert path.exists()
        metadata, plane = inspect_cube(path, channel_index=0)
        assert metadata["channel_number"] == 1
        assert np.isfinite(plane[0, 1])

    assert not path.exists()


def test_download_cube_file_rejects_oversized_content_length_before_reading(monkeypatch):
    monkeypatch.setattr(spherex_cube, "MAX_FITS_BYTES", 10)

    class FakeResponse:
        status_code = 200
        headers = {"Content-Length": "11"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            raise AssertionError("The response body must not be read")

    monkeypatch.setattr(spherex_cube.requests, "get", lambda *args, **kwargs: FakeResponse())

    with pytest.raises(CubeUpstreamError, match="download limit"):
        with download_cube_file("https://irsa.ipac.caltech.edu/ibe/data/spherex/dr1/large.fits"):
            pass


def test_download_cube_file_rejects_truncated_gzip(monkeypatch):
    compressed_fits = gzip.compress(make_cube_fixture())[:-4]

    class FakeResponse:
        status_code = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            return None

        def iter_content(self, chunk_size):
            yield compressed_fits

    monkeypatch.setattr(spherex_cube.requests, "get", lambda *args, **kwargs: FakeResponse())

    with pytest.raises(CubeUpstreamError, match="truncated gzip"):
        with download_cube_file("https://irsa.ipac.caltech.edu/ibe/data/spherex/dr1/truncated.fits.gz"):
            pass


def test_preview_png_keeps_fits_pixel_row_order():
    from PIL import Image

    plane = np.arange(64, dtype=np.float32).reshape(8, 8)
    png = render_preview_png(plane)

    with Image.open(BytesIO(png)) as image:
        rgba = image.convert("RGBA")
        assert rgba.size == (8, 8)
        # FITS NumPy row y=7 remains PNG row y=7; no vertical flip is applied.
        assert rgba.getpixel((7, 7))[0] > rgba.getpixel((7, 0))[0]
        assert rgba.getpixel((7, 7))[0] > rgba.getpixel((0, 7))[0]
