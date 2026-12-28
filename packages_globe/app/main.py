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

PARCELSAPP_BASE = "https://parcelsapp.com/api/v5"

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
        "parcelsapp_api_key": os.environ.get("PARCELSAPP_API_KEY", ""),
        "destination_country": "South Africa",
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


def _extract_route_from_17track(track_info: Dict[str, Any]) -> Tuple[str, str, str, List[str]]:
    providers = ((track_info.get("tracking") or {}).get("providers")) or []
    events: List[Dict[str, Any]] = []
    for prov in providers:
        if isinstance(prov, dict) and isinstance(prov.get("events"), list):
            events.extend([e for e in prov["events"] if isinstance(e, dict)])

    events.sort(key=lambda ev: str(ev.get("time_iso") or ev.get("time_utc") or ev.get("time") or ""))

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


async def _poll_parcelsapp(
    api_key: str,
    packages: List[Dict[str, Any]],
    dest_country: str,
) -> Tuple[Dict[str, Dict[str, Any]], Optional[str]]:
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    shipments = [
        {
            "tracking_number": p["tracking_number"],
            "destination_country": dest_country or "South Africa",
            **({"carrier_hint": p["carrier"]} if p.get("carrier") else {}),
        }
        for p in packages
        if p.get("tracking_number")
    ]
    if not shipments:
        return {}, None

    results_by_num: Dict[str, Dict[str, Any]] = {}
    async with httpx.AsyncClient(timeout=25.0) as client:
        create_resp = await client.post(
            f"{PARCELSAPP_BASE}/trackings",
            headers=headers,
            json={"shipments": shipments, "language": "en"},
        )
        create_resp.raise_for_status()
        created = create_resp.json()
        request_id = created.get("request_id")
        if not request_id:
            return {}, f"ParcelsApp missing request_id: {created}"

        payload: Dict[str, Any] = created
        for _ in range(8):
            if payload.get("done"):
                break
            await asyncio.sleep(2.5)
            poll_resp = await client.get(
                f"{PARCELSAPP_BASE}/trackings/{request_id}",
                headers=headers,
            )
            poll_resp.raise_for_status()
            payload = poll_resp.json()

        for item in payload.get("results") or []:
            shipment = item.get("shipment") or {}
            num = shipment.get("tracking_number") or item.get("tracking_number")
            if not num:
                continue
            states = shipment.get("states") or []
            states_sorted = sorted(states, key=lambda s: str(s.get("date") or ""))
            ordered_locs: List[str] = []
            for st in states_sorted:
                loc = _clean_location(st.get("location"))
                if loc and (not ordered_locs or ordered_locs[-1].lower() != loc.lower()):
                    ordered_locs.append(loc)

            specific_locs = [l for l in ordered_locs if l.lower() not in GENERIC_LOCATIONS]
            origin = specific_locs[0] if specific_locs else (ordered_locs[0] if ordered_locs else "")
            current_loc = ordered_locs[-1] if ordered_locs else ""
            status_val = str(shipment.get("status") or (states_sorted[-1].get("status") if states_sorted else "") or "In Transit")
            last_event = str((states_sorted[-1].get("status") if states_sorted else "") or "")

            dest = ""
            if any(k in status_val.lower() for k in ("delivered", "collection", "pickup")):
                dest = current_loc
            elif len(specific_locs) >= 2:
                dest = specific_locs[-1]

            results_by_num[num] = {
                "status": status_val,
                "origin": origin,
                "current_location": current_loc,
                "destination": dest,
                "waypoints": ordered_locs,
                "last_event": last_event,
                "error": shipment.get("error"),
            }

        errs = [f"{k}: {v['error']}" for k, v in results_by_num.items() if v.get("error")]
        err_msg = ("ParcelsApp errors: " + "; ".join(errs)) if errs else None
        return results_by_num, err_msg


async def _register_17track(token: str, numbers: List[str]) -> Dict[str, Any]:
    headers = {"17token": token, "Content-Type": "application/json"}
    payload = [{"number": n} for n in numbers if n]
    if not payload:
        return {}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await client.post(
            "https://api.17track.net/track/v2.2/register",
            headers=headers,
            json=payload,
        )
        resp.raise_for_status()
        return resp.json()


