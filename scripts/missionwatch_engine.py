"""
missionwatch_engine.py -- MISSIONWATCH: real-time divergence monitoring for an
active CAP mission, as distinct from the MEF page's pre-mission BRIEFING.

DAFI 15-129 Sec 4.2 distinguishes MISSIONWATCH (monitoring conditions during
an in-progress mission so a commander can make a dynamic go/no-go call) from
METWATCH (a weather-service function CAP doesn't perform -- CAP doesn't issue
amended TAFs). This engine implements the quantifiable subset of Attachment 2,
Table A2.1's TAF-amendment-criteria as "has the observed/reported situation
diverged from what was forecast" checks:

  Rule 1 (wind):    TAF-forecast wind at now vs current METAR wind.
  Rule 5 (altimeter): current METAR altimeter crossing the 31.00"/28.00"
                      safety thresholds (these are absolute limits, not a
                      forecast comparison -- TAFs don't carry altimeter).
  Rules 2-3 (icing/turbulence): nearby PIREPs (observations.pirep) reporting
                      MOD-or-greater icing/turbulence, cross-checked against
                      active AIRMET/SIGMET coverage for that phenomenon at
                      that point -- if no covering AIRMET/SIGMET exists, the
                      report is "unforecast."

Rules 4, 6-10 (weather warning/advisory occur/non-occur logic, thunderstorm
timing, BECMG/FM timing, TEMPO-vs-predominant judgment) require comparing
forecast TEXT sequences in ways that need real meteorological judgment, not
just threshold comparison -- deliberately not automated here. The page lists
them as a manual-review reference instead of pretending to flag them.

Also checks current METAR ceiling against the mission's CAPR 70-10 weather
gate -- AFAM/VFR-only (default) or IFR-capable Corporate, see
DEFAULT_CRITERIA/VALID_CRITERIA and _ceiling_check() -- not a Table A2.1
rule, and deliberately not a forecast-vs-observed divergence: a ceiling
that's low but matches what the TAF already forecast would never trip the
divergence checks above, even though it's a real, current go/no-go problem
(the trigger case: KSEF on mission 27-T-3917, 1300-1600ft ceiling,
correctly forecast, never flagged). Like the altimeter check, this is a
current absolute-threshold check, not limited to reporting sites only --
it just has nothing to evaluate at a non-reporting outlying field, same as
every other check here.

Reuses mef_engine.py's existing TAF/METAR parsing and get_taf()/get_metar()
fallback logic wholesale rather than re-implementing it -- this module only
adds the forecast-vs-observed divergence layer and the PIREP/AIRMET tie-in.
"""
import logging
import re
from datetime import datetime, timedelta, timezone

from scripts import mef_engine as me
from scripts import mef_clusters

UTC = timezone.utc
logger = logging.getLogger(__name__)

# Real CAP mission numbers (e.g. 27-A-0001: year-type/region letter-sequence)
# -- kept permissive on the letter/sequence segments since those vary by
# wing/mission-type convention, but anchored to reject anything that isn't
# plainly a short alphanumeric-plus-hyphen identifier.
MISSION_ID_RE = re.compile(r"^[A-Z0-9]{1,6}(-[A-Z0-9]{1,6}){1,3}$")

# hfmetar/MADIS-sourced stations store MADIS's own comma-delimited internal
# record in observations.metar.raw_text, not real WMO METAR text (see
# ingest_madis_surface.py's write_metar_rows docstring) -- same guard
# applied across EWMC/weather_impacts/weather_map/weather_station/AvTrack
# earlier this session; MISSIONWATCH was built after that pass and missed it.
REAL_METAR_RE = re.compile(r"^(?:(?:METAR|SPECI)\s+)?[A-Z0-9]{3,4}\s+\d{6}Z")

PIREP_RADIUS_NM = 50
PIREP_LOOKBACK_HOURS = 2
WIND_SPEED_DELTA_KT = 10
WIND_SHIFT_DEG = 30
WIND_SHIFT_MIN_KT = 15  # shift rule only applies when wind/gusts >= this
ALT_HIGH_INHG = 31.00
ALT_LOW_INHG = 28.00
SEVERE_TURB_ICING = ("SEV", "SEV-EXTM", "EXTM")

