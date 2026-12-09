"""DataUpdateCoordinator and shared live fleet cache for Lothian Buses & Edinburgh Trams."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry, ConfigSubentry
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import LothianApi, LothianApiError
from .const import (
    CONF_DIRECTION,
    CONF_IDENTIFIER,
    CONF_LOCALITY,
    CONF_MODES,
    CONF_ROUTES,
    CONF_SCAN_INTERVAL,
    CONF_STOP_ID,
    CONF_STOP_NAME,
    CONF_STREET,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    FLEET_CACHE_TTL,
    get_route_colors,
)
from .stops import get_stop_by_id

_LOGGER = logging.getLogger(__name__)

MAX_TRANSIENT_ERRORS = 2
_POST_MIDNIGHT_RE = re.compile(r"^0[0-3]:\d{2}$")
_ROUTE_NAME_RE = re.compile(r"^Route (.+) schedule$")


def extract_registered_routes(
    hass: HomeAssistant,
    entry_id: str,
    subentry_id: str,
    stop_id: str,
) -> list[str]:
    """Recover route names for existing per-route schedule sensors from the entity registry."""
    routes: list[str] = []
    prefix = f"{stop_id}_route_"
    suffix = "_schedule"
    ent_reg = er.async_get(hass)

    for reg_entry in er.async_entries_for_config_entry(ent_reg, entry_id):
        if reg_entry.domain != "sensor":
            continue
        uid = reg_entry.unique_id or ""
        if reg_entry.config_subentry_id != subentry_id and not uid.startswith(prefix):
            continue
        if not (uid.startswith(prefix) and uid.endswith(suffix)):
            continue

        orig_name = (reg_entry.original_name or "").strip()
        route: str | None = None
        if orig_name.lower() == "tram schedule":
            route = "Tram"
        elif match := _ROUTE_NAME_RE.match(orig_name):
            route = match.group(1).strip()
        else:
            slug = uid[len(prefix) : -len(suffix)].strip("_")
            if slug:
                route = "Tram" if slug.lower() == "tram" else slug.upper()

        if route and route not in routes:
            routes.append(route)

    return routes


@dataclass
class FleetCache:
    """Shared live vehicle fleet cache (/vehicles/all) refreshed at most every FLEET_CACHE_TTL seconds."""

    api: LothianApi
    by_vehicle_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    by_trip_id: dict[str, dict[str, Any]] = field(default_factory=dict)
    route_colors: dict[str, tuple[str, str]] = field(default_factory=dict)
    last_fetched: float = -1e9

    async def async_refresh_if_stale(self) -> None:
        """Refresh /vehicles/all if older than FLEET_CACHE_TTL seconds."""
        now = time.monotonic()
        if now - self.last_fetched < FLEET_CACHE_TTL:
            return
        try:
            payload = await self.api.get_all_vehicles()
            vehicles = payload.get("vehicles") or []
            by_vid: dict[str, dict[str, Any]] = {}
            by_tid: dict[str, dict[str, Any]] = {}
            for v in vehicles:
                if not isinstance(v, dict):
                    continue
                vid = str(v.get("id") or v.get("vehicleID") or "").strip()
                tid = str(v.get("tripID") or "").strip()
                rname = str(v.get("routeName") or "").strip()
                if vid:
                    by_vid[vid] = v
                if tid:
                    by_tid[tid] = v
                if rname and v.get("routeColor"):
                    bg = str(v["routeColor"]).strip()
                    fg = str(v.get("routeTextColor") or "#FFFFFF").strip()
                    if not bg.startswith("#"):
                        bg = f"#{bg}"
                    if not fg.startswith("#"):
                        fg = f"#{fg}"
                    self.route_colors[rname] = (bg, fg)
            self.by_vehicle_id = by_vid
            self.by_trip_id = by_tid
            self.last_fetched = now
        except LothianApiError as err:
            _LOGGER.debug("Live fleet cache refresh failed (non-fatal): %s", err)

    def match_vehicle(
        self, vehicle_id: str | None, journey_id: str | None
    ) -> dict[str, Any] | None:
        """Find a live vehicle by fleet ID or trip/journey ID."""
        if vehicle_id:
            vid = str(vehicle_id).strip()
            if vid in self.by_vehicle_id:
                return self.by_vehicle_id[vid]
        if journey_id:
            tid = str(journey_id).strip()
            if tid in self.by_trip_id:
                return self.by_trip_id[tid]
        return None


@dataclass
class RuntimeData:
    """Shared API client, fleet cache, and per-stop coordinators."""

    api: LothianApi
    fleet: FleetCache
    coordinators: dict[str, StopCoordinator] = field(default_factory=dict)
    options_snapshot: dict[str, Any] = field(default_factory=dict)
    subentries_snapshot: dict[str, tuple[str | None, str]] = field(default_factory=dict)


type LothianConfigEntry = ConfigEntry[RuntimeData]


def parse_departure_board(
    stop_id: str,
    raw: dict[str, Any],
    fleet: FleetCache,
    fallback_meta: dict[str, Any] | None = None,
    extra_routes: list[str] | None = None,
) -> dict[str, Any]:
    """Parse /departureBoards/website JSON and enrich with live fleet & route colour metadata."""
    fallback = fallback_meta or {}
    raw_stop = raw.get("stop")
    stop_obj = raw_stop if isinstance(raw_stop, dict) else {}
    bundled = get_stop_by_id(stop_id) or {}

    stop_name = (
        stop_obj.get("name")
        or fallback.get(CONF_STOP_NAME)
        or bundled.get("name")
        or stop_id
    )
    identifier = (
        stop_obj.get("identifier")
        or fallback.get(CONF_IDENTIFIER)
        or bundled.get("indicator")
        or ""
    )
    direction = (
        stop_obj.get("direction")
        or fallback.get(CONF_DIRECTION)
        or bundled.get("direction")
        or ""
    )
    street = fallback.get(CONF_STREET) or bundled.get("street") or ""
    locality = fallback.get(CONF_LOCALITY) or bundled.get("locality") or ""

    services = raw.get("services") or []
    departures: list[dict[str, Any]] = []
    seen_routes: list[str] = []
    seen_routes_lower: set[str] = set()
    modes_set: set[str] = set(fallback.get(CONF_MODES) or bundled.get("modes") or [])

    def _add_seen_route(route_str: str) -> None:
        clean = route_str.strip()
        if clean and clean.lower() not in seen_routes_lower:
            seen_routes_lower.add(clean.lower())
            seen_routes.append(clean)

    now_ts = time.time()

    for svc in services:
        if not isinstance(svc, dict):
            continue
        svc_name = str(svc.get("service_name") or "").strip()
        _add_seen_route(svc_name)

        for dep in svc.get("departures") or []:
            if not isinstance(dep, dict):
                continue
            route = str(dep.get("service_name") or svc_name or "").strip()
            _add_seen_route(route)

            is_tram = route.lower() == "tram" or dep.get("transit_mode") == 0
            mode = "tram" if is_tram else "bus"
            modes_set.add(mode)

            raw_vid = dep.get("vehicle_id")
            vid = str(raw_vid).strip() if raw_vid else None
            raw_jid = dep.get("journey_id")
            jid = str(raw_jid).strip() if raw_jid else None

            live_veh = fleet.match_vehicle(vid, jid)
            if live_veh:
                if not vid and live_veh.get("id"):
                    vid = str(live_veh["id"]).strip()
                if live_veh.get("transitMode") == "tram":
                    mode = "tram"
                    modes_set.add("tram")

            bg_color, fg_color = get_route_colors(route, mode, fleet.route_colors)

            dep_unix = dep.get("departure_time_unix")
            if isinstance(dep_unix, (int, float)):
                expected_ts = float(dep_unix)
            else:
                mins_raw = dep.get("minutes", 0)
                expected_ts = now_ts + (float(mins_raw) * 60.0)

            minutes = dep.get("minutes")
            if not isinstance(minutes, int):
                minutes = max(0, int((expected_ts - now_ts) // 60))

            raw_coord = (live_veh or {}).get("coordinate")
            coord = raw_coord if isinstance(raw_coord, dict) else {}
            departures.append(
                {
                    "route": route,
                    "mode": mode,
                    "destination": str(dep.get("destination") or "").strip(),
                    "departure_time": str(dep.get("departure_time") or "").strip(),
                    "departure_time_iso": dep.get("departure_time_iso"),
                    "expected": expected_ts,
                    "minutes": max(0, minutes),
                    "real_time": bool(dep.get("real_time", False)),
                    "diverted": bool(dep.get("diverted", False)),
                    "part_route": bool(dep.get("partRoute", False)),
                    "occupancy_rate": dep.get("occupancy_rate"),
                    "journey_id": jid,
                    "vehicle_id": vid,
                    "route_color": bg_color,
                    "route_text_color": fg_color,
                    "vehicle_speed": (live_veh or {}).get("speed"),
                    "vehicle_bearing": (live_veh or {}).get("bearing"),
                    "vehicle_lat": coord.get("latitude"),
                    "vehicle_lon": coord.get("longitude"),
                    "vehicle_last_updated": (live_veh or {}).get("lastUpdated"),
                }
            )

    departures.sort(key=lambda d: (d["expected"], d["minutes"], d["route"]))

    # Union configured, bundled, and previously discovered routes so all routes
    # serving the stop remain present overnight when the live board is empty.
    for source_routes in (
        fallback.get(CONF_ROUTES),
        bundled.get("routes"),
        extra_routes,
    ):
        for rname in source_routes or ():
            if rname:
                _add_seen_route(str(rname))

    lines = []
    for rname in seen_routes:
        m = "tram" if rname.lower() == "tram" else "bus"
        bg, fg = get_route_colors(rname, m, fleet.route_colors)
        lines.append(
            {"id": rname, "name": rname, "color": bg, "text_color": fg, "mode": m}
        )

    if not modes_set:
        modes_set = {"bus"}

    return {
        "stop_id": str(stop_id),
        "stop_name": stop_name,
        "identifier": identifier,
        "direction": direction,
        "street": street,
        "locality": locality,
        "modes": sorted(modes_set),
        "lines": lines,
        "departures": departures,
    }


class StopCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls live Lothian Buses & Edinburgh Trams departures for a single stop subentry."""

    config_entry: LothianConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LothianConfigEntry,
        subentry: ConfigSubentry,
        api: LothianApi,
        fleet: FleetCache,
    ) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        stop_id = str(subentry.data[CONF_STOP_ID]).strip()
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{stop_id}",
            update_interval=timedelta(seconds=interval),
        )
        self.api = api
        self.fleet = fleet
        self.subentry = subentry
        self.stop_id = stop_id
        self.stop_name: str = subentry.data.get(CONF_STOP_NAME) or stop_id

        self.known_routes: list[str] = []
        self._known_routes_lower: set[str] = set()
        self._retained_post_midnight: dict[str, dict[str, Any]] = {}
        self._consecutive_errors = 0

        bundled = get_stop_by_id(stop_id) or {}
        registered = extract_registered_routes(
            hass, entry.entry_id, subentry.subentry_id, stop_id
        )
        for source in (
            subentry.data.get(CONF_ROUTES),
            bundled.get("routes"),
            registered,
        ):
            for rname in source or ():
                self.record_known_route(str(rname))

    def record_known_route(self, route: str) -> bool:
        """Add a route to known_routes if not already tracked (case-insensitive)."""
        clean = route.strip()
        if not clean or clean.lower() in self._known_routes_lower:
            return False
        self._known_routes_lower.add(clean.lower())
        self.known_routes.append(clean)
        return True

    def _persist_known_routes_if_needed(self) -> None:
        """Persist newly discovered routes into the stop subentry data."""
        current_sub = self.config_entry.subentries.get(self.subentry.subentry_id)
        if current_sub is None:
            return
        self.subentry = current_sub
        stored = [
            str(r).strip()
            for r in (current_sub.data.get(CONF_ROUTES) or [])
            if str(r).strip()
        ]
        stored_lower = {r.lower() for r in stored}
        missing = [r for r in self.known_routes if r.lower() not in stored_lower]
        if not missing:
            return

        updated_data = dict(current_sub.data)
        updated_data[CONF_ROUTES] = stored + missing
        self.hass.config_entries.async_update_subentry(
            self.config_entry,
            current_sub,
            data=updated_data,
        )
        if refreshed := self.config_entry.subentries.get(self.subentry.subentry_id):
            self.subentry = refreshed

    def _apply_post_midnight_retention(
        self, board: dict[str, Any], now_ts: float
    ) -> None:
        """Retain unexpired 00:00–03:59 departures when lothianapi.com drops them on midnight rollover."""
        live_deps: list[dict[str, Any]] = board.get("departures") or []

        def _dep_key(dep: dict[str, Any]) -> str:
            if dep.get("journey_id"):
                return f"jid:{dep['journey_id']}"
            return f"sched:{dep.get('route')}|{dep.get('destination')}|{dep.get('departure_time')}"

        # Prune expired retained entries
        self._retained_post_midnight = {
            k: v
            for k, v in self._retained_post_midnight.items()
            if v.get("expected", 0) > now_ts + 30
        }

        live_keys: set[str] = set()
        for dep in live_deps:
            key = _dep_key(dep)
            live_keys.add(key)
            dep_clock = str(dep.get("departure_time") or "")
            expected = dep.get("expected", 0)
            if (
                _POST_MIDNIGHT_RE.match(dep_clock)
                and now_ts < expected <= now_ts + 5400
            ):
                self._retained_post_midnight[key] = dict(dep)

        if not self._retained_post_midnight:
            return

        injected = False
        for key, cached in self._retained_post_midnight.items():
            if key in live_keys:
                continue
            c_route = str(cached.get("route") or "").lower()
            c_exp = float(cached.get("expected", 0))
            # Skip if live board already reports a departure on the same route within ±5 minutes
            if any(
                str(d.get("route") or "").lower() == c_route
                and abs(float(d.get("expected", 0)) - c_exp) <= 300
                for d in live_deps
            ):
                continue

            restored = dict(cached)
            restored["minutes"] = max(0, int((c_exp - now_ts) // 60))
            live_veh = self.fleet.match_vehicle(
                restored.get("vehicle_id"), restored.get("journey_id")
            )
            if live_veh:
                if not restored.get("vehicle_id") and live_veh.get("id"):
                    restored["vehicle_id"] = str(live_veh["id"]).strip()
                raw_coord = live_veh.get("coordinate")
                coord = raw_coord if isinstance(raw_coord, dict) else {}
                restored["vehicle_speed"] = live_veh.get("speed")
                restored["vehicle_bearing"] = live_veh.get("bearing")
                restored["vehicle_lat"] = coord.get("latitude")
                restored["vehicle_lon"] = coord.get("longitude")
                restored["vehicle_last_updated"] = live_veh.get("lastUpdated")
            live_deps.append(restored)
            injected = True

        if injected:
            live_deps.sort(key=lambda d: (d["expected"], d["minutes"], d["route"]))
            board["departures"] = live_deps

    def _aged_cached_board(self, now_ts: float) -> dict[str, Any]:
        """Return a copy of the last valid board with recalculated countdown minutes."""
        prev = dict(self.data or {})
        aged_deps: list[dict[str, Any]] = []
        for dep in prev.get("departures") or []:
            exp = dep.get("expected", 0)
            if exp > now_ts - 45:
                updated = dict(dep)
                updated["minutes"] = max(0, int((float(exp) - now_ts) // 60))
                aged_deps.append(updated)
        prev["departures"] = aged_deps
        return prev

    async def _async_update_data(self) -> dict[str, Any]:
        await self.fleet.async_refresh_if_stale()
        now_ts = time.time()
        try:
            raw = await self.api.get_departure_board(self.stop_id)
        except LothianApiError as err:
            self._consecutive_errors += 1
            if (
                self.data is not None
                and self._consecutive_errors <= MAX_TRANSIENT_ERRORS
            ):
                _LOGGER.debug(
                    "Transient error fetching stop %s (attempt %d/%d), keeping cached board: %s",
                    self.stop_id,
                    self._consecutive_errors,
                    MAX_TRANSIENT_ERRORS,
                    err,
                )
                return self._aged_cached_board(now_ts)
            raise UpdateFailed(
                f"Error fetching departures for stop {self.stop_id}: {err}"
            ) from err

        self._consecutive_errors = 0
        board = parse_departure_board(
            self.stop_id,
            raw,
            self.fleet,
            dict(self.subentry.data),
            extra_routes=self.known_routes,
        )
        self._apply_post_midnight_retention(board, now_ts)

        for line in board.get("lines") or []:
            rname = str(line.get("name") or line.get("id") or "").strip()
            if rname:
                self.record_known_route(rname)

        self._persist_known_routes_if_needed()
        return board
