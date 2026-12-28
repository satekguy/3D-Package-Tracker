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
    if not destination and ("delivered" in latest_status or "collection" in latest_status or "pickup" in latest_status):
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
                lat = float(rows[0]["lat"])
                lon = float(rows[0]["lon"])
                cache[key] = {"lat": lat, "lon": lon, "ts": int(time.time())}
                return {"lat": lat, "lon": lon}
    except Exception:
        return None
    return None


class PackageCreate(BaseModel):
    tracking_number: str
    label: Optional[str] = ""
    carrier: Optional[str] = ""
    origin: Optional[str] = ""
    destination: Optional[str] = ""
    current_location: Optional[str] = ""
    status: Optional[str] = "Pending"


class PackageUpdate(BaseModel):
    label: Optional[str] = None
    carrier: Optional[str] = None
    origin: Optional[str] = None
    destination: Optional[str] = None
    current_location: Optional[str] = None
    status: Optional[str] = None


async def _populate_pkg_coords(pkg: Dict[str, Any], db: Dict[str, Any], fallback_dest: str) -> None:
    if pkg.get("origin"):
        coords = await geocode_query(pkg["origin"], db)
        if coords:
            pkg["origin_coords"] = coords
    if pkg.get("current_location"):
        coords = await geocode_query(pkg["current_location"], db)
        if coords:
            pkg["current_coords"] = coords

    effective_dest = (pkg.get("destination") or fallback_dest or "").strip()
    if effective_dest:
        coords = await geocode_query(effective_dest, db)
        if coords:
            pkg["dest_coords"] = coords

    waypoints = pkg.get("waypoints") or []
    coords_list = []
    for wp in waypoints:
        c = await geocode_query(wp, db)
        if c:
            coords_list.append(c)
    pkg["waypoint_coords"] = coords_list


async def poll_17track_once() -> None:
    opts = load_options()
    token = (opts.get("track17_token") or "").strip()
    fallback_dest = (opts.get("destination_address") or "").strip()
    db = load_db()
    packages: List[Dict[str, Any]] = db.get("packages", [])

    if not packages:
        db["last_poll_ts"] = int(time.time())
        db["last_poll_error"] = None
        save_db(db)
        return

    if not token:
        for pkg in packages:
            await _populate_pkg_coords(pkg, db, fallback_dest)
        db["last_poll_ts"] = int(time.time())
        db["last_poll_error"] = "No 17TRACK API token configured (using manual/cached locations)."
        save_db(db)
        return

    payload = [{"number": p["tracking_number"]} for p in packages if p.get("tracking_number")]
    headers = {"17token": token, "Content-Type": "application/json"}
    poll_error = None

    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                "https://api.17track.net/track/v2.2/gettrackinfo",
                headers=headers,
                json=payload,
            )
            resp.raise_for_status()
            body = resp.json()

        accepted = (((body or {}).get("data") or {}).get("accepted")) or []
        by_num = {item.get("number"): item for item in accepted if item.get("number")}

        for pkg in packages:
            num = pkg.get("tracking_number")
            info = by_num.get(num)
            if info:
                track_info = info.get("track_info") or {}
                latest_status = (track_info.get("latest_status") or {}).get("status")
                latest_event = track_info.get("latest_event") or {}
                origin, current_loc, dest, ordered_locs = _extract_route_from_track_info(track_info)

                if latest_status:
                    pkg["status"] = str(latest_status)
                if origin:
                    pkg["origin"] = origin
                if current_loc:
                    pkg["current_location"] = current_loc
                if dest:
                    pkg["destination"] = dest
                if ordered_locs:
                    pkg["waypoints"] = ordered_locs
                if latest_event.get("description"):
                    pkg["last_event"] = str(latest_event["description"])
                pkg["last_synced_ts"] = int(time.time())

            await _populate_pkg_coords(pkg, db, fallback_dest)
    except Exception as exc:
        poll_error = f"17TRACK poll failed: {exc}"

    db["last_poll_ts"] = int(time.time())
    db["last_poll_error"] = poll_error
    save_db(db)


async def background_poller() -> None:
    await asyncio.sleep(5)
    while True:
        opts = load_options()
        interval_min = int(opts.get("poll_interval_minutes") or 60)
        interval_sec = max(15 * 60, min(1440 * 60, interval_min * 60))
        try:
            await poll_17track_once()
        except Exception:
            pass
        await asyncio.sleep(interval_sec)


@app.on_event("startup")
async def on_startup() -> None:
    asyncio.create_task(background