# Which CAPR 70-10 weather gate applies to a mission -- VFR-only AFAM
# (1000ft hard floor, no IFR release tiers) or IFR-capable Corporate (800ft
# FRO / 500ft SFRO release tiers). Defaults to AFAM, the common case (e.g.
# cadet Flight Academy missions can't legally continue under IFR at all).
DEFAULT_CRITERIA = "capr7010_afam"
VALID_CRITERIA = ("capr7010_afam", "capr7010_corporate")
_criteria_cache = {}


def _normalize_criteria(criteria):
    criteria = (criteria or "").strip() or DEFAULT_CRITERIA
    if criteria not in VALID_CRITERIA:
        raise ValueError("unknown criteria %r -- must be one of %s" % (criteria, ", ".join(VALID_CRITERIA)))
    return criteria


def _load_criteria(criteria_name):
    if criteria_name not in _criteria_cache:
        _criteria_cache[criteria_name] = me.load_criteria(criteria_name)
    return _criteria_cache[criteria_name]


def _site_latlon(icao, conn):
    cur = conn.cursor()
    cur.execute("""SELECT ST_Y(location::geometry), ST_X(location::geometry)
                   FROM observations.airports WHERE station_id = %s""", (icao,))
    row = cur.fetchone()
    return (row[0], row[1]) if row and row[0] is not None else (None, None)


def _nearby_pireps(lat, lon, now, conn):
    cur = conn.cursor()
    cutoff = now - timedelta(hours=PIREP_LOOKBACK_HOURS)
    cur.execute("""
        SELECT report_time, flight_level, turbulence_intensity, turbulence_type,
               icing_intensity, icing_type, raw_text,
               ST_Y(location::geometry), ST_X(location::geometry)
        FROM observations.pirep
        WHERE report_time >= %s
          AND location IS NOT NULL
          AND ST_DWithin(location::geography,
                          ST_SetSRID(ST_MakePoint(%s, %s), 4326)::geography,
                          %s)
        ORDER BY report_time DESC
    """, (cutoff, lon, lat, PIREP_RADIUS_NM * 1852.0))
    cols = ["report_time", "flight_level", "turbulence_intensity", "turbulence_type",
            "icing_intensity", "icing_type", "raw_text", "lat", "lon"]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _point_covered(lat, lon, phenomenon, hazards):
    """True if any active AIRMET/SIGMET of this phenomenon covers (lat, lon)."""
    from shapely.geometry import Point, Polygon
    pt = Point(lon, lat)
    for h in hazards:
        if h.get("phenomenon") != phenomenon:
            continue
        coords = h.get("coordinates") or []
        if len(coords) < 3:
            continue
        ring = [(c_lon, c_lat) for c_lat, c_lon in coords]
        try:
            if Polygon(ring).contains(pt):
                return True
        except Exception:
            continue
    return False


def _wind_divergence(forecast, observed):
    fdir, fspd, fgst = forecast.get("wdir"), forecast.get("wspd"), forecast.get("wgst")
    odir, ospd, ogst = observed.get("wdir"), observed.get("wspd"), observed.get("wgst")
    if ospd is None or fspd is None:
        return None
    f_peak = fgst or fspd
    o_peak = ogst or ospd
    spd_delta = abs(o_peak - f_peak)
    shift = None
    if fdir is not None and odir is not None and max(f_peak, o_peak) >= WIND_SHIFT_MIN_KT:
        diff = abs(fdir - odir) % 360
        shift = min(diff, 360 - diff)
    flags = []
    if spd_delta > WIND_SPEED_DELTA_KT:
        flags.append("speed/gust changed %dkt (forecast %d, observed %d)" %
                      (spd_delta, f_peak, o_peak))
    if shift is not None and shift > WIND_SHIFT_DEG:
        flags.append("direction shifted %d\u00b0 (forecast %s, observed %s)" %
                      (shift, fdir, odir))
    if not flags:
        return None
    return {"rule": "wind", "severity": "WATCH", "detail": "; ".join(flags)}


