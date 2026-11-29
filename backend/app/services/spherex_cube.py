"""DR1 All-Sky Cube discovery and FITS inspection.

This service uses IRSA SIA2 for tile discovery and reads the actual FITS
IMAGE/NHITS/FLAGS/SPECTRAL_CHANNELS extensions. HiPS PNGs are intentionally
not used for scientific measurements.
"""
from __future__ import annotations

from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
import tempfile
from typing import Any, Iterator
from urllib.parse import urlparse
import zlib

import numpy as np
import requests
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.wcs import WCS
from PIL import Image

from app.services.irsa import query_sia, validate_sky_query

IRSA_HOST = "irsa.ipac.caltech.edu"
CUBE_COLLECTION = "spherex_dr1_cube"
# A DR1 tile carries IMAGE, NHITS, and FLAGS for 102 channels.
# The full official FITS product can exceed the previous 300 MiB cap.
MAX_FITS_BYTES = 512 * 1024 * 1024
REQUEST_TIMEOUT = (10, 90)


class CubeDataError(RuntimeError):
    """Raised when an archive product is not a valid supported cube."""


class CubeUpstreamError(CubeDataError):
    """Raised when an upstream archive product is untrusted, unreachable, or malformed."""


def trusted_cube_url(value: str) -> str:
    """Accept only clean HTTPS URLs on the official IRSA host and standard port."""
    if not isinstance(value, str) or any(ch.isspace() or ord(ch) < 32 for ch in value):
        raise CubeDataError("Archive returned an invalid cube URL")
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or parsed.hostname != IRSA_HOST
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise CubeDataError("Archive returned an untrusted cube URL")
    return value


MAX_CUBE_SEARCH_RECORDS = 100
GZIP_MAGIC = b"\x1f\x8b"
SPECTRAL_CTYPE_PREFIXES = ("WAVE", "FREQ", "ENER", "AWAV", "VRAD", "VOPT", "SPEC", "CHAN")


def _value(row: Any, key: str) -> Any:
    """Read a table field and normalize NumPy/Astropy scalars."""
    try:
        value = row[key]
        if value is None or np.ma.is_masked(value):
            return None
        if isinstance(value, np.generic):
            value = value.item()
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace").rstrip("\x00 ")
        if isinstance(value, float) and not np.isfinite(value):
            return None
        return value if isinstance(value, (str, int, float, bool)) else str(value)
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def _is_fits_cube_row(data_product_type: Any, access_format: Any) -> bool:
    if isinstance(data_product_type, str) and data_product_type.strip().lower() not in {"", "cube"}:
        return False
    if isinstance(access_format, str) and access_format.strip():
        if "fits" not in access_format.strip().lower():
            return False
    return True


def discover_cube_products(
    ra_deg: float,
    dec_deg: float,
    radius_arcsec: float = 30,
) -> list[dict[str, Any]]:
    """Find bounded DR1 All-Sky Cube products, nearest tile first."""
    position = validate_sky_query(ra_deg, dec_deg, radius_arcsec)
    table = query_sia(
        ra_deg,
        dec_deg,
        radius_arcsec,
        [CUBE_COLLECTION],
        maxrec=MAX_CUBE_SEARCH_RECORDS,
    )

    products: list[tuple[float, dict[str, Any]]] = []
    candidate_rows = 0
    untrusted_rows = 0
    rejected_url_samples: list[str] = []

    for row in table:
        product_type = _value(row, "dataproduct_type")
        access_format = _value(row, "access_format")
        if not _is_fits_cube_row(product_type, access_format):
            continue
        candidate_rows += 1

        raw_access_url = _value(row, "access_url")
        try:
            access_url = trusted_cube_url(raw_access_url)
        except (TypeError, ValueError, CubeDataError) as exc:
            untrusted_rows += 1
            if len(rejected_url_samples) < 3:
                try:
                    parsed = urlparse(raw_access_url) if isinstance(raw_access_url, str) else None
                    if parsed is None:
                        descriptor = f"type={type(raw_access_url).__name__}, value=missing"
                    else:
                        descriptor = (
                            f"scheme={parsed.scheme or 'missing'}, host={parsed.hostname or 'missing'}, "
                            f"port={parsed.port or 'default'}, path={parsed.path[:100]}"
                        )
                except ValueError:
                    descriptor = "URL parsing failed"
                rejected_url_samples.append(f"{descriptor}; reason={exc}")
            continue

        row_ra = _value(row, "s_ra")
        row_dec = _value(row, "s_dec")
        separation_deg = float("inf")
        if isinstance(row_ra, (int, float)) and isinstance(row_dec, (int, float)):
            try:
                tile_position = SkyCoord(
                    ra=float(row_ra),
                    dec=float(row_dec),
                    unit="deg",
                    frame="icrs",
                )
                separation_deg = float(position.separation(tile_position).deg)
            except Exception:
                separation_deg = float("inf")

        products.append((
            separation_deg,
            {
                "observation_id": _value(row, "obs_id"),
                "collection": _value(row, "obs_collection"),
                "ra_deg": row_ra,
                "dec_deg": row_dec,
                "data_product_type": product_type,
                "access_format": access_format,
                "access_url": access_url,
                "source_archive": "NASA/IPAC IRSA",
                "synthetic": False,
            },
        ))

    if candidate_rows and untrusted_rows == candidate_rows:
        examples = " | ".join(rejected_url_samples)
        raise CubeUpstreamError(
            "Archive returned only untrusted cube URLs"
            + (f"; examples: {examples}" if examples else "")
        )

    products.sort(key=lambda item: item[0])
    return [product for _, product in products]


