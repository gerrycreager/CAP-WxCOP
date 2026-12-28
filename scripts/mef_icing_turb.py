#!/var/www/cap_winds_app/venv/bin/python3
"""
mef_icing_turb.py -- model-implied icing/turbulence potential for MEF,
computed from an RRFS current-conditions (F000) vertical profile.

Not a certified icing/turbulence forecast -- a model-implied risk index,
feeding MEF's existing "HAZARDS NOT IN THE TAF" section (which already
tells the briefer to check PIREPs/G-AIRMET/SIGMET/CWA; this adds a real
computed signal alongside that pointer, not instead of it).

Reuses two standard manual-sounding techniques against RRFS's own
temp/dewpoint/wind profile (scripts/rrfs_sounding_extract.py, already
fetched today for Soundings -- no new GRIB variables, no new ingest):

- Icing potential: levels between 0 and -20C where dewpoint depression is
  small (<3C, i.e. near-saturated/in cloud) -- the classic manual "icing
  layer" check forecasters have used for decades.
- Turbulence potential: vertical wind shear between adjacent levels below
  ~700mb (~10,000ft). CAP's GA missions fly low, so this deliberately
  targets low-level mechanical/wind-shear turbulence, not jet-level CAT --
  Ellrod/GTG-style indices are tuned for FL250+ and are the wrong tool for
  this altitude range.

Degrades silently (returns no layers for a site) if RRFS prslev isn't
available for any reason -- this is a supplementary signal, not a
required one.
"""
import math

from scripts.rrfs_sounding_extract import get_rrfs_soundings_batch, _latest_available_rrfs_cycle

ICING_TOP_C = 0
ICING_BOTTOM_C = -20
ICING_SPREAD_MAX_C = 3

SHEAR_FLOOR_MB = 700  # only the lower atmosphere -- see module docstring
SHEAR_WATCH_KT_PER_1000FT = 6
SHEAR_ALERT_KT_PER_1000FT = 10


def _ft(height_m):
    return round(height_m * 3.28084) if height_m is not None else None


def _group_consecutive(flagged):
    """Returns (start, end) index pairs for each run of consecutive True values."""
    groups = []
    i, n = 0, len(flagged)
    while i < n:
        if not flagged[i]:
            i += 1
            continue
        j = i
        while j + 1 < n and flagged[j + 1]:
            j += 1
        groups.append((i, j))
        i = j + 1
    return groups


def _icing_layers(profile):
    flagged = [
        lv.get("temp_c") is not None and lv.get("dewpoint_c") is not None
        and ICING_BOTTOM_C <= lv["temp_c"] <= ICING_TOP_C
        and (lv["temp_c"] - lv["dewpoint_c"]) < ICING_SPREAD_MAX_C
        for lv in profile
    ]
    layers = []
    for i, j in _group_consecutive(flagged):
        lo_t = min(lv["temp_c"] for lv in profile[i:j + 1])
        hi_t = max(lv["temp_c"] for lv in profile[i:j + 1])
        # round() to int rather than "%.0f" on the floats directly -- a
        # value like -0.4 formats as the confusing "-0" under %.0f (printf
        # negative-zero), but round()'s int result has no signed zero.
        lo_i, hi_i = round(lo_t), round(hi_t)
        temp_desc = "%dC" % lo_i if lo_i == hi_i else "%d to %dC" % (lo_i, hi_i)
        layers.append({
            "rule": "icing", "severity": "WATCH",
            "bottom_ft": _ft(profile[i].get("height_m")), "top_ft": _ft(profile[j].get("height_m")),
            "detail": "model sounding near-saturated, %s -- icing potential" % temp_desc,
        })
    return layers


def _wind_components_kt(lv):
    spd, dirn = lv.get("wind_speed_kt"), lv.get("wind_dir_deg")
    if spd is None or dirn is None:
        return None
    rad = math.radians(dirn)
    return -spd * math.sin(rad), -spd * math.cos(rad)


def _turbulence_layers(profile):
    n = len(profile)
    flagged = [False] * n
    shear_at = [None] * n  # peak of the adjacent-pair shear(s) touching this level
    for i in range(n - 1):
        lo, hi = profile[i], profile[i + 1]
        if (lo.get("pressure_mb") or 0) < SHEAR_FLOOR_MB:
            continue
        uv_lo, uv_hi = _wind_components_kt(lo), _wind_components_kt(hi)
        h_lo, h_hi = lo.get("height_m"), hi.get("height_m")
        if uv_lo is None or uv_hi is None or h_lo is None or h_hi is None or h_hi <= h_lo:
            continue
        shear = math.hypot(uv_hi[0] - uv_lo[0], uv_hi[1] - uv_lo[1]) / ((h_hi - h_lo) * 3.28084) * 1000
        if shear < SHEAR_WATCH_KT_PER_1000FT:
            continue
        flagged[i] = flagged[i + 1] = True
        for k in (i, i + 1):
            shear_at[k] = max(shear_at[k], shear) if shear_at[k] is not None else shear

    layers = []
    for i, j in _group_consecutive(flagged):
        peak = max(s for s in shear_at[i:j + 1] if s is not None)
        layers.append({
            "rule": "turbulence", "severity": "ALERT" if peak >= SHEAR_ALERT_KT_PER_1000FT else "WATCH",
            "bottom_ft": _ft(profile[i].get("height_m")), "top_ft": _ft(profile[j].get("height_m")),
            "detail": "model sounding wind shear ~%.0fkt/1000ft -- low-level turbulence potential" % peak,
        })
    return layers


def icing_turbulence_for_sites(sites, now=None):
    """sites: list of (icao, lat, lon). Returns {icao: [layer dicts]} --
    empty list for a site if RRFS prslev isn't available or decode
    failed. One shared RRFS fetch+decode for every site (see
    rrfs_sounding_extract.get_rrfs_soundings_batch) rather than one per
    site, since the current-conditions read covers a whole MEF build's
    primary + satellites at once."""
    empty = {icao: [] for icao, _, _ in sites}
    if not sites:
        return empty
    date, cycle = _latest_available_rrfs_cycle(now=now, fhr=0)
    if not date or not cycle:
        return empty
    try:
        profiles = get_rrfs_soundings_batch([(lat, lon) for _, lat, lon in sites], date, cycle, 0)
    except Exception:
        return empty
    result = {}
    for (icao, _, _), profile in zip(sites, profiles):
        result[icao] = (_icing_layers(profile) + _turbulence_layers(profile)) if profile else []
    return result