def _altimeter_divergence(observed):
    alt = observed.get("alt")
    if alt is None:
        return None
    if alt >= ALT_HIGH_INHG:
        return {"rule": "altimeter", "severity": "WATCH",
                "detail": "altimeter %.2f\" at/above %.2f\" threshold" % (alt, ALT_HIGH_INHG)}
    if alt <= ALT_LOW_INHG:
        return {"rule": "altimeter", "severity": "ALERT",
                "detail": "altimeter %.2f\" at/below %.2f\" threshold" % (alt, ALT_LOW_INHG)}
    return None


def _ceiling_check(observed, crit):
    """Absolute ceiling floor, not a forecast-vs-observed divergence (TAFs
    carry ceiling too, but a non-reporting outlying field has no forecast
    layer to diverge from either -- this still needs to fire for it).

    Branches on the mission's criteria profile: AFAM/VFR-only missions have
    a single hard floor (1000ft) with no IFR release tiers at all; IFR-
    capable Corporate missions use the graduated FRO/SFRO ceiling tiers
    (800/500ft) instead -- applying AFAM's VFR floor to a Corporate mission
    would be wrong in the other direction (too strict: a Corporate mission
    can legally release under IFR at 900ft, an AFAM one cannot)."""
    cl = me.ceiling_of(observed.get("clouds"))
    if cl is None:
        return None
    cov, ceil_ft = cl
    ceil_txt = "%s%03d" % (cov, ceil_ft // 100)
    if crit.get("ifr_release_possible"):
        sfro_min, fro_min = crit["sfro_min_ceiling_ft"], crit["fro_min_ceiling_ft"]
        if ceil_ft < sfro_min:
            return {"rule": "ceiling", "severity": "ALERT",
                    "detail": "ceiling %s below the %dft release floor (Wing CC/CD/DO required)" % (ceil_txt, sfro_min)}
        if ceil_ft < fro_min:
            return {"rule": "ceiling", "severity": "WATCH",
                    "detail": "ceiling %s below the %dft FRO tier (SFRO release required)" % (ceil_txt, fro_min)}
    else:
        vfr_min = crit["vfr_min_ceiling_ft"]
        if ceil_ft < vfr_min:
            return {"rule": "ceiling", "severity": "ALERT",
                    "detail": "ceiling %s below the %dft AFAM/VFR-only minimum" % (ceil_txt, vfr_min)}
    watch_lt = crit["advisory_ceil_lt"]
    if ceil_ft < watch_lt:
        return {"rule": "ceiling", "severity": "WATCH",
                "detail": "ceiling %s below the %dft local advisory threshold" % (ceil_txt, watch_lt)}
    return None


def _icing_turbulence_divergences(lat, lon, now, hazards, conn):
    out = []
    for p in _nearby_pireps(lat, lon, now, conn):
        for kind, intensity_key, type_key, phenom in (
            ("turbulence", "turbulence_intensity", "turbulence_type", "TURB"),
            ("icing", "icing_intensity", "icing_type", "ICE"),
        ):
            intensity = p.get(intensity_key)
            if not intensity or intensity in ("NEG", "NONE", "SMTH-LGT", "LGT"):
                continue
            covered = _point_covered(p["lat"], p["lon"], phenom, hazards)
            out.append({
                "rule": kind,
                "severity": "ALERT" if (not covered or intensity in SEVERE_TURB_ICING) else "WATCH",
                "detail": "%s %s reported %s nm, %s ago%s: %s" % (
                    intensity, p.get(type_key) or kind, PIREP_RADIUS_NM,
                    _age_str(now, p["report_time"]),
                    "" if covered else " (no covering AIRMET/SIGMET -- unforecast)",
                    p["raw_text"],
                ),
            })
    return out


def _age_str(now, t):
    if t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    mins = int((now - t).total_seconds() // 60)
    return "%dh%02dm" % (mins // 60, mins % 60) if mins >= 60 else "%dm" % mins


def _overall(divergences):
    if any(d["severity"] == "ALERT" for d in divergences):
        return "ALERT"
    if divergences:
        return "WATCH"
    return "NORMAL"


def evaluate_site(icao, now, model_batch, hazards, conn, criteria_name=DEFAULT_CRITERIA):
    taf_text, taf_src = me.get_taf(icao, model_batch)
    metar_text, obs_time = me.get_metar(icao, now)
    if metar_text and not REAL_METAR_RE.match(metar_text):
        metar_text = None  # MADIS internal CSV, not real coded METAR text -- see REAL_METAR_RE comment

    forecast_state = {}
    if taf_text:
        try:
            taf = me.parse_taf(taf_text, now)
            forecast_state, _trans = me.state_at(taf, now)
        except Exception as e:
            logger.warning("TAF parse failed for %s: %s", icao, e)

    observed_state = {}
    if metar_text:
        try:
            observed_state = me.parse_metar(metar_text, now)["state"]
        except Exception as e:
            logger.warning("METAR parse failed for %s: %s", icao, e)

    divergences = []
    if forecast_state and observed_state:
        wd = _wind_divergence(forecast_state, observed_state)
        if wd:
            divergences.append(wd)
    if observed_state:
        ad = _altimeter_divergence(observed_state)
        if ad:
            divergences.append(ad)
        cc = _ceiling_check(observed_state, _load_criteria(criteria_name))
        if cc:
            divergences.append(cc)

    lat, lon = _site_latlon(icao, conn)
    if lat is not None:
        divergences.extend(_icing_turbulence_divergences(lat, lon, now, hazards, conn))

    return {
        "station_id": icao,
        "lat": lat,
        "lon": lon,
        "taf_text": taf_text,
        "taf_source": taf_src,
        "metar_text": metar_text,
        "metar_age": _age_str(now, obs_time) if obs_time else None,
        "divergences": divergences,
        "overall": _overall(divergences),
    }


def _evaluate_sites(icaos, now, criteria_name=DEFAULT_CRITERIA):
    conn = me.get_connection()
    model_batch = me._model_taf_batch(icaos, now=now, until=now + timedelta(hours=3))

    from airmet_sigmet_api_fetcher import AviationWeatherAPI
    try:
        api = AviationWeatherAPI()
        hazards = api.get_active_airmets(timestamp=now) + api.get_active_sigmets(timestamp=now)
    except Exception as e:
        logger.warning("AIRMET/SIGMET fetch failed, icing/turb checks will show unforecast: %s", e)
        hazards = []

    return [evaluate_site(icao, now, model_batch, hazards, conn, criteria_name=criteria_name) for icao in icaos]


def evaluate_cluster(cluster_key, now=None):
    preset = mef_clusters.get_preset(cluster_key)
    if not preset:
        raise ValueError("unknown cluster: %s" % cluster_key)
    now = now or datetime.now(UTC)
    icaos = [preset["primary"]] + list(preset["satellites"])
    criteria_name = _normalize_criteria(preset.get("criteria"))

    sites = _evaluate_sites(icaos, now, criteria_name=criteria_name)
    return {
        "cluster": cluster_key,
        "label": preset["label"],
        "criteria": criteria_name,
        "generated_at": now.isoformat(),
        "sites": sites,
        "overall": _overall([d for s in sites for d in s["divergences"]]),
    }


def _normalize_mission_id(mission_id):
    mission_id = (mission_id or "").strip().upper()
    if not mission_id:
        raise ValueError("mission ID is required for an ad hoc mission (e.g. 27-A-0001)")
    if not MISSION_ID_RE.match(mission_id):
        raise ValueError("mission ID %r doesn't look like a CAP mission number (e.g. 27-A-0001)" % mission_id)
    return mission_id


def save_mission(mission_id, primary, satellites, mission_name=None, criteria=None):
    """Upsert an ad hoc mission definition, keyed by the real CAP mission
    number -- this is what makes ?mission_id=27-A-0001 both the shareable
    URL and the real-world identifier, with no separate internal id."""
    mission_id = _normalize_mission_id(mission_id)
    primary = (primary or "").strip().upper()
    if not primary:
        raise ValueError("primary field (ICAO) is required")
    satellites = [s.strip().upper() for s in (satellites or []) if s.strip()]
    criteria = _normalize_criteria(criteria)

    conn = me.get_connection()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO observations.missionwatch_missions
            (mission_id, mission_name, primary_icao, satellites, criteria, updated_at)
        VALUES (%s, %s, %s, %s, %s, NOW())
        ON CONFLICT (mission_id) DO UPDATE SET
            mission_name = EXCLUDED.mission_name,
            primary_icao = EXCLUDED.primary_icao,
            satellites = EXCLUDED.satellites,
            criteria = EXCLUDED.criteria,
            updated_at = NOW()
    """, (mission_id, mission_name, primary, satellites, criteria))
    conn.commit()
    return {"mission_id": mission_id, "mission_name": mission_name,
            "primary_icao": primary, "satellites": satellites, "criteria": criteria}


def load_mission(mission_id):
    mission_id = _normalize_mission_id(mission_id)
    conn = me.get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT mission_id, mission_name, primary_icao, satellites, criteria
                   FROM observations.missionwatch_missions WHERE mission_id = %s""", (mission_id,))
    row = cur.fetchone()
    if not row:
        raise ValueError("no saved mission %r -- watch it once first" % mission_id)
    return {"mission_id": row[0], "mission_name": row[1], "primary_icao": row[2],
            "satellites": row[3], "criteria": row[4]}


def evaluate_adhoc(primary, satellites, mission_name=None, mission_id=None, now=None, criteria=None):
    """Ad hoc MISSION entry -- same real-time divergence checks as a preset
    cluster, but for a one-off primary+satellite field set with no entry in
    mef_clusters.py. Mirrors mef_api.py's own ad hoc MISSION path (Gerry
    confirmed 2026-12-02 that one needs no AvTrack/code-change dependency
    either) -- unlike that page, MISSIONWATCH doesn't need a route/ETE
    flight-planning model, just the flat field list to monitor.

    mission_id, when given, is the real CAP mission number (e.g. 27-A-0001)
    -- saved via save_mission() so the mission can be reloaded later by
    GET /api/missionwatch/mission/<mission_id> (a shareable URL).

    criteria selects which CAPR 70-10 weather gate to apply (see
    DEFAULT_CRITERIA/VALID_CRITERIA) -- defaults to AFAM/VFR-only."""
    primary = (primary or "").strip().upper()
    if not primary:
        raise ValueError("primary field (ICAO) is required")
    satellites = [s.strip().upper() for s in (satellites or []) if s.strip()]
    criteria = _normalize_criteria(criteria)

    if mission_id:
        save_mission(mission_id, primary, satellites, mission_name=mission_name, criteria=criteria)

    now = now or datetime.now(UTC)
    icaos = [primary] + satellites

    sites = _evaluate_sites(icaos, now, criteria_name=criteria)
    return {
        "cluster": None,
        "mission_id": _normalize_mission_id(mission_id) if mission_id else None,
        "primary_icao": primary,
        "satellites": satellites,
        "criteria": criteria,
        "label": mission_name or ("Mission -- %s" % primary),
        "generated_at": now.isoformat(),
        "sites": sites,
        "overall": _overall([d for s in sites for d in s["divergences"]]),
    }


def evaluate_saved_mission(mission_id, now=None):
    """Reload path for a shared URL -- look up the stored definition by
    mission number, then run the same evaluation as evaluate_adhoc()."""
    saved = load_mission(mission_id)
    return evaluate_adhoc(saved["primary_icao"], saved["satellites"],
                           mission_name=saved["mission_name"], mission_id=saved["mission_id"], now=now,
                           criteria=saved["criteria"])


MANUAL_REVIEW_RULES = [
    {"rule": 4, "title": "Weather warning criteria",
     "text": "A warning-criteria phenomenon (e.g. severe convective SIGMET) occurs "
             "that wasn't forecast, or was forecast but is no longer expected to occur."},
    {"rule": 6, "title": "Forecast weather advisory criteria",
     "text": "An advisory-criteria phenomenon occurs unforecast, or was forecast but "
             "no longer expected."},
    {"rule": 7, "title": "Thunderstorms",
     "text": "Thunderstorms begin or end at a materially different time than forecast."},
    {"rule": 8, "title": "Temporary vs. predominant conditions",
     "text": "A condition coded TEMPO is behaving as the predominant condition, or "
             "vice versa."},
    {"rule": 9, "title": "BECMG/FM timing",
     "text": "A transition (BECMG/FM group) is occurring at a materially different "
             "time than forecast."},
    {"rule": 10, "title": "Representative conditions",
     "text": "The forecast, taken as a whole, no longer represents conditions "
             "a crew would actually encounter -- a catch-all judgment call."},
]
