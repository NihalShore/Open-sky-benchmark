"""TimeLens API: SPHEREx archive discovery and cube preview."""
from __future__ import annotations

import logging
import os
import requests
import threading
from collections import OrderedDict
from typing import Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Path, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from app.services.irsa import ALLOWED_COLLECTIONS, search_spherex
from app.services.neowise import search_neowise_with_status
from app.services.spherex_cube import (
    CubeDataError,
    CubeUpstreamError,
    discover_cube_products,
    download_cube_file,
    inspect_cube,
    render_preview_png,
    trusted_cube_url,
)

logger = logging.getLogger(__name__)

_PREVIEW_CACHE_MAX_ENTRIES = 24
_PREVIEW_CACHE_MAX_BYTES = 64 * 1024 * 1024
_preview_cache_bytes = 0
_preview_cache: OrderedDict[tuple[str, int, float, float], tuple[dict, bytes]] = OrderedDict()
_preview_cache_lock = threading.Lock()
_cube_download_semaphore = threading.BoundedSemaphore(1)


def _get_cached_preview(
    key: tuple[str, int, float, float],
) -> tuple[dict, bytes] | None:
    with _preview_cache_lock:
        value = _preview_cache.get(key)
        if value is not None:
            _preview_cache.move_to_end(key)
        return value


def _put_cached_preview(
    key: tuple[str, int, float, float],
    value: tuple[dict, bytes],
) -> None:
    global _preview_cache_bytes
    preview_size = len(value[1])
    if preview_size > _PREVIEW_CACHE_MAX_BYTES:
        return

    with _preview_cache_lock:
        previous = _preview_cache.pop(key, None)
        if previous is not None:
            _preview_cache_bytes -= len(previous[1])

        _preview_cache[key] = value
        _preview_cache_bytes += preview_size
        while (
            len(_preview_cache) > _PREVIEW_CACHE_MAX_ENTRIES
            or _preview_cache_bytes > _PREVIEW_CACHE_MAX_BYTES
        ):
            _, (_, evicted_png) = _preview_cache.popitem(last=False)
            _preview_cache_bytes -= len(evicted_png)


def _fetch_and_render_cube_channel(
    access_url: str,
    channel_index: int,
    ra_deg: float,
    dec_deg: float,
    *,
    render_png: bool = True,
) -> tuple[dict, bytes | None]:
    if not _cube_download_semaphore.acquire(timeout=15):
        raise HTTPException(status_code=503, detail="Cube preview service is busy; retry shortly")
    try:
        with download_cube_file(access_url) as cube_path:
            metadata, plane = inspect_cube(
                cube_path,
                channel_index,
                ra_deg=ra_deg,
                dec_deg=dec_deg,
            )
            png = render_preview_png(plane) if render_png else None
            return metadata, png
    finally:
        _cube_download_semaphore.release()


def _safe_header_value(value: object, fallback: str = "") -> str:
    text = str(value if value is not None else fallback)
    cleaned = "".join(ch for ch in text if 32 <= ord(ch) < 127)
    return cleaned.strip() or fallback


app = FastAPI(
    title="SPHEREx TimeLens API",
    description=(
        "Science-first discovery and exploration of public SPHEREx observations. "
        "Archive-backed products are distinguished from test fixtures and previews."
    ),
    version="0.3.0",
)

_default_origins = [
    "https://open-sky-timelens.vercel.app",
    "https://open-sky-timelens-achme-63b5.vercel.app",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
]
cors_origins = [
    origin.strip()
    for origin in os.getenv("TIMELENS_CORS_ORIGINS", ",".join(_default_origins)).split(",")
    if origin.strip()
]
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_origin_regex=r"https://open-sky-timelens(?:-[a-z0-9-]+)?\.vercel\.app",
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["Content-Type"],
    expose_headers=[
        "X-SPHEREX-Source", "X-SPHEREX-Product", "X-SPHEREX-Channel",
        "X-SPHEREX-Coverage-Fraction", "X-SPHEREX-Units", "X-SPHEREX-Synthetic",
        "X-SPHEREX-Wavelength-Um", "X-SPHEREX-Flags-Nonzero-Pixels",
        "X-SPHEREX-Query-Pixel-X", "X-SPHEREX-Query-Pixel-Y",
        "X-SPHEREX-Image-Width", "X-SPHEREX-Image-Height", "X-SPHEREX-Observation-Id",
    ],
    max_age=600,
)


