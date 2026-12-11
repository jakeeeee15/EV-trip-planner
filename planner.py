import asyncio
import math
import os
import httpx

USER_AGENT = "EVRoutePitstopPlanner/2.1"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
OSRM_URL = "https://router.project-osrm.org/route/v1/driving"
BEE_API_URL = "https://ev-charging-stations-api.vercel.app/v1/stations/near"
OCM_URL = "https://api.openchargemap.io/v3/poi/"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"

_FOOD_CACHE: dict[tuple[float, float], list[dict]] = {}


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def min_distance_to_path_km(lat: float, lon: float, path_slice: list[list[float]]) -> float:
    if not path_slice:
        return 999.0
    step = max(1, len(path_slice) // 25)
    best = 999.0
    for pt_lat, pt_lon in path_slice[::step]:
        d = haversine_km(lat, lon, pt_lat, pt_lon)
        if d < best:
            best = d
    return round(best, 2)


async def search_locations(client: httpx.AsyncClient, query: str, limit: int = 6) -> list[dict]:
    resp = await client.get(
        NOMINATIM_URL,
        params={"q": query, "format": "json", "limit": limit, "countrycodes": "in"},
        headers={"User-Agent": USER_AGENT},
        timeout=8.0,
    )
    resp.raise_for_status()
    return [
        {
            "lat": float(item["lat"]),
            "lon": float(item["lon"]),
            "label": item["display_name"],
            "type": item.get("type", "").replace("_", " ").title(),
        }
        for item in resp.json()
    ]


async def geocode_place(client: httpx.AsyncClient, query: str) -> dict:
    matches = await search_locations(client, query, limit=1)
    if not matches:
        raise ValueError(f"Location not found: {query}")
    return matches[0]


async def fetch_osrm_route_coords(
    client: httpx.AsyncClient, waypoints: list[tuple[float, float]], overview: str = "full"
) -> dict | None:
    if len(waypoints) < 2:
        return None
    coords_str = ";".join(f"{lon},{lat}" for lat, lon in waypoints)
    try:
        resp = await client.get(
            f"{OSRM_URL}/{coords_str}",
            params={"overview": overview, "geometries": "geojson"},
            headers={"User-Agent": USER_AGENT},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return None
        data = resp.json()
        if data.get("code") != "Ok" or not data.get("routes"):
            return None
        route = data["routes"][0]
        raw_coords = (route.get("geometry") or {}).get("coordinates") or []
        return {
            "distance_km": round(route["distance"] / 1000.0, 2),
            "duration_min": round(route["duration"] / 60.0, 1),
            "path": [[c[1], c[0]] for c in raw_coords],
        }
    except Exception:
        return None


async def fetch_route(client: httpx.AsyncClient, src: dict, dst: dict) -> dict:
    route = await fetch_osrm_route_coords(
        client, [(src["lat"], src["lon"]), (dst["lat"], dst["lon"])], overview="full"
    )
    if not route:
        raise ValueError("Could not compute driving route between locations")
    return route


def build_route_windows(
    path: list[list[float]],
    total_km: float,
    real_range_km: float,
    start_soc: float,
    reserve_soc: float = 0.15,
    charge_to_soc: float = 0.85,
) -> list[dict]:
    usable_now_km = real_range_km * max(0.05, start_soc - reserve_soc)
    full_leg_km = real_range_km * max(0.10, charge_to_soc - reserve_soc)

    if total_km <= usable_now_km:
        return []

    windows = []
    current_budget_km = usable_now_km
    covered_km = 0.0

    while total_km - covered_km > current_budget_km and len(windows) < 5:
        stop_km = round(covered_km + current_budget_km * 0.92, 1)
        if stop_km >= total_km - 10.0:
            break

        low_km = max(10.0, stop_km - 20.0)
        high_km = min(total_km - 5.0, stop_km + 10.0)
        windows.append({
            "stop_number": len(windows) + 1,
            "low_km": round(low_km, 1),
            "target_km": stop_km,
            "high_km": round(high_km, 1),
            "points": [],
            "center": None,
        })

        covered_km = stop_km
        current_budget_km = full_leg_km

    cum_dist = 0.0
    for i in range(1, len(path)):
        lat1, lon1 = path[i - 1]
        lat2, lon2 = path[i]
        cum_dist += haversine_km(lat1, lon1, lat2, lon2)

        for w in windows:
            if w["low_km"] <= cum_dist <= w["high_km"]:
                w["points"].append([lat2, lon2])
            if w["center"] is None and cum_dist >= w["target_km"]:
                w["center"] = {"lat": lat2, "lon": lon2}

    for w in windows:
        if not w["points"] and path:
            idx = min(len(path) - 1, max(0, int((w["target_km"] / max(total_km, 1)) * len(path))))
            w["points"] = [path[idx]]
        if w["center"] is None:
            pt = w["points"][len(w["points"]) // 2]
            w["center"] = {"lat": pt[0], "lon": pt[1]}

    return windows


def sample_corridor_points(points: list[list[float]], max_samples: int = 5) -> list[list[float]]:
    if len(points) <= max_samples:
        return points
    step = max(1, len(points) // max_samples)
    sampled = points[::step][:max_samples]
    if points[-1] not in sampled:
        sampled[-1] = points[-1]
    return sampled


def estimate_battery_kwh(nominal_range_km: float) -> float:
    return round(max(15.0, nominal_range_km / 5.2), 1)


def build_charge_plan(
    arrival_soc_pct: int,
    target_soc_pct: int,
    battery_kwh: float,
    power_kw: float | None,
) -> dict:
    effective_target = max(arrival_soc_pct, target_soc_pct)
    gain_pct = max(0, effective_target - arrival_soc_pct)
    kwh_needed = round(battery_kwh * (gain_pct / 100.0), 1)
    charger_kw = power_kw if (power_kw and power_kw > 0) else 25.0
    est_min = round((kwh_needed / (charger_kw * 0.90)) * 60) if kwh_needed > 0 else 0
    return {
        "arrival_soc_pct": arrival_soc_pct,
        "target_soc_pct": effective_target,
        "charge_gain_pct": gain_pct,
        "kwh_needed": kwh_needed,
        "est_charge_min": est_min,
    }


async def search_bee_directory(
    client: httpx.AsyncClient, lat: float, lon: float, radius_km: float, dc_only: bool
) -> list[dict]:
    params = {"lat": lat, "lng": lon, "radius": radius_km, "vehicle": "car", "limit": 20}
    if dc_only:
        params["current"] = "dc"
    try:
        resp = await client.get(BEE_API_URL, params=params, timeout=6.0)
        if resp.status_code != 200:
            return []
        payload = resp.json()
        items = payload.get("data") or payload.get("stations") or payload.get("results") or []
        if not isinstance(items, list):
            return []
    except Exception:
        return []

    stations = []
    for st in items:
        s_lat = st.get("lat") or st.get("latitude")
        s_lon = st.get("lng") or st.get("lon") or st.get("longitude")
        if s_lat is None or s_lon is None:
            continue
        power = st.get("max_power_kw") or st.get("power_kw") or st.get("kw")
        try:
            power_kw = float(power) if power is not None else None
        except (TypeError, ValueError):
            power_kw = None

        stations.append({
            "name": st.get("name") or st.get("title") or st.get("operator") or "EV Charging Station",
            "address": st.get("address") or st.get("city") or st.get("state") or "India",
            "lat": float(s_lat),
            "lon": float(s_lon),
            "power_kw": power_kw,
            "operator": st.get("operator") or "",
            "source": "BEE EV Directory",
        })
    return stations


async def search_ocm(
    client: httpx.AsyncClient, lat: float, lon: float, radius_km: float, api_key: str, dc_only: bool
) -> list[dict]:
    if not api_key:
        return []
    params = {
        "output": "json",
        "latitude": lat,
        "longitude": lon,
        "distance": radius_km,
        "distanceunit": "KM",
        "maxresults": 15,
        "compact": "true",
        "verbose": "false",
    }
    try:
        resp = await client.get(
            OCM_URL, params=params, headers={"User-Agent": USER_AGENT, "X-API-Key": api_key}, timeout=6.0
        )
        if resp.status_code != 200:
            return []
        data = resp.json()
    except Exception:
        return []

    stations = []
    for item in data:
        addr = item.get("AddressInfo") or {}
        s_lat, s_lon = addr.get("Latitude"), addr.get("Longitude")
        if s_lat is None or s_lon is None:
            continue
        conns = item.get("Connections") or []
        max_kw = max((c.get("PowerKW") or 0 for c in conns), default=0)
        if dc_only and max_kw and max_kw < 15:
            continue
        op = (item.get("OperatorInfo") or {}).get("Title") or ""
        stations.append({
            "name": addr.get("Title") or "EV Charging Station",
            "address": ", ".join(p for p in [addr.get("AddressLine1"), addr.get("Town")] if p) or "India",
            "lat": float(s_lat),
            "lon": float(s_lon),
            "power_kw": float(max_kw) if max_kw > 0 else None,
            "operator": op,
            "source": "OpenChargeMap",
        })
    return stations


async def search_overpass_corridor(
    client: httpx.AsyncClient, sampled_points: list[list[float]], radius_m: int
) -> list[dict]:
    if not sampled_points:
        return []
    coord_pairs = ", ".join(f"{lat},{lon}" for lat, lon in sampled_points)
    query = f"""
    [out:json][timeout:7];
    (
      node["amenity"="charging_station"](around:{radius_m},{coord_pairs});
      way["amenity"="charging_station"](around:{radius_m},{coord_pairs});
    );
    out center 20;
    """
    try:
        resp = await client.post(
            OVERPASS_URL, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=8.0
        )
        if resp.status_code != 200:
            return []
        elements = resp.json().get("elements", [])
    except Exception:
        return []

    stations = []
    for el in elements:
        tags = el.get("tags", {})
        if tags.get("bicycle") == "yes" and tags.get("motorcar") != "yes":
            continue
        s_lat = el.get("lat") or (el.get("center") or {}).get("lat")
        s_lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if s_lat is None or s_lon is None:
            continue

        raw_kw = tags.get("socket:type2_combo:output") or tags.get("capacity") or ""
        power_kw = None
        for token in str(raw_kw).replace("kW", " ").split():
            try:
                val = float(token)
                if val >= 3:
                    power_kw = val
                    break
            except ValueError:
                pass

        stations.append({
            "name": tags.get("name") or tags.get("operator") or "EV Charging Station",
            "address": tags.get("addr:street") or tags.get("addr:city") or "Highway Corridor",
            "lat": float(s_lat),
            "lon": float(s_lon),
            "power_kw": power_kw,
            "operator": tags.get("operator") or "",
            "source": "OpenStreetMap",
        })
    return stations


def deduplicate_stations(raw_stations: list[dict], path_slice: list[list[float]]) -> list[dict]:
    merged = []
    for st in raw_stations:
        dup_idx = None
        for idx, existing in enumerate(merged):
            if haversine_km(st["lat"], st["lon"], existing["lat"], existing["lon"]) <= 0.12:
                dup_idx = idx
                break
        if dup_idx is None:
            st["corridor_dist_km"] = min_distance_to_path_km(st["lat"], st["lon"], path_slice)
            st["sources"] = [st["source"]]
            merged.append(st)
        else:
            existing = merged[dup_idx]
            if st["source"] not in existing["sources"]:
                existing["sources"].append(st["source"])
            if not existing.get("power_kw") and st.get("power_kw"):
                existing["power_kw"] = st["power_kw"]
            if len(st.get("name", "")) > len(existing.get("name", "")):
                existing["name"] = st["name"]
    return merged


async def find_nearby_amenities(
    client: httpx.AsyncClient, lat: float, lon: float, radius_m: int = 400
) -> list[dict]:
    cache_key = (round(lat, 3), round(lon, 3))
    if cache_key in _FOOD_CACHE:
        return _FOOD_CACHE[cache_key]

    query = f"""
    [out:json][timeout:6];
    (
      node["amenity"~"restaurant|cafe|fast_food|food_court"](around:{radius_m},{lat},{lon});
      way["amenity"~"restaurant|cafe|fast_food|food_court"](around:{radius_m},{lat},{lon});
    );
    out center 6;
    """
    spots = []
    seen = set()
    try:
        resp = await client.post(
            OVERPASS_URL, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=7.0
        )
        if resp.status_code == 200:
            for el in resp.json().get("elements", []):
                tags = el.get("tags", {})
                name = tags.get("name")
                if not name or name.lower() in seen:
                    continue
                seen.add(name.lower())
                f_lat = el.get("lat") or (el.get("center") or {}).get("lat")
                f_lon = el.get("lon") or (el.get("center") or {}).get("lon")
                walk_m = round(haversine_km(lat, lon, float(f_lat), float(f_lon)) * 1000) if f_lat else None
                spots.append({
                    "name": name,
                    "type": tags.get("amenity", "food").replace("_", " ").title(),
                    "cuisine": tags.get("cuisine", "").replace(";", ", "),
                    "walk_m": walk_m,
                })
    except Exception:
        pass

    result = spots[:5]
    _FOOD_CACHE[cache_key] = result
    return result


async def attach_real_detours(
    client: httpx.AsyncClient,
    candidates: list[dict],
    src_geo: dict,
    dst_geo: dict,
    base_duration_min: float,
) -> list[dict]:
    async def measure_one(st: dict) -> dict:
        if st["corridor_dist_km"] <= 1.5:
            st["detour_km"] = st["corridor_dist_km"]
            st["detour_min"] = round(st["corridor_dist_km"] * 1.8, 1)
            return st

        detour_route = await fetch_osrm_route_coords(
            client,
            [
                (src_geo["lat"], src_geo["lon"]),
                (st["lat"], st["lon"]),
                (dst_geo["lat"], dst_geo["lon"]),
            ],
            overview="false",
        )
        if detour_route:
            st["detour_min"] = max(0.0, round(detour_route["duration_min"] - base_duration_min, 1))
            st["detour_km"] = st["corridor_dist_km"]
        else:
            st["detour_km"] = st["corridor_dist_km"]
            st["detour_min"] = round(st["corridor_dist_km"] * 2.2, 1)
        return st

    return await asyncio.gather(*(measure_one(c) for c in candidates))


def pick_minimum_detour_stop(enriched: list[dict], prefer_food: bool) -> dict | None:
    if not enriched:
        return None

    def sort_key(st: dict):
        food_bonus = min(len(st.get("food_spots", [])), 3) * 0.6 if prefer_food else 0.0
        kw_bonus = min(st.get("power_kw") or 0, 120) / 150.0
        effective_detour = max(0.0, st["detour_min"] - food_bonus - kw_bonus)
        return (round(effective_detour, 2), st["detour_km"])

    ranked = sorted(enriched, key=sort_key)
    for idx, st in enumerate(ranked):
        st["selection_rank"] = idx + 1
    return ranked[0]


async def collect_window_chargers(
    client: httpx.AsyncClient,
    window: dict,
    radius_km: float,
    supports_dc: bool,
    ocm_key: str,
) -> list[dict]:
    center = window["center"]
    sampled = sample_corridor_points(window["points"], max_samples=5)

    results = await asyncio.gather(
        search_bee_directory(client, center["lat"], center["lon"], radius_km, dc_only=supports_dc),
        search_ocm(client, center["lat"], center["lon"], radius_km, ocm_key, dc_only=supports_dc),
        search_overpass_corridor(client, sampled, radius_m=int(radius_km * 1000)),
    )

    combined = []
    for group in results:
        combined.extend(group)
    return deduplicate_stations(combined, window["points"])


async def plan_ev_trip(
    source: str,
    destination: str,
    car_model: str,
    nominal_range_km: float,
    supports_dc: bool,
    start_soc_pct: int,
    target_soc_pct: int = 85,
    prefer_food: bool = True,
    source_coords: dict | None = None,
    destination_coords: dict | None = None,
) -> dict:
    real_range_km = round(nominal_range_km * 0.80, 1)
    battery_kwh = estimate_battery_kwh(nominal_range_km)
    start_soc = start_soc_pct / 100.0
    ocm_key = os.getenv("OPENCHARGEMAP_API_KEY", "").strip()

    limits = httpx.Limits(max_connections=15, max_keepalive_connections=10)
    async with httpx.AsyncClient(limits=limits) as client:
        if source_coords and destination_coords:
            src_geo, dst_geo = source_coords, destination_coords
        else:
            src_task = (
                asyncio.sleep(0, result=source_coords)
                if source_coords
                else geocode_place(client, source)
            )
            dst_task = (
                asyncio.sleep(0, result=destination_coords)
                if destination_coords
                else geocode_place(client, destination)
            )
            src_geo, dst_geo = await asyncio.gather(src_task, dst_task)

        route = await fetch_route(client, src_geo, dst_geo)

        windows = build_route_windows(
            path=route["path"],
            total_km=route["distance_km"],
            real_range_km=real_range_km,
            start_soc=start_soc,
            charge_to_soc=target_soc_pct / 100.0,
        )

        pitstops = []
        for win in windows:
            mode = "corridor"
            stations = await collect_window_chargers(
                client, win, radius_km=2.5, supports_dc=supports_dc, ocm_key=ocm_key
            )

            if not stations:
                mode = "detour_fallback"
                stations = await collect_window_chargers(
                    client, win, radius_km=12.0, supports_dc=supports_dc, ocm_key=ocm_key
                )

            stations.sort(key=lambda s: s["corridor_dist_km"])
            top_candidates = stations[:2]

            with_detours = await attach_real_detours(
                client, top_candidates, src_geo, dst_geo, route["duration_min"]
            )

            enriched = []
            for st in with_detours:
                st["food_spots"] = await find_nearby_amenities(
                    client, st["lat"], st["lon"], radius_m=400
                )
                st["charge_plan"] = build_charge_plan(
                    arrival_soc_pct=15,
                    target_soc_pct=target_soc_pct,
                    battery_kwh=battery_kwh,
                    power_kw=st.get("power_kw"),
                )
                enriched.append(st)

            best = pick_minimum_detour_stop(enriched, prefer_food=prefer_food)
            alternatives = [s for s in enriched if best and s is not best]

            pitstops.append({
                "stop_number": win["stop_number"],
                "target_km": win["target_km"],
                "search_mode": mode,
                "search_center": win["center"],
                "recommended": best,
                "alternatives": alternatives,
            })

    usable_initial_km = round(real_range_km * max(0.05, start_soc - 0.15), 1)

    return {
        "vehicle": {
            "model": car_model,
            "claimed_range_km": nominal_range_km,
            "highway_range_km": real_range_km,
            "usable_start_km": usable_initial_km,
            "start_soc_pct": start_soc_pct,
            "target_soc_pct" : target_soc_pct
        },
        "source": src_geo,
        "destination": dst_geo,
        "route": route,
        "stops_needed": len(windows),
        "pitstops": pitstops,
    }