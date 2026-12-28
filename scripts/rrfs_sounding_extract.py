#!/var/www/cap_winds_app/venv/bin/python3
"""
rrfs_sounding_extract.py — on-demand RRFS forecast sounding extraction.
RRFS-side counterpart to hrrr_sounding_extract.py, used as the default
sounding source per the HRRR->RRFS migration (Gerry's deadline: all HRRR
usage replaced by 2026-10-16 -- see memory: project_noaaport_sbn_href_retirement,
and /root/.claude/plans/rosy-wobbling-music.md for the full migration plan).
soundings_api.py keeps hrrr_sounding_extract.py available as an explicit
`?source=hrrr` fallback -- see that file/plan for why.

Same profile shape, same fetch-and-cache-per-cycle design, same byte-range
.idx technique as hrrr_sounding_extract.py -- extract_profile() needed ZERO
changes from the HRRR version (confirmed 2026-09-20 against a real pull):
same cfgrib variable names (gh/t/dpt/u/v, isobaricInhPa coord) work
unchanged for RRFS's prslev product.

Source: NOMADS operational feed:
  https://nomads.ncep.noaa.gov/pub/data/nccf/com/rrfs/prod/rrfs.YYYYMMDD/CC/
    rrfs.tCCz.prslev.3km.fFFF.conus.grib2  (+ .idx)
UPDATED 2026-11-25: RRFS/REFS went operational on NOAAPort 2026-10-14 (see
memory: project_noaaport_sbn_href_retirement) and NOMADS has now retired the
`para` tree entirely -- every path under it 403s (confirmed: GFS's `prod`
tree and RRFS's new `prod` tree both 200, old RRFS `para` tree 403 even for
a bare directory listing, so this was a path removal, not a rate-limit or
transient block). Moved SOURCE_BASE from `para` to `prod` below. The file
naming under `prod` is unchanged for the `conus`/3km domain this module
uses (`prod` also now carries `hi`/`pr`/`ak`/`na` domain variants at other
resolutions, not used here).
UPDATED 2026-12-11: that S3/NODD bucket now exists -- noaa-rrfs-ops-pds
(us-east-1, public, no AWS account needed), confirmed via a real bucket
listing + byte-range GET to have identical key layout and byte-identical
.idx format to NOMADS. SOURCES below tries it first, NOMADS as fallback.

Confirmed field mapping: prslev has HGT/TMP/DPT/UGRD/VGRD at 25mb steps,
exactly 37 levels in the 100-1000mb scope this feature cares about -- same
level count as HRRR's wrfprs curated subset.

KNOWN, real, unresolved latency cost (2026-09-20 measurement, KBAK point,
cache-hit i.e. zero network involved): decode-only time was 207.1s vs
HRRR's ~35-45s baseline -- ~5x slower, worse than the ~2.35x file-size
ratio (292MB curated subset vs HRRR's 124.6MB) alone would predict, so
there's real per-message/dataset-construction overhead beyond raw data
volume. This is inherent to RRFS's GRIB2 structure, not fixable by a
faster transport -- a cold request (NOMADS fetch + decode) can realistically
take 3-5+ minutes. The async job-queue design in soundings_api.py already
absorbs this with no timeout risk; just don't be surprised by the wait.

NOTE: NOMADS's Akamai edge sends a malformed Content-Length header that
breaks curl's HTTP/2 parsing (had to use --http1.1 for manual curl checks).
Confirmed NOT an issue for this module's actual `requests`-based fetches --
requests negotiates HTTP/1.1 by default (unlike curl, which prefers
HTTP/2), and the real end-to-end test here worked with no special handling.
"""
import os
import time
import logging
import threading
from datetime import datetime, timezone, timedelta
from pathlib import Path

import requests

log = logging.getLogger('rrfs_sounding_extract')