def _stream_response_to_sink(response: requests.Response, sink: Any) -> int:
    """Copy raw or gzip-compressed FITS data to a sink with strict size bounds."""
    content_length = response.headers.get("Content-Length")
    if content_length is not None:
        try:
            announced_size = int(content_length)
        except (TypeError, ValueError) as exc:
            raise CubeUpstreamError("Archive returned an invalid Content-Length") from exc
        if announced_size < 0:
            raise CubeUpstreamError("Archive returned a negative Content-Length")
        if announced_size > MAX_FITS_BYTES:
            raise CubeUpstreamError("Cube exceeds the configured download limit")

    raw_total = 0
    output_total = 0
    prefix = bytearray()
    fits_prefix = bytearray()
    header_checked = False
    is_gzip: bool | None = None
    decompressor = None

    def write_checked(data: bytes) -> None:
        nonlocal output_total, header_checked
        if not data:
            return
        output_total += len(data)
        if output_total > MAX_FITS_BYTES:
            raise CubeUpstreamError("Decompressed cube exceeds the configured size limit")
        if not header_checked:
            fits_prefix.extend(data)
            if len(fits_prefix) < 6:
                return
            if not bytes(fits_prefix).startswith(b"SIMPLE"):
                raise CubeUpstreamError("Archive payload is not a FITS file")
            sink.write(fits_prefix)
            fits_prefix.clear()
            header_checked = True
        else:
            sink.write(data)

    for chunk in response.iter_content(chunk_size=1024 * 1024):
        if not chunk:
            continue
        raw_total += len(chunk)
        if raw_total > MAX_FITS_BYTES:
            raise CubeUpstreamError("Cube exceeds the configured download limit")

        if is_gzip is None:
            needed = max(0, 2 - len(prefix))
            prefix.extend(chunk[:needed])
            if len(prefix) < 2:
                continue
            is_gzip = bytes(prefix[:2]) == GZIP_MAGIC
            if is_gzip:
                decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
                payload = bytes(prefix) + chunk[needed:]
            else:
                payload = bytes(prefix) + chunk[needed:]
                prefix.clear()
                write_checked(payload)
                continue
            prefix.clear()
        elif is_gzip:
            payload = chunk
        else:
            write_checked(chunk)
            continue

        assert decompressor is not None
        decoded = decompressor.decompress(payload, MAX_FITS_BYTES - output_total + 1)
        write_checked(decoded)
        if decompressor.unconsumed_tail:
            raise CubeUpstreamError("Decompressed cube exceeds the configured size limit")

    if is_gzip is None:
        raise CubeUpstreamError("Archive response is too short to be a FITS file")
    if is_gzip:
        assert decompressor is not None
        tail = decompressor.flush(MAX_FITS_BYTES - output_total + 1)
        write_checked(tail)
        if not decompressor.eof:
            raise CubeUpstreamError("Archive returned a truncated gzip FITS file")
        if decompressor.unused_data:
            raise CubeUpstreamError("Archive gzip FITS file contains unexpected trailing data")

    if not header_checked:
        raise CubeUpstreamError("Archive response is not a complete FITS file")
    return output_total