class SearchRequest(BaseModel):
    """Validated sky-position search request."""

    model_config = ConfigDict(extra="forbid")

    ra_deg: float = Field(ge=0, lt=360, description="ICRS right ascension in degrees")
    dec_deg: float = Field(ge=-90, le=90, description="ICRS declination in degrees")
    radius_arcsec: float = Field(default=30, gt=0, le=1800)
    collections: list[
        Literal[
            "spherex_dr1",
            "spherex_dr1_deep",
            "spherex_dr1_cube",
            "spherex_qr3",
            "spherex_qr3_deep",
        ]
    ] = Field(default_factory=lambda: ["spherex_dr1", "spherex_qr3"], min_length=1)


@app.get("/api/v1/health")
async def health() -> dict[str, str]:
    """Return process health without making a remote archive request."""
    return {
        "status": "ok",
        "service": "spherex-timelens-api",
        "archive": "IRSA",
        "archive_check": "not_run",
    }


@app.post("/api/v1/search")
async def search_observations(request: SearchRequest, response: Response) -> dict:
    """Discover public SPHEREx spectral-image products overlapping a position."""
    if not set(request.collections).issubset(ALLOWED_COLLECTIONS):
        raise HTTPException(status_code=422, detail="Unsupported SPHEREx collection")
    try:
        observations = await run_in_threadpool(
            search_spherex,
            request.ra_deg,
            request.dec_deg,
            request.radius_arcsec,
            request.collections,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("SPHEREx SIA2 spectral-image search failed")
        raise HTTPException(status_code=502, detail="IRSA SPHEREx search failed; retry later") from exc

    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    return {
        "search_id": f"SEARCH-{uuid4().hex[:12].upper()}",
        "status": "completed",
        "source_archive": "NASA/IPAC IRSA",
        "synthetic": False,
        "query": {
            "ra_deg": request.ra_deg,
            "dec_deg": request.dec_deg,
            "radius_arcsec": request.radius_arcsec,
            "collections": request.collections,
        },
        "result_count": len(observations),
        "observations": observations,
        "notice": (
            "SIA2 returns overlapping image-product metadata. An access URL may refer "
            "to a larger multi-extension FITS product, not an exact cutout."
        ),
    }


@app.get("/api/v1/neowise/search")
async def search_neowise_sources(
    response: Response,
    ra_deg: float = Query(ge=0, lt=360),
    dec_deg: float = Query(ge=-90, le=90),
    radius_arcsec: float = Query(default=15, gt=0, le=1800),
    limit: int = Query(default=200, ge=1, le=500),
) -> dict:
    """Return bounded, dated NEOWISE-R single-exposure source measurements."""
    try:
        detections, truncated = await run_in_threadpool(
            search_neowise_with_status, ra_deg, dec_deg, radius_arcsec, limit
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("NEOWISE single-exposure search failed")
        raise HTTPException(status_code=502, detail="IRSA NEOWISE search failed; retry later") from exc
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"

    return {
        "status": "completed",
        "source_archive": "NASA/IPAC IRSA",
        "catalog": "neowiser_p1bs_psd",
        "query": {
            "ra_deg": ra_deg,
            "dec_deg": dec_deg,
            "radius_arcsec": radius_arcsec,
            "limit": limit,
        },
        "result_count": len(detections),
        "truncated": truncated,
        "detections": detections,
        "time_field": "mjd",
        "bands": ["W1", "W2"],
        "notice": (
            "Single-exposure catalog rows include real detections and artifacts. "
            "Quality fields are returned for review; this endpoint does not classify "
            "moving objects or confirm a source association."
        ),
        "synthetic": False,
    }




_HIPS_PROPERTIES_URL = "https://irsa.ipac.caltech.edu/data/hips/SPHEREx/spherex_allsky_cube/properties"


@app.get("/api/v1/hips/metadata")
async def hips_metadata(response: Response) -> dict:
    """Return official wavelength metadata for the display-only HiPS cube."""
    response.headers["Cache-Control"] = "public, max-age=86400"
    try:
        response = await run_in_threadpool(requests.get, _HIPS_PROPERTIES_URL, timeout=15)
        response.raise_for_status()
        properties = {}
        for line in response.text.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            properties[key.strip()] = value.strip()
        wavelengths = [
            float(value) for value in properties["data_cube_crval3_arr"].split()
        ]
        if len(wavelengths) != 102:
            raise ValueError("IRSA HiPS wavelength table does not contain 102 channels")
        return {
            "source_archive": "NASA/IPAC IRSA",
            "hips_url": "https://irsa.ipac.caltech.edu/data/hips/SPHEREx/spherex_allsky_cube",
            "frame_count": len(wavelengths),
            "wavelength_um": wavelengths,
            "display_only": True,
            "synthetic": False,
        }
    except Exception as exc:
        logger.exception("SPHEREx HiPS metadata retrieval failed")
        raise HTTPException(status_code=502, detail="Could not retrieve IRSA HiPS metadata") from exc




@app.get("/api/v1/hips/frame/{tile_id}/{channel_index}")
async def hips_frame(
    tile_id: int = Path(ge=0, le=12287),
    channel_index: int = Path(ge=0, le=101),
) -> Response:
    """Proxy one small official IRSA HiPS PNG frame for browser display."""
    directory = (tile_id // 10000) * 10000
    frame_url = (
        "https://irsa.ipac.caltech.edu/data/hips/SPHEREx/spherex_allsky_cube/"
        f"Norder5/Dir{directory}/Npix{tile_id}" + (f"_{channel_index}" if channel_index > 0 else "") + ".png"
    )
    try:
        response = await run_in_threadpool(requests.get, frame_url, timeout=20)
        response.raise_for_status()
        if not response.headers.get("Content-Type", "").lower().startswith("image/png"):
            raise ValueError("IRSA HiPS response is not a PNG image")
        if not response.content.startswith(b"\x89PNG\r\n\x1a\n"):
            raise ValueError("IRSA HiPS response has an invalid PNG signature")
        return Response(
            content=response.content,
            media_type="image/png",
            headers={
                "X-SPHEREX-Source": "NASA/IPAC IRSA",
                "X-SPHEREX-Display": "HiPS PNG; display only",
                "Cache-Control": "public, max-age=86400",
            },
        )
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else 502
        logger.warning("IRSA HiPS frame request failed: HTTP %s", status)
        if status == 404:
            raise HTTPException(
                status_code=404,
                detail="IRSA does not publish this HiPS frame for the selected tile and channel",
            ) from exc
        raise HTTPException(status_code=502, detail=f"IRSA HiPS returned HTTP {status}") from exc
    except Exception as exc:
        logger.exception("SPHEREx HiPS frame retrieval failed")
        raise HTTPException(status_code=502, detail=f"IRSA HiPS frame error ({type(exc).__name__}): {str(exc)[:240]}") from exc


@app.get("/api/v1/cube/search")
async def search_cube(
    response: Response,
    ra_deg: float = Query(ge=0, lt=360),
    dec_deg: float = Query(ge=-90, le=90),
    radius_arcsec: float = Query(default=30, gt=0, le=1800),
) -> dict:
    """Find DR1 All-Sky Cube FITS tiles overlapping an ICRS coordinate."""
    try:
        products = await run_in_threadpool(
            discover_cube_products, ra_deg, dec_deg, radius_arcsec
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("SPHEREx DR1 cube discovery failed")
        raise HTTPException(status_code=502, detail="IRSA cube discovery failed; retry later") from exc
    response.headers["Cache-Control"] = "public, max-age=300, stale-while-revalidate=600"
    return {
        "status": "completed",
        "source_archive": "NASA/IPAC IRSA",
        "collection": "spherex_dr1_cube",
        "query": {"ra_deg": ra_deg, "dec_deg": dec_deg, "radius_arcsec": radius_arcsec},
        "result_count": len(products),
        "products": products,
        "synthetic": False,
    }


@app.get("/api/v1/cube/preview")
async def cube_preview(
    ra_deg: float = Query(ge=0, lt=360),
    dec_deg: float = Query(ge=-90, le=90),
    channel_index: int = Query(default=0, ge=0, le=101),
    radius_arcsec: float = Query(default=30, gt=0, le=1800),
    access_url: str | None = Query(default=None, min_length=1, max_length=2048),
    metadata_only: bool = Query(default=False),
) -> Response:
    """Return one display-only PNG after bounded, disk-backed FITS inspection."""
    product: dict = {}
    try:
        if access_url:
            product_url = trusted_cube_url(access_url)
        else:
            products = await run_in_threadpool(
                discover_cube_products, ra_deg, dec_deg, radius_arcsec
            )
            if not products:
                raise HTTPException(status_code=404, detail="No DR1 cube tile covers this position")
            product = products[0]
            product_url = product["access_url"]

        cache_key = (product_url, channel_index, round(ra_deg, 8), round(dec_deg, 8))
        cached = None if metadata_only else _get_cached_preview(cache_key)
        if cached is not None:
            metadata, png = cached
        else:
            metadata, png = await run_in_threadpool(
                _fetch_and_render_cube_channel,
                product_url,
                channel_index,
                ra_deg,
                dec_deg,
                render_png=not metadata_only,
            )
            if not metadata_only and png is not None:
                _put_cached_preview(cache_key, (metadata, png))

        if metadata_only:
            return JSONResponse(content=metadata)
        if png is None:
            raise CubeUpstreamError("Cube preview renderer returned no image")
    except HTTPException:
        raise
    except CubeUpstreamError as exc:
        logger.warning("Upstream cube preview failure: %s", exc)
        raise HTTPException(status_code=502, detail="IRSA cube download or inspection failed") from exc
    except CubeDataError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("SPHEREx cube preview failed")
        raise HTTPException(status_code=502, detail="Could not retrieve or inspect the cube; retry later") from exc

    observation_id = product.get("observation_id") or metadata.get("observation_id")
    headers = {
        "X-SPHEREX-Source": "NASA/IPAC IRSA",
        "X-SPHEREX-Product": "DR1 All-Sky Cube",
        "X-SPHEREX-Channel": _safe_header_value(metadata.get("channel_number"), "0"),
        "X-SPHEREX-Coverage-Fraction": _safe_header_value(metadata.get("coverage_fraction"), "0"),
        "X-SPHEREX-Units": _safe_header_value(metadata.get("units"), "unknown"),
        "X-SPHEREX-Flags-Nonzero-Pixels": _safe_header_value(metadata.get("flags_nonzero_pixel_count", 0), "0"),
        "X-SPHEREX-Synthetic": "false",
        "Cache-Control": "no-store",
    }
    if observation_id:
        headers["X-SPHEREX-Observation-Id"] = _safe_header_value(observation_id)
    if metadata.get("wavelength_um") is not None:
        headers["X-SPHEREX-Wavelength-Um"] = _safe_header_value(metadata["wavelength_um"])
    image_shape = metadata.get("image_shape")
    if isinstance(image_shape, list) and len(image_shape) == 2:
        headers["X-SPHEREX-Image-Height"] = _safe_header_value(image_shape[0])
        headers["X-SPHEREX-Image-Width"] = _safe_header_value(image_shape[1])
    query_pixel = metadata.get("query_pixel")
    if isinstance(query_pixel, dict):
        headers["X-SPHEREX-Query-Pixel-X"] = _safe_header_value(query_pixel.get("x"))
        headers["X-SPHEREX-Query-Pixel-Y"] = _safe_header_value(query_pixel.get("y"))
    return Response(content=png, media_type="image/png", headers=headers)