# See module docstring -- S3 first (avoids NOMADS's rate-limit exposure),
# NOMADS fallback since the bucket's retention is only confirmed back to
# 2026-08-12 and this is NOAA's first operational year for it.
SOURCES = [
    'https://noaa-rrfs-ops-pds.s3.amazonaws.com',
    'https://nomads.ncep.noaa.gov/pub/data/nccf/com/rrfs/prod',
]
# NOT /tmp -- see rrfs_wind_fetch.py's CACHE_DIR comment: apache2.service's
# PrivateTmp=yes means a cron-run priming script and the live Flask app
# see two different directories under the same literal '/tmp/...' path.
# /var/cache is outside that namespacing, shared for real between
# prime_rrfs_cache.py (cron) and soundings_api.py (wsgi).
CACHE_DIR = Path('/var/cache/wxcop/rrfs_soundings')
CACHE_RETENTION_HOURS = 48

WANTED_VARS = {'HGT', 'TMP', 'DPT', 'UGRD', 'VGRD'}
MIN_MB, MAX_MB = 100, 1000


def _cycle_has_prslev(date, cycle, fhr):
    """Cheap readiness probe: does this cycle's requested prslev .idx exist
    on any entry in SOURCES? Same technique as rrfs_wind_fetch.py's
    _cycle_has_f000()."""
    key = f'rrfs.{date}/{cycle}/rrfs.t{cycle}z.prslev.3km.f{fhr:03d}.conus.grib2.idx'
    for base in SOURCES:
        url = f'{base}/{key}'
        try:
            r = requests.head(url, timeout=10)
            if r.status_code == 404:
                r = requests.get(url, timeout=10, stream=True)  # NOMADS's HEAD isn't always reliable for .idx
                r.close()
            if r.status_code == 200:
                return True
        except requests.RequestException:
            continue
    return False


def _latest_available_rrfs_cycle(now=None, fhr=0, max_lookback_hours=12):
    """Mirrors soundings_api.py's _latest_available_hrrr_cycle(), but --
    UPDATED 2026-12-05 -- actually probes NOMADS instead of guessing from a
    fixed lag margin. Live check that day found prslev is NOT posted every
    hourly cycle the way 2dfld is: of cycles 00-05z, only 00z and 03z had a
    conus prslev f000 file; 01z/02z/04z/05z 404'd even though those cycles
    had clearly run (their other products were posting fine). A fixed
    "now minus 2h" guess landed on a dead cycle and reported RRFS as
    unavailable even though a perfectly good cycle existed 2-3h earlier.
    Steps backward hour-by-hour checking real NOMADS availability, same
    pattern as rrfs_wind_fetch.py's find_ready_cycle() (which solved this
    exact problem for 2dfld back in September). Returns (None, None) if
    nothing in the lookback window is ready -- callers must treat that as
    a real "not available" case, not fall through with cycle=None."""
    now = now or datetime.now(timezone.utc)
    lag = timedelta(hours=2)

    if fhr <= 18:
        cursor = (now - lag).replace(minute=0, second=0, microsecond=0)
        oldest = now - timedelta(hours=max_lookback_hours)
        while cursor >= oldest:
            date, cyc = cursor.strftime('%Y%m%d'), cursor.strftime('%H')
            if _cycle_has_prslev(date, cyc, fhr):
                return date, cyc
            log.warning(f'RRFS prslev {date} {cyc}z f{fhr:02d} not ready, trying previous hour')
            cursor -= timedelta(hours=1)
        return None, None

    # fhr > 18: only the four synoptic cycles extend that far, so step
    # backward in 6h synoptic increments instead of hourly.
    candidate = now - lag
    synoptic_hours = [0, 6, 12, 18]
    eligible = [h for h in synoptic_hours if h <= candidate.hour]
    if eligible:
        cursor = candidate.replace(hour=max(eligible), minute=0, second=0, microsecond=0)
    else:
        cursor = (candidate - timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)
    oldest = now - timedelta(hours=max_lookback_hours + 18)
    while cursor >= oldest:
        date, cyc = cursor.strftime('%Y%m%d'), cursor.strftime('%H')
        if _cycle_has_prslev(date, cyc, fhr):
            return date, cyc
        log.warning(f'RRFS prslev {date} {cyc}z f{fhr:02d} not ready, trying previous synoptic cycle')
        cursor -= timedelta(hours=6)
    return None, None


_fetch_locks = {}
_fetch_locks_guard = threading.Lock()


def _lock_for(date, cycle, fhr):
    key = (date, cycle, fhr)
    with _fetch_locks_guard:
        lock = _fetch_locks.get(key)
        if lock is None:
            lock = threading.Lock()
            _fetch_locks[key] = lock
        return lock


