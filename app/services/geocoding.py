"""Address geocoding lives in services, never in the VRP solver.

Photon returns GeoJSON [lon, lat]. Resolved coordinates are cached in memory
and in data/geocode_cache.json (which must not be committed: customer addresses
may be personal data). API callers receive row-specific failures instead of
silently inventing coordinates.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from pathlib import Path
from typing import Optional

import httpx

logger = logging.getLogger(__name__)
DEFAULT_CACHE_PATH = Path(__file__).resolve().parents[2] / "data" / "geocode_cache.json"
DEFAULT_PHOTON_URL = "https://photon.komoot.io/api/"
_USER_AGENT = "RoutePilot-DE/0.2 (route planning; contact: configure GEOCODER_USER_AGENT)"
_lock = threading.RLock()
_memory: dict[str, tuple[float, float]] = {}
_loaded_paths: set[str] = set()


class GeocodingError(ValueError):
    """An address was not geocodable; caller should report the order ID."""


def _key(address: str, postal_code: str, city: str, country: str) -> str:
    return " | ".join(" ".join(str(part).strip().split()).casefold() for part in (
        address, postal_code, city, country))


def _read_cache(path: Path) -> None:
    path_str = str(path)
    with _lock:
        if path_str in _loaded_paths:
            return
        _loaded_paths.add(path_str)
        if not path.exists():
            return
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if isinstance(value, list) and len(value) == 2:
                        lat, lon = float(value[0]), float(value[1])
                        if -90 <= lat <= 90 and -180 <= lon <= 180:
                            _memory[path_str + ":" + key] = (lat, lon)
        except (OSError, ValueError, TypeError):
            logger.warning("Ignoring corrupt geocoding cache at %s", path)


def _store_cache(path: Path, key: str, lat: float, lon: float) -> None:
    """Best effort atomic persistence; filesystem failure must not fail an order."""
    path_str = str(path)
    with _lock:
        _memory[path_str + ":" + key] = (lat, lon)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            data = {
                k[len(path_str) + 1:]: [v[0], v[1]]
                for k, v in _memory.items()
                if k.startswith(path_str + ":")
            }
            fd, tmp = tempfile.mkstemp(prefix=".geocode-", suffix=".json", dir=path.parent)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(data, handle, ensure_ascii=False, sort_keys=True, indent=2)
                os.replace(tmp, path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        except OSError as exc:
            logger.warning("Could not write geocoding cache: %s", exc)


async def geocode_address(
    address: str,
    postal_code: str,
    city: str,
    country: str = "Germany",
    *,
    client: Optional[httpx.AsyncClient] = None,
    photon_url: Optional[str] = None,
    cache_path: Optional[Path] = None,
) -> tuple[float, float]:
    """Resolve an address to (lat, lon); reusable client and cache support tests.

    Photon is the default provider. The API uses a bounded sequential request
    flow to avoid hammering the shared public service; deploy a dedicated
    instance for heavy commercial usage.
    """
    if not address.strip() or not postal_code.strip() or not city.strip():
        raise GeocodingError("address, postal_code and city are required")
    country = country.strip() or "Germany"
    key = _key(address, postal_code, city, country)
    path = Path(cache_path) if cache_path is not None else DEFAULT_CACHE_PATH
    # Do not share customer-address cache across organizations.
    use_cache = os.environ.get('ROUTEPILOT_AUTH_MODE', 'local').strip().lower() == 'local'
    if use_cache:
        _read_cache(path)
        with _lock:
            if (cached := _memory.get(str(path) + ':' + key)) is not None:
                return cached
    query = ", ".join((address.strip(), postal_code.strip(), city.strip(), country))
    service_url = (photon_url or os.environ.get("PHOTON_BASE_URL") or DEFAULT_PHOTON_URL).rstrip("/")
    owns_client = client is None
    http = client or httpx.AsyncClient(
        timeout=8.0,
        headers={"User-Agent": os.environ.get("GEOCODER_USER_AGENT", _USER_AGENT)},
    )
    try:
        response = await http.get(service_url, params={"q": query, "limit": 5})
        response.raise_for_status()
        features = response.json().get("features", [])
        if not isinstance(features, list):
            raise GeocodingError("geocoder returned an invalid response")
        match = None
        for feature in features:
            coords = feature.get("geometry", {}).get("coordinates", [])
            if not isinstance(coords, list) or len(coords) < 2:
                continue
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except (ValueError, TypeError):
                continue
            if -90 <= lat <= 90 and -180 <= lon <= 180:
                props = feature.get("properties", {})
                returned_country = str(props.get("country") or "").casefold()
                # Photon has multilingual country names; only reject a confidently
                # incompatible country when the response explicitly provides one.
                if returned_country and country.casefold() not in returned_country and not (
                    country.casefold() in {"germany", "deutschland", "de"} and
                    returned_country in {"germany", "deutschland", "allemagne"}
                ):
                    continue
                match = (lat, lon)
                break
        if match is None:
            raise GeocodingError(f"no matching address found for {query}")
        if use_cache:
            _store_cache(path, key, *match)
        return match
    except (httpx.HTTPError, ValueError) as exc:
        if isinstance(exc, GeocodingError):
            raise
        raise GeocodingError(f"geocoding failed for {query}: {exc}") from exc
    finally:
        if owns_client:
            await http.aclose()
