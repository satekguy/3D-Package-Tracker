import asyncio
import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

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
    current_location: Optional[str] = ""
    status: Optional[str] = "Pending"


class PackageUpdate(BaseModel):
    label: Optional[str] = None
    carrier: Optional[str] = None
    origin: Optional[str] = None
    current_location: Optional[str] = None
    status: Optional[str] = None


async def poll_17track_once() -> None:
    opts = load_options()
    token = (opts.get("track17_token") or "").strip()
    db = load_db()
    packages: List[Dict[str, Any]] = db.get("packages", [])

    dest_addr = (opts.get("destination_address") or "").strip()
    dest_coords = await geocode_query(dest_addr, db) if dest_addr else None

    if not packages:
        db["last_poll_ts"] = int(time.time())
        db["last_poll_error"] = None
        save_db(db)
        return

    if not token:
        for pkg in packages:
            if pkg.get("origin") and not pkg.get("origin_coords"):
                pkg["origin_coords"] = await geocode_query(pkg["origin"], db)
            if pkg.get("current_location") and not pkg.get("current_coords"):
                pkg["current_coords"] = await geocode_query(pkg["current_location"], db)
            if dest_coords:
                pkg["dest_coords"] = dest_coords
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
                loc = latest_event.get("location") or pkg.get("current_location") or ""
                if latest_status:
                    pkg["status"] = str(latest_status)
                if loc:
                    pkg["current_location"] = str(loc)
                if latest_event.get("description"):
                    pkg["last_event"] = str(latest_event["description"])
                pkg["last_synced_ts"] = int(time.time())

            if pkg.get("origin"):
                coords = await geocode_query(pkg["origin"], db)
                if coords:
                    pkg["origin_coords"] = coords
            if pkg.get("current_location"):
                coords = await geocode_query(pkg["current_location"], db)
                if coords:
                    pkg["current_coords"] = coords
            if dest_coords:
                pkg["dest_coords"] = dest_coords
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
    asyncio.create_task(background_poller())


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/state")
async def get_state() -> JSONResponse:
    opts = load_options()
    db = load_db()
    mask_street = bool(opts.get("mask_street_on_ui", True))
    dest_raw = (opts.get("destination_address") or "").strip()
    dest_coords = await geocode_query(dest_raw, db) if dest_raw else None
    save_db(db)

    return JSONResponse(
        {
            "packages": db.get("packages", []),
            "destination": {
                "label": mask_address(dest_raw, mask_street),
                "coords": dest_coords,
            },
            "last_poll_ts": db.get("last_poll_ts", 0),
            "last_poll_error": db.get("last_poll_error"),
            "poll_interval_minutes": int(opts.get("poll_interval_minutes") or 60),
            "has_token": bool((opts.get("track17_token") or "").strip()),
        }
    )


@app.post("/api/packages")
async def add_package(item: PackageCreate) -> JSONResponse:
    num = item.tracking_number.strip()
    if not num:
        raise HTTPException(status_code=400, detail="Tracking number is required")

    db = load_db()
    opts = load_options()
    dest_raw = (opts.get("destination_address") or "").strip()
    dest_coords = await geocode_query(dest_raw, db) if dest_raw else None

    origin_coords = await geocode_query(item.origin or "", db) if item.origin else None
    current_coords = (
        await geocode_query(item.current_location or "", db)
        if item.current_location
        else None
    )

    pkg = {
        "tracking_number": num,
        "label": (item.label or "").strip() or num,
        "carrier": (item.carrier or "").strip(),
        "origin": (item.origin or "").strip(),
        "current_location": (item.current_location or "").strip(),
        "status": (item.status or "Pending").strip(),
        "last_event": "",
        "origin_coords": origin_coords,
        "current_coords": current_coords,
        "dest_coords": dest_coords,
        "created_ts": int(time.time()),
        "last_synced_ts": 0,
    }

    existing_idx = next(
        (i for i, p in enumerate(db["packages"]) if p["tracking_number"] == num),
        None,
    )
    if existing_idx is not None:
        db["packages"][existing_idx].update({k: v for k, v in pkg.items() if v})
    else:
        db["packages"].append(pkg)

    save_db(db)
    return JSONResponse({"ok": True, "package": pkg})


@app.patch("/api/packages/{tracking_number}")
async def update_package(tracking_number: str, patch: PackageUpdate) -> JSONResponse:
    db = load_db()
    pkg = next((p for p in db["packages"] if p["tracking_number"] == tracking_number), None)
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")

    for field in ("label", "carrier", "origin", "current_location", "status"):
        val = getattr(patch, field)
        if val is not None:
            pkg[field] = val.strip()

    if pkg.get("origin"):
        pkg["origin_coords"] = await geocode_query(pkg["origin"], db)
    if pkg.get("current_location"):
        pkg["current_coords"] = await geocode_query(pkg["current_location"], db)

    save_db(db)
    return JSONResponse({"ok": True, "package": pkg})


@app.delete("/api/packages/{tracking_number}")
async def delete_package(tracking_number: str) -> JSONResponse:
    db = load_db()
    before = len(db["packages"])
    db["packages"] = [p for p in db["packages"] if p["tracking_number"] != tracking_number]
    if len(db["packages"]) == before:
        raise HTTPException(status_code=404, detail="Package not found")
    save_db(db)
    return JSONResponse({"ok": True})


@app.post("/api/poll")
async def force_poll() -> JSONResponse:
    await poll_17track_once()
    db = load_db()
    return JSONResponse(
        {
            "ok": True,
            "last_poll_ts": db.get("last_poll_ts", 0),
            "last_poll_error": db.get("last_poll_error"),
        }
    )