def _parse_idx(idx_text):
    """Skips any line that isn't well-formed numeric .idx content, rather
    than raising -- same defensive parse as rrfs_wind_fetch.py's
    _parse_idx() (a source can return HTTP 200 with a non-.idx error body,
    now a real possibility with two sources instead of one)."""
    entries = []
    for line in idx_text.strip().splitlines():
        parts = line.split(':')
        if len(parts) < 5:
            continue
        try:
            msgnum, offset = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        var, level = parts[3], parts[4]
        entries.append((msgnum, offset, var, level))
    return entries


def _level_mb(level_str):
    if not level_str.endswith(' mb'):
        return None
    try:
        return int(level_str.split()[0])
    except ValueError:
        return None


def _cache_path(date, cycle, fhr):
    return CACHE_DIR / date / f'{cycle}z' / f'rrfs.t{cycle}z.prslev.3km.f{fhr:03d}.subset.grib2'


def _fetch_idx(session, base, key):
    """Returns parsed .idx entries from this one source, or None if this
    source doesn't have the file (404) or errored -- caller moves on to
    the next entry in SOURCES. Same pattern as rrfs_wind_fetch.py's
    _fetch_idx()."""
    idx_url = f'{base}/{key}.idx'
    try:
        r = session.get(idx_url, timeout=20)
        if r.status_code == 404:
            return None
        r.raise_for_status()
    except requests.RequestException as exc:
        log.warning('idx fetch failed on %s: %s', base, exc)
        return None
    return _parse_idx(r.text) or None


def fetch_and_cache(date, cycle, fhr):
    """Same fetch-and-cache-per-cycle design as hrrr_sounding_extract.py's
    fetch_and_cache(), pointed at RRFS's prslev product. Tries each entry
    in SOURCES in order (S3 first, NOMADS fallback) and sticks with
    whichever one actually has the .idx for the rest of this fetch.
    Returns the local path, or None if not posted anywhere."""
    out_path = _cache_path(date, cycle, fhr)
    if out_path.exists():
        return out_path

    with _lock_for(date, cycle, fhr):
        if out_path.exists():
            return out_path

        key = f'rrfs.{date}/{cycle}/rrfs.t{cycle}z.prslev.3km.f{fhr:03d}.conus.grib2'

        with requests.Session() as session:
            source_base, entries = None, None
            for base in SOURCES:
                parsed = _fetch_idx(session, base, key)
                if parsed:
                    source_base, entries = base, parsed
                    break

            if source_base is None:
                log.warning('RRFS prslev not posted yet on any source: %s', key)
                return None

            grib_url = f'{source_base}/{key}'
            head = session.head(grib_url, timeout=20)
            head.raise_for_status()
            total_size = int(head.headers['Content-Length'])

            entries.sort(key=lambda e: e[1])
            wanted = []
            for i, (msgnum, offset, var, level) in enumerate(entries):
                mb = _level_mb(level)
                if var in WANTED_VARS and mb is not None and MIN_MB <= mb <= MAX_MB:
                    end = entries[i + 1][1] - 1 if i + 1 < len(entries) else total_size - 1
                    wanted.append((offset, end))

            if not wanted:
                return None

            out_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = out_path.with_suffix('.tmp')
            with open(tmp_path, 'wb') as out:
                for start, end in wanted:
                    resp = session.get(grib_url, headers={'Range': f'bytes={start}-{end}'}, timeout=30)
                    if resp.status_code not in (200, 206):
                        tmp_path.unlink(missing_ok=True)
                        raise RuntimeError(f'range fetch failed: HTTP {resp.status_code} ({source_base})')
                    out.write(resp.content)
            tmp_path.rename(out_path)
        log.info('Cached %s from %s (%d fields, %d bytes)', out_path, source_base, len(wanted), out_path.stat().st_size)
        return out_path