async def poll_trackers_once() -> None:
    opts = load_options()
    parcels_key = (opts.get("parcelsapp_api_key") or "").strip()
    track17_token = (opts.get("track17_token") or "").strip()
    fallback_dest = (opts.get("destination_address") or "").strip()
    dest_country = (opts.get("destination_country") or "South Africa").strip()
    db = load_db()
    packages: List[Dict[str, Any]] = db.get("packages", [])

    if not packages:
        db["last_poll_ts"] = int(time.time())
        db["last_poll_error"] = None
        save_db(db)
        return

    poll_error: Optional[str] = None
    handled_nums = set()

    if parcels_key:
        try:
            p_results, p_err = await _poll_parcelsapp(parcels_key, packages, dest_country)
            for pkg in packages:
                num = pkg.get("tracking_number")
                info = p_results.get(num)
                if info and not info.get("error"):
                    if info.get("status"):
                        pkg["status"] = info["status"]
                    if info.get("origin"):
                        pkg["origin"] = info["origin"]
                    if info.get("current_location"):
                        pkg["current_location"] = info["current_location"]
                    if info.get("destination"):
                        pkg["destination"] = info["destination"]
                    if info.get("waypoints"):
                        pkg["waypoints"] = info["waypoints"]
                    if info.get("last_event"):
                        pkg["last_event"] = info["last_event"]
                    pkg["last_synced_ts"] = int(time.time())
                    handled_nums.add(num)
            poll_error = p_err
        except Exception as exc:
            poll_error = f"ParcelsApp poll failed: {exc}"

    remaining = [p for p in packages if p.get("tracking_number") not in handled_nums]
    if remaining and track17_token:
        numbers = [p["tracking_number"] for p in remaining]
        headers = {"17token": track17_token, "Content-Type": "application/json"}
        try:
            async with httpx.AsyncClient(timeout=20.0) as client:
                resp = await client.post(
                    "https://api.17track.net/track/v2.2/gettrackinfo",
                    headers=headers,
                    json=[{"number": n} for n in numbers],
                )
                resp.raise_for_status()
                body = resp.json()

            data = (body or {}).get("data") or {}
            accepted = data.get("accepted") or []
            rejected = data.get("rejected") or []

            to_register = [
                r.get("number")
                for r in rejected
                if r.get("number") and ((r.get("error") or {}).get("code") == -18019902)
            ]
            if to_register:
                await _register_17track(track17_token, to_register)

            by_num = {item.get("number"): item for item in accepted if item.get("number")}
            for pkg in remaining:
                num = pkg.get("tracking_number")
                info = by_num.get(num)
                if info:
                    track_info = info.get("track_info") or {}
                    latest_status = (track_info.get("latest_status") or {}).get("status")
                    latest_event = track_info.get("latest_event") or {}
                    origin, current_loc, dest, ordered_locs = _extract_route_from_17track(track_info)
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

            if rejected and not accepted and not poll_error:
                errs = [
                    f"{r.get('number')}: {(r.get('error') or {}).get('code')} {(r.get('error') or {}).get('message')}"
                    for r in rejected
                ]
                poll_error = "17TRACK rejected: " + "; ".join(errs)
        except Exception as exc:
            if not poll_error:
                poll_error = f"17TRACK poll failed: {exc}"
    elif not parcels_key and not track17_token:
        poll_error = "No ParcelsApp API key or 17TRACK API token configured (using manual/cached locations)."

    for pkg in packages:
        await _populate_pkg_coords(pkg, db, fallback_dest)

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
            await poll_trackers_once()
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
            "has_parcelsapp_key": bool((opts.get("parcelsapp_api_key") or "").strip()),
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
    fallback_dest = (opts.get("destination_address") or "").strip()
    track17_token = (opts.get("track17_token") or "").strip()

    pkg = {
        "tracking_number": num,
        "label": (item.label or "").strip() or num,
        "carrier": (item.carrier or "").strip(),
        "origin": (item.origin or "").strip(),
        "destination": (item.destination or "").strip(),
        "current_location": (item.current_location or "").strip(),
        "status": (item.status or "Pending").strip(),
        "last_event": "",
        "waypoints": [],
        "origin_coords": None,
        "current_coords": None,
        "dest_coords": None,
        "waypoint_coords": [],
        "created_ts": int(time.time()),
        "last_synced_ts": 0,
    }
    await _populate_pkg_coords(pkg, db, fallback_dest)

    existing_idx = next(
        (i for i, p in enumerate(db["packages"]) if p["tracking_number"] == num),
        None,
    )
    if existing_idx is not None:
        db["packages"][existing_idx].update({k: v for k, v in pkg.items() if v})
    else:
        db["packages"].append(pkg)

    save_db(db)

    if track17_token:
        try:
            await _register_17track(track17_token, [num])
        except Exception:
            pass

    return JSONResponse({"ok": True, "package": pkg})


@app.patch("/api/packages/{tracking_number}")
async def update_package(tracking_number: str, patch: PackageUpdate) -> JSONResponse:
    db = load_db()
    opts = load_options()
    fallback_dest = (opts.get("destination_address") or "").strip()
    pkg = next((p for p in db["packages"] if p["tracking_number"] == tracking_number), None)
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")

    for field in ("label", "carrier", "origin", "destination", "current_location", "status"):
        val = getattr(patch, field)
        if val is not None:
            pkg[field] = val.strip()

    await _populate_pkg_coords(pkg, db, fallback_dest)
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
    await poll_trackers_once()
    db = load_db()
    return JSONResponse(
        {
            "ok": True,
            "last_poll_ts": db.get("last_poll_ts", 0),
            "last_poll_error": db.get("last_poll_error"),
        }
    )