@contextmanager
def download_cube_file(url: str) -> Iterator[Path]:
    """Stream one bounded IRSA FITS product to a temporary file."""
    safe_url = trusted_cube_url(url)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".fits", delete=False) as output:
            temporary_path = Path(output.name)
            with requests.get(
                safe_url,
                stream=True,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=False,
                headers={"User-Agent": "SPHEREx-TimeLens/0.3"},
            ) as response:
                if 300 <= response.status_code < 400:
                    raise CubeUpstreamError("Unexpected redirect from the archive")
                response.raise_for_status()
                _stream_response_to_sink(response, output)
        yield temporary_path
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def download_cube(url: str) -> bytes:
    """Compatibility helper for small callers; production previews use download_cube_file."""
    safe_url = trusted_cube_url(url)
    output = BytesIO()
    with requests.get(
        safe_url,
        stream=True,
        timeout=REQUEST_TIMEOUT,
        allow_redirects=False,
        headers={"User-Agent": "SPHEREx-TimeLens/0.3"},
    ) as response:
        if 300 <= response.status_code < 400:
            raise CubeUpstreamError("Unexpected redirect from the archive")
        response.raise_for_status()
        _stream_response_to_sink(response, output)
    return output.getvalue()


def _spectral_axis_index(hdu: fits.hdu.base.ExtensionHDU, channel_count: int) -> int:
    """Identify the NumPy spectral axis from WCS, then unambiguous FITS metadata."""
    shape = hdu.shape
    if not shape or len(shape) != 3:
        raise CubeUpstreamError(f"Expected a 3-D cube in {hdu.name}, found shape {shape}")

    ndim = len(shape)
    header = hdu.header
    try:
        wcs = WCS(header)
        spectral_axis = int(wcs.wcs.spec)
        numpy_axis = ndim - 1 - spectral_axis
        if spectral_axis >= 0 and 0 <= numpy_axis < ndim and shape[numpy_axis] == channel_count:
            return numpy_axis
    except Exception:
        pass

    header_axes: list[int] = []
    for fits_axis in range(1, ndim + 1):
        ctype = str(header.get(f"CTYPE{fits_axis}", "")).strip().upper()
        if ctype.startswith(SPECTRAL_CTYPE_PREFIXES):
            numpy_axis = ndim - fits_axis
            if shape[numpy_axis] == channel_count:
                header_axes.append(numpy_axis)
    if len(header_axes) == 1:
        return header_axes[0]

    axes = [axis for axis, size in enumerate(shape) if size == channel_count]
    if len(axes) != 1:
        raise CubeUpstreamError(f"Cannot identify spectral axis in {hdu.name} shape {shape}")
    return axes[0]


def _extract_channel_slice(hdu: Any, spectral_axis: int, channel_index: int) -> np.ndarray:
    """Read one channel through Astropy's section interface, not the full cube."""
    indexer = tuple(
        channel_index if axis == spectral_axis else slice(None)
        for axis in range(len(hdu.shape))
    )
    return np.asarray(hdu.section[indexer])


def _channel_columns_map(hdu: fits.BinTableHDU) -> dict[str, str]:
    return {name.upper(): name for name in (hdu.columns.names or [])}


def _channel_wavelengths(
    hdu: fits.BinTableHDU,
    columns: dict[str, str],
) -> list[float | None]:
    column = columns.get("WAVELENGTH")
    if column is None or hdu.data is None:
        return [None] * (len(hdu.data) if hdu.data is not None else 0)
    values = np.asarray(hdu.data[column]).reshape(-1)
    result: list[float | None] = []
    for value in values:
        try:
            number = float(value)
            result.append(number if np.isfinite(number) else None)
        except (TypeError, ValueError):
            result.append(None)
    return result


def _channel_value(
    row: Any,
    columns: dict[str, str],
    key: str,
) -> float | int | None:
    column = columns.get(key.upper())
    if column is None:
        return None
    try:
        value = row[column]
        if value is None or np.ma.is_masked(value):
            return None
        number = float(value)
        if not np.isfinite(number):
            return None
        return int(number) if key.upper() in {"DETECTOR", "SUBCHAN"} else number
    except (KeyError, TypeError, ValueError, IndexError):
        return None