def prune_cache(now=None):
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=CACHE_RETENTION_HOURS)
    if not CACHE_DIR.is_dir():
        return
    for f in CACHE_DIR.glob('*/*/*.grib2'):
        try:
            if datetime.fromtimestamp(f.stat().st_mtime, tz=timezone.utc) < cutoff:
                f.unlink()
                # extract_profile()/prime_index() persist a cfgrib .idx
                # alongside the grib -- drop it too or it orphans forever.
                Path(_indexpath_for(f)).unlink(missing_ok=True)
        except OSError:
            pass


def _nearest_index(lats, lons, target_lat, target_lon):
    import numpy as np
    dist2 = (lats - target_lat) ** 2 + (lons - target_lon) ** 2
    return np.unravel_index(np.argmin(dist2), dist2.shape)


def _indexpath_for(grib_path):
    return str(grib_path) + '.idx'


def prime_index(grib_path):
    """Builds and persists extract_profile()'s cfgrib .idx sidecar without
    paying its full value-decode cost -- meant to be called by
    prime_rrfs_cache.py right after fetch_and_cache() so the FIRST real
    user request against a freshly-primed cycle also gets the warm-index
    path, not just the second one. Measured 2026-12-06: building just the
    index (no .values access) took ~10.6s on a 278MB prslev file, vs
    ~30-45s for a full point decode -- a lot cheaper to spend in the
    hourly cron than on a user's first click. Safe to call even if
    extract_profile() races it on a real request: cfgrib's atomic
    exclusive-create index write means whichever gets there first wins,
    the other just reads the result (see extract_profile()'s comment)."""
    import cfgrib
    datasets = cfgrib.open_datasets(str(grib_path), backend_kwargs={'indexpath': _indexpath_for(grib_path)})
    for ds in datasets:
        try:
            ds.close()
        except Exception:
            pass


def extract_profiles_batch(grib_path, points):
    """Same decode logic as extract_profile() below, but opens/decodes the
    GRIB dataset ONCE and pulls every point in `points` (a list of
    (lat, lon) pairs) from that single decode. The expensive part of a
    profile extraction is the dataset open/decode, not the per-point
    nearest-index lookup -- added for mef_icing_turb.py's multi-site
    current-conditions read (MEF primary + several satellites, same
    cached F000 file), which would otherwise pay the full decode cost
    once per site instead of once per build. Returns a list of profiles
    (same shape as extract_profile()'s return), one per point, same
    order -- an entry is None if nothing decodable was found for that
    point."""
    import cfgrib
    import numpy as np

    # See extract_profile()'s comment on why indexpath is persisted
    # alongside the cached GRIB rather than rebuilt per call.
    indexpath = _indexpath_for(grib_path)
    datasets = cfgrib.open_datasets(str(grib_path), backend_kwargs={'indexpath': indexpath})
    try:
        by_level_list = [{} for _ in points]
        idxs = None
        for ds in datasets:
            if 'isobaricInhPa' not in ds.coords:
                continue
            levels = np.atleast_1d(ds.isobaricInhPa.values)
            is_multi = np.ndim(ds.isobaricInhPa.values) > 0
            lats = ds.latitude.values
            lons = np.where(ds.longitude.values > 180, ds.longitude.values - 360, ds.longitude.values)
            if idxs is None:
                idxs = [_nearest_index(lats, lons, lat, lon) for lat, lon in points]
            for i, lv in enumerate(levels):
                mb = int(round(float(lv)))
                for var_name, key in (('gh', 'height_m'), ('t', 'temp_c'), ('dpt', 'dewpoint_c'),
                                       ('u', '_u'), ('v', '_v')):
                    if var_name not in ds.data_vars:
                        continue
                    arr = ds[var_name].values
                    vals = arr[i] if is_multi else arr
                    for p, idx in enumerate(idxs):
                        by_level_list[p].setdefault(mb, {})[key] = float(vals[idx])

        profiles = []
        for by_level in by_level_list:
            if not by_level:
                profiles.append(None)
                continue
            profile = []
            for mb in sorted(by_level.keys(), reverse=True):
                lv = by_level[mb]
                temp_c = lv.get('temp_c')
                if temp_c is not None and temp_c > 100:
                    temp_c -= 273.15
                dewpoint_c = lv.get('dewpoint_c')
                if dewpoint_c is not None and dewpoint_c > 100:
                    dewpoint_c -= 273.15
                u, v = lv.get('_u'), lv.get('_v')
                wind_dir = wind_speed = None
                if u is not None and v is not None:
                    wind_dir = round((np.degrees(np.arctan2(-u, -v)) + 360) % 360)
                    wind_speed = round(np.hypot(u, v) * 1.94384)
                profile.append({
                    'pressure_mb': mb,
                    'height_m': lv.get('height_m'),
                    'temp_c': round(temp_c, 1) if temp_c is not None else None,
                    'dewpoint_c': round(dewpoint_c, 1) if dewpoint_c is not None else None,
                    'wind_dir_deg': wind_dir,
                    'wind_speed_kt': wind_speed,
                })
            profiles.append(profile)
        return profiles
    finally:
        for ds in datasets:
            try:
                ds.close()
            except Exception:
                pass


