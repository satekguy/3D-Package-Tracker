import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

DATA_DIR = Path("/data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "packages_globe.json"
OPTIONS_PATH = Path("/data/options.json")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

app = FastAPI(title="Packages Globe")
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

DEFAULT_DB: Dict[str, Any] = {
    "packages": [],
    "geocode_cache": {},
    "last_poll_ts": 0,
    "last_poll_error": None,
}

GENERIC_LOCATIONS = {"south africa", "portugal", "china", "united states", "uk", "unknown"}


def load_options() -> Dict[str, Any]:
    defaults = {
        "destination_address": "",
        "track17_token": "",
        "poll_interval_minutes": 60,
        "mask_street_on_ui": True,
    }
    if OPTIONS_PATH.exists():
        try:
            data = json.loads(OPTIONS_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                defaults.update(data)
        except Exception:
            pass
    return defaults


def load_db() -> Dict[str, Any]:
    if not DB_PATH.exists():
        return json.loads(json.dumps(DEFAULT_DB))
    try:
        data = json.loads(DB_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return json.loads(json.dumps(DEFAULT_DB))
        for k, v in DEFAULT_DB.items():
            data.setdefault(k, json.loads(json.dumps(v)))
        return data
    except Exception:
        return json.loads(json.dumps(DEFAULT_DB))


def save_db(data: Dict[str, Any]) -> None:
    tmp = DB_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, DB_PATH)


def mask_address(addr: str, mask_street: bool) -> str:
    if not addr:
        return ""
    if not mask_street:
        return addr
    parts = [p.strip() for p in addr.split(",") if p.strip()]
    if len(parts) >= 2:
        return ", ".join(parts[1:])
    return addr


def _clean_location(loc: Optional[str]) -> str:
    val = (loc or "").strip()
    if not val:
        return ""
    if " - " in val and "postnet" in val.lower():
        val = val.split(" - ", 1)[1].strip()
    return val


def _extract_route_from_track_info(track_info: Dict[str, Any]) -> Tuple[str, str, str, List[str]]:
    """Return (origin, current_location, destination, ordered_locations) from 17TRACK v2.2."""
    providers = ((track_info.get("tracking") or {}).get("providers")) or []
    events: List[Dict[str, Any]] = []
    for prov in providers:
        if isinstance(prov, dict) and isinstance(prov.get("events"), list):
            events.extend([e for e in prov["events"] if isinstance(e, dict)])

    def event_sort_key(ev: Dict[str, Any]) -> str:
        return str(ev.get("time_iso") or ev.get("time_utc") or ev.get("time") or "")

    events.sort(key=event_sort_key)

    ordered_locs: List[str] = []
    for ev in events:
        loc = _clean_location(ev.get("location"))
        if loc and (not ordered_locs or ordered_locs[-1].lower() != loc.lower()):
            ordered_locs.append(loc)

    latest_event = track_info.get("latest_event") or {}
    latest_status = str((track_info.get("latest_status") or {}).get("status") or "").lower()
    current_loc = _clean_location(latest_event.get("location")) or (ordered_locs[-1] if ordered_locs else "")

    specific_locs = [l for l in ordered_locs if l.lower() not in GENERIC_LOCATIONS]
    origin = specific_locs[0] if specific_locs else (ordered_locs[0] if ordered_locs else "")

    shipping_info = track_info.get("shipping_info") or {}
    recipient = ((shipping_info.get("recipient_address") or {}).get("address") or "").strip()
    shipper = ((shipping_info.get("shipper_address") or {}).get("address") or "").strip()
    if shipper and not origin:
        origin = shipper

    destination = recipient
    if not destination and (
        "delivered" in latest_status
        or "collection" in latest_status
        or "pickup" in latest_status
    ):
        destination = current_loc
    if not destination and len(specific_locs) >= 2:
        destination = specific_locs[-1]

    return origin, current_loc, destination, ordered_locs


async def geocode_query(query: str, db: Dict[str, Any]) -> Optional[Dict[str, float]]:
    q = (query or "").strip()
    if not q:
        return None
    key = q.lower()
    cache = db["geocode_cache"]
    if key in cache and isinstance(cache[key], dict):
        entry = cache[key]
        if "lat" in entry and "lon" in entry:
            return {"lat": float(entry["lat"]), "lon": float(entry["lon"])}

    url = "https://nominatim.openstreetmap.org/search"
    params = {"q": q, "format": "json", "limit": 1}
    headers = {"User-Agent": "HomeAssistant-PackagesGlobe/1.0"}
    try:
        async with httpx.AsyncClient(timeout=12.0) as client:
            resp = await client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            rows = resp.json()
            if rows:
                lat = float(rows