def _parse_blank_channels(hdus: fits.HDUList) -> tuple[str | None, set[int]]:
    blank_value = next(
        (hdu.header.get("BLANKCH") for hdu in hdus if hdu.header.get("BLANKCH") is not None),
        None,
    )
    if blank_value is None:
        return None, set()
    normalized = str(blank_value).replace(" ", "").replace("[", "").replace("]", "")
    parsed: set[int] = set()
    for token in normalized.split(","):
        try:
            parsed.add(int(token))
        except ValueError:
            continue
    return normalized or None, parsed


def _header_bool(hdus: fits.HDUList, key: str) -> bool | None:
    for hdu in hdus:
        value = hdu.header.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)) and value in (0, 1):
            return bool(value)
        if isinstance(value, str):
            normalized = value.strip().upper()
            if normalized in {"T", "TRUE", "YES", "1"}:
                return True
            if normalized in {"F", "FALSE", "NO", "0"}:
                return False
    return None


def _header_str(hdus: fits.HDUList, keys: tuple[str, ...]) -> str | None:
    for hdu in hdus:
        for key in keys:
            value = hdu.header.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def inspect_cube(
    payload: bytes | str | Path,
    channel_index: int,
    *,
    ra_deg: float | None = None,
    dec_deg: float | None = None,
) -> tuple[dict[str, Any], np.ndarray]:
    """Inspect one DR1 channel without materializing IMAGE, NHITS, or FLAGS cubes."""
    if (ra_deg is None) != (dec_deg is None):
        raise CubeDataError("ra_deg and dec_deg must be supplied together")
    if isinstance(channel_index, bool) or not isinstance(channel_index, int) or channel_index < 0:
        raise CubeDataError("channel_index must be a non-negative integer")

    source: Any = payload if isinstance(payload, (str, Path)) else BytesIO(payload)
    try:
        hdus_context = fits.open(source, memmap=False)
    except Exception as exc:
        raise CubeUpstreamError(f"Could not open FITS payload: {exc}") from exc

    with hdus_context as hdus:
        by_name = {hdu.name.upper(): hdu for hdu in hdus if hdu.name}
        required = {"IMAGE", "NHITS", "FLAGS", "SPECTRAL_CHANNELS"}
        missing = required - set(by_name)
        if missing:
            raise CubeUpstreamError(
                f"Cube is missing required extensions: {', '.join(sorted(missing))}"
            )

        image_hdu = by_name["IMAGE"]
        nhits_hdu = by_name["NHITS"]
        flags_hdu = by_name["FLAGS"]
        channels_hdu = by_name["SPECTRAL_CHANNELS"]
        if channels_hdu.data is None:
            raise CubeUpstreamError("SPECTRAL_CHANNELS table is empty")

        columns = _channel_columns_map(channels_hdu)
        wavelengths = _channel_wavelengths(channels_hdu, columns)
        channel_count = len(wavelengths)
        if channel_count != 102:
            raise CubeUpstreamError(f"Expected 102 spectral-channel records, found {channel_count}")
        if channel_index >= channel_count:
            raise CubeDataError(f"channel_index must be between 0 and {channel_count - 1}")

        if image_hdu.shape != nhits_hdu.shape or image_hdu.shape != flags_hdu.shape:
            raise CubeUpstreamError("IMAGE, NHITS, and FLAGS shapes do not match")
        spectral_axis = _spectral_axis_index(image_hdu, channel_count)
        blank_header, blank_channels = _parse_blank_channels(hdus)
        if channel_index + 1 in blank_channels:
            raise CubeDataError("The requested channel is marked blank by the FITS header")

        try:
            plane = _extract_channel_slice(image_hdu, spectral_axis, channel_index).astype(
                np.float32, copy=True
            )
            hits_slice = _extract_channel_slice(nhits_hdu, spectral_axis, channel_index)
            flags_slice = _extract_channel_slice(flags_hdu, spectral_axis, channel_index)
        except Exception as exc:
            if isinstance(exc, CubeDataError):
                raise
            raise CubeUpstreamError(f"Could not read selected cube channel: {exc}") from exc

        coverage = (hits_slice > 0) & np.isfinite(plane)
        plane[~coverage] = np.nan
        valid = plane[coverage]
        flags_nonzero = int(np.count_nonzero(flags_slice[coverage])) if np.any(coverage) else 0

        metadata: dict[str, Any] = {
            "channel_index": channel_index,
            "channel_number": channel_index + 1,
            "wavelength_um": wavelengths[channel_index],
            "wavelength_min_um": _channel_value(channels_hdu.data[channel_index], columns, "WL_MIN"),
            "wavelength_max_um": _channel_value(channels_hdu.data[channel_index], columns, "WL_MAX"),
            "bandwidth_um": _channel_value(channels_hdu.data[channel_index], columns, "BANDWIDTH"),
            "resolving_power": _channel_value(channels_hdu.data[channel_index], columns, "R"),
            "detector": _channel_value(channels_hdu.data[channel_index], columns, "DETECTOR"),
            "subchannel": _channel_value(channels_hdu.data[channel_index], columns, "SUBCHAN"),
            "image_shape": list(plane.shape),
            "valid_pixel_count": int(valid.size),
            "coverage_fraction": float(valid.size / plane.size) if plane.size else 0.0,
            "units": str(image_hdu.header.get("BUNIT", "unknown")).strip() or "unknown",
            "flags_extension_present": True,
            "flags_nonzero_pixel_count": flags_nonzero,
            "flags_total_nonzero_pixel_count": int(np.count_nonzero(flags_slice)),
            "zodiacal_light_subtracted": _header_bool(hdus, "ZODISUB"),
            "blank_channels_header": blank_header,
            "source_archive": "NASA/IPAC IRSA",
            "data_product": "SPHEREx DR1 All-Sky Cube",
            "dataset_doi": _header_str(hdus, ("DOI", "REFERENC")) or "10.26131/IRSA679",
            "observation_id": _header_str(hdus, ("OBS_ID", "TILE_ID", "OBJECT")),
            "synthetic": False,
        }

        metadata["query_pixel"] = None
        metadata["query_pixel_status"] = "not_requested"
        if ra_deg is not None and dec_deg is not None:
            try:
                celestial_wcs = WCS(image_hdu.header, fobj=hdus).celestial
                if not celestial_wcs.has_celestial:
                    raise ValueError("IMAGE HDU does not contain celestial WCS axes")
                query_position = SkyCoord(ra=ra_deg, dec=dec_deg, unit="deg", frame="icrs")
                pixel_x, pixel_y = celestial_wcs.world_to_pixel(query_position)
                if np.isfinite(pixel_x) and np.isfinite(pixel_y):
                    if 0 <= pixel_x < plane.shape[1] and 0 <= pixel_y < plane.shape[0]:
                        metadata["query_pixel"] = {"x": float(pixel_x), "y": float(pixel_y)}
                        metadata["query_pixel_status"] = "available"
                    else:
                        metadata["query_pixel_status"] = "outside_image"
                else:
                    metadata["query_pixel_status"] = "unavailable"
            except Exception:
                metadata["query_pixel_status"] = "unavailable"

        if valid.size:
            metadata["value_percentiles"] = {
                "p01": float(np.nanpercentile(valid, 1)),
                "p50": float(np.nanpercentile(valid, 50)),
                "p99": float(np.nanpercentile(valid, 99)),
            }
        return metadata, plane


def render_preview_png(plane: np.ndarray) -> bytes:
    """Render a display-only grayscale PNG with uncovered pixels transparent."""
    valid_mask = np.isfinite(plane)
    valid = plane[valid_mask]
    if valid.size == 0:
        raise CubeDataError("Selected channel contains no covered finite pixels")
    low, high = np.nanpercentile(valid, [1, 99])
    if not np.isfinite(low) or not np.isfinite(high) or high <= low:
        high = low + 1.0
    display_values = np.where(valid_mask, plane, low)
    scaled = np.clip((display_values - low) / (high - low), 0, 1)
    pixels = np.asarray(scaled * 255, dtype=np.uint8)
    alpha = valid_mask.astype(np.uint8) * 255
    rgba = np.dstack((pixels, pixels, pixels, alpha))
    output = BytesIO()
    # Keep the FITS array row order. The WCS pixel mapping uses the same
    # zero-based (x, y) coordinates as the rows and columns in this PNG.
    Image.fromarray(rgba).save(output, format="PNG")
    return output.getvalue()