def extract_profile(grib_path, lat, lon):
    """Same decode logic as hrrr_sounding_extract.py's extract_profile() --
    same profile shape, same cfgrib short-name assumptions (gh/t/dpt/u/v).
    Confirmed 2026-09-20 against a real RRFS pull: needed zero changes from
    the HRRR version. Note the source file's decode is genuinely slower
    (~5x HRRR's baseline, see module docstring) -- not a bug in this
    function, a real cost of RRFS's GRIB2 structure.

    Persists cfgrib's message index alongside the cached GRIB instead of
    rebuilding it from scratch (a full per-message eccodes key scan) on
    every call -- measured 2026-12-06: a cold decode of a 278MB cached
    prslev file took 29.7s either way, but a SECOND decode of the SAME
    cached file (a different lat/lon, same cycle/fhr -- the common case,
    since F000 is cron-primed hourly and many users request it) dropped
    to 17.0s reusing the index vs 45.3s rebuilding it from scratch with
    indexpath=''. cfgrib writes the index via an atomic exclusive-create
    (see FileIndex.from_indexpath_or_filestream) and falls back to a
    fresh in-memory build if two requests race to create it, so this is
    safe under concurrent decodes of a freshly-cached file. Verified
    output is byte-identical to the indexpath='' path. prime_index()
    above builds this same sidecar proactively from the priming cron.

    A thin single-point wrapper around extract_profiles_batch() -- kept
    as its own function since it's the existing single-site entry point
    (get_rrfs_sounding(), used by Soundings)."""
    return extract_profiles_batch(grib_path, [(lat, lon)])[0]


def get_rrfs_sounding(lat, lon, date, cycle, fhr):
    """Top-level entry point, same shape as hrrr_sounding_extract.py's
    get_hrrr_sounding() -- default sounding source per the HRRR->RRFS
    migration."""
    grib_path = fetch_and_cache(date, cycle, int(fhr))
    if grib_path is None:
        return None
    prune_cache()
    return extract_profile(grib_path, lat, lon)


def get_rrfs_soundings_batch(points, date, cycle, fhr):
    """Batch counterpart to get_rrfs_sounding() -- one fetch_and_cache()
    and one extract_profiles_batch() decode shared across every point,
    instead of a full redundant decode per point. `points` is a list of
    (lat, lon) pairs; returns a list of profiles in the same order
    (mef_icing_turb.py's multi-site current-conditions read is the first
    caller -- a MEF build's primary + several satellites, all at the
    same forecast hour)."""
    grib_path = fetch_and_cache(date, cycle, int(fhr))
    if grib_path is None:
        return [None] * len(points)
    prune_cache()
    return extract_profiles_batch(grib_path, points)


if __name__ == '__main__':
    import argparse
    import json
    ap = argparse.ArgumentParser(description='Extract an on-demand RRFS sounding')
    ap.add_argument('--lat', type=float, required=True)
    ap.add_argument('--lon', type=float, required=True)
    ap.add_argument('--date', type=str, required=True, help='YYYYMMDD')
    ap.add_argument('--cycle', type=str, required=True, help='HH (00/06/12/18)')
    ap.add_argument('--fhr', type=int, default=0)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO)
    t0 = time.time()
    profile = get_rrfs_sounding(args.lat, args.lon, args.date, args.cycle, args.fhr)
    t1 = time.time()
    print(f'--- took {t1-t0:.1f}s ---', flush=True)
    print(json.dumps(profile, indent=2))
