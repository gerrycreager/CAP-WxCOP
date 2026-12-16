#!/usr/bin/env python3
"""
mrms_cache_updater.py — Rolling 3-hour grib2 cache for MapServer MRMS WMS.

Runs every 2 minutes via systemd timer. Reads from NFS-mounted LDM archive
on data1 (/LDM/radar/mrms/YYYY/MM/DD/{subdir}/), gunzips all CONUS files
from the last 3 hours into /var/www/mapserver/cache/{product}/ and maintains
a {product}_current.grib2 symlink to the most recent file.

File naming: {product}_{YYYYMMDD-HHMMSS}.grib2
  e.g. composite_20260406-200438.grib2

CONUS identification:
  Composite : extent check — origin lon < 0 (Western Hemisphere)
  AzShear   : extent check — origin lon < 0 (Western Hemisphere)
  MESH      : extent check — origin lon < 0 (Western Hemisphere)

Author: CAP WxCOP
"""

import os
import re
import sys
import glob
import gzip
import shutil
import sqlite3
import logging
import tempfile
import datetime
import subprocess
import multiprocessing
from pathlib import Path
from osgeo import gdal

gdal.UseExceptions()

# ── Config ────────────────────────────────────────────────────────────────────
LDM_BASE    = Path('/LDM/radar/mrms')
CACHE_DIR   = Path('/var/www/mapserver/cache')
LOG_FILE    = '/var/log/mrms_cache_updater.log'
RETAIN_HOURS = 36       # rolling window to keep -- incident documentation needs 24-36h
MAX_DAYS_BACK = 2       # how many days back to search
TIF_CHILD_TIMEOUT = 60  # seconds -- composite's 7000x3500 grid, generous margin
MAPCACHE_DIMS_DB = Path('/var/cache/mapcache/dims.sqlite')

# ── MapCache tile prewarm ────────────────────────────────────────────────────
# Without this, the first browser to request a brand-new frame's tiles pays
# the full cold-render cost (mapserv subprocess spawn per metatile) -- and
# since the UI auto-advances to "LIVE" on every new frame, that's effectively
# every viewer, every ~2 minutes. Seed the tiles ourselves right after a new
# frame lands so they're already warm by the time anyone looks.
MAPCACHE_SEED_BIN    = '/usr/bin/mapcache_seed'
MAPCACHE_CONFIG      = '/etc/mapcache.xml'
# '3,6' covers the default CONUS view (z5) +/- one zoom step.
#
# Tried extending to z8 on 2026-12-16 (z8 matches the native-resolution
# ceiling already established for this same ~1km MRMS grid by the
# mrms_tile_renderer.py composite fix, commit 3244ae0, max_zoom_conus) --
# first for all three CONUS products uniformly, then (after that stretched
# the sequential update loop from a steady ~2min to 5+ min) for 'composite'
# alone. Even composite-only still blew the loop out to 5+ min. PRODUCTS is
# a single for-loop with no cross-product parallelism, so any slower seed
# call delays every product after it; r815 is known I/O-bound, not
# CPU-bound (see project_mrms_composite_render_r815_attempt), which likely
# explains why even one product's deeper seed call compounded this badly.
# Reverted to '3,6' for everyone -- a real cadence regression outweighs the
# benefit of pre-warming a couple of extra zoom levels. Don't re-attempt
# this without first either (a) moving seeding off the main update loop
# (e.g. a separate process/thread per product) or (b) addressing r815's
# I/O bottleneck.
MAPCACHE_SEED_ZOOM   = '3,6'
MAPCACHE_SEED_THREADS = '4'
MAPCACHE_SEED_TIMEOUT = 60     # seconds -- must not block the next 2-min cycle
# EPSG:3857 extents matching each product's mapfile EXTENT (lon/lat), converted
# with pyproj -- mapcache_seed needs the grid's native SRS, not lon/lat.
MAPCACHE_SEED_EXTENTS = {
    # 'lightning' deliberately excluded: PRODUCTS has an entry and
    # mrms_wms_api.py has a mapfile for it, but /etc/mapcache.xml has no
    # matching <tileset> -- it's not actually wired into any page's UI
    # (confirmed: no data-source="mrms" button references it). Seeding a
    # tileset that doesn't exist just fails every cycle; add it back here
    # if/when it's ever actually exposed.
    'composite':        (-14471533.8, 2273030.9, -6679169.4, 7361866.1),
    'azshear_low':       (-14471533.8, 2273030.9, -6679169.4, 7361866.1),
    'mesh':              (-14471533.8, 2273030.9, -6679169.4, 7361866.1),
    'composite_alaska':  (-19480910.9, 6446275.8, -14360214.3, 11753184.6),
    'composite_hawaii':  (-18033757.5, 1920825.0, -17143201.6, 2692598.2),
    'composite_carib':   (-9462156.7, 893463.8, -6679169.4, 2511525.2),
    'composite_guam':    (15473409.2, 1006021.1, 16475284.6, 2511525.2),
}

PRODUCTS = {
    # ── CONUS products ────────────────────────────────────────────────────────
    'composite': {
        'subdir'  : 'Composite',
        'glob'    : 'MRMS_MergedReflectivityQComposite_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': None,
        'conus'   : 'extent',
    },
    'azshear_low': {
        'subdir'  : 'AzShear',
        'glob'    : 'MRMS_MergedAzShear_0-2kmAGL_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': None,
        'conus'   : 'extent',
    },
    'mesh': {
        'subdir'  : 'Severe',
        'glob'    : 'MRMS_MESH_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': None,
        'conus'   : 'extent',
    },
    'lightning': {
        'subdir'  : 'Lightning',
        'glob'    : 'MRMS_LightningProbabilityNext60minGrid_scale_1_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': None,
        'conus'   : 'extent',
    },
    # ── OCONUS composite sectors ─────────────────────────────────────────────
    # Filed by data2 pqact_mrms_oconus.conf into sector subdirectories
    # No size/extent filter needed — each sector directory is sector-specific
    'composite_alaska': {
        'subdir'  : 'Composite/ALASKA',
        'glob'    : 'MRMS_MergedReflectivityQComposite_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': 50_000,    # AK composite ~234KB compressed
        'conus'   : 'size',
    },
    'composite_hawaii': {
        'subdir'  : 'Composite/HAWAII',
        'glob'    : 'MRMS_MergedReflectivityQComposite_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': 10_000,    # HI composite ~63KB compressed
        'conus'   : 'size',
    },
    'composite_carib': {
        'subdir'  : 'Composite/CARIB',
        'glob'    : 'MRMS_MergedReflectivityQComposite_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': 10_000,    # CARIB composite ~23KB compressed
        'conus'   : 'size',
    },
    'composite_guam': {
        'subdir'  : 'Composite/GUAM',
        'glob'    : 'MRMS_MergedReflectivityQComposite_00.50_*.grib2.gz',
        'ts_re'   : r'(\d{8}-\d{6})\.grib2\.gz$',
        'min_size': 10_000,    # GUAM composite ~424KB compressed
        'conus'   : 'size',
    },
}

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    filename=LOG_FILE,
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%SZ',
)
log = logging.getLogger('mrms_cache')


def date_dirs():
    # UTC, not local date -- the raw product filenames/paths are UTC-dated
    # (both the NOAAPort product timestamps and data2 pqact's %Y/%m/%d
    # substitution). Server-local date (MDT, UTC-6) used to be used here,
    # which meant every day from 00:00-06:00 UTC (18:00-00:00 MDT) the
    # freshly-arriving day's directory didn't exist yet as far as this
    # function was concerned -- a recurring ~6h blind window for every
    # MRMS product, CONUS and OCONUS alike.
    today = datetime.datetime.now(datetime.UTC).date()
    for i in range(MAX_DAYS_BACK + 1):
        yield LDM_BASE / (today - datetime.timedelta(days=i)).strftime('%Y/%m/%d')


def parse_timestamp(fname: str, ts_re: str) -> datetime.datetime | None:
    m = re.search(ts_re, fname)
    if not m:
        return None
    try:
        return datetime.datetime.strptime(m.group(1), '%Y%m%d-%H%M%S')
    except ValueError:
        return None


def is_conus_extent(gz_path: Path) -> bool:
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix='.grib2', delete=False) as tmp:
            tmp_path = tmp.name
            with gzip.open(gz_path, 'rb') as gz:
                shutil.copyfileobj(gz, tmp)
        ds = gdal.Open(tmp_path)
        if ds is None:
            return False
        origin_lon = ds.GetGeoTransform()[0]
        ds = None
        return origin_lon < 0
    except Exception as e:
        log.warning(f'extent check failed {gz_path.name}: {e}')
        return False
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except Exception:
                pass


def collect_source_files(cfg: dict, cutoff: datetime.datetime) -> list[tuple[datetime.datetime, Path]]:
    """
    Return list of (timestamp, path) for all CONUS files newer than cutoff,
    sorted oldest-first.
    """
    results = []
    seen_ts = set()

    for day_dir in date_dirs():
        subdir = day_dir / cfg['subdir']
        if not subdir.is_dir():
            continue
        for f in subdir.glob(cfg['glob']):
            ts = parse_timestamp(f.name, cfg['ts_re'])
            if ts is None or ts < cutoff:
                continue
            if ts in seen_ts:
                continue
            # CONUS filter
            if cfg['conus'] == 'size':
                if f.stat().st_size < cfg['min_size']:
                    continue
            # extent check deferred — done during gunzip to avoid double-read
            results.append((ts, f))
            seen_ts.add(ts)

    results.sort(key=lambda x: x[0])
    return results


def gunzip_atomic(src: Path, dest: Path) -> bool:
    tmp = dest.with_suffix('.tmp')
    try:
        with gzip.open(src, 'rb') as gz_in, open(tmp, 'wb') as f_out:
            shutil.copyfileobj(gz_in, f_out)
        tmp.replace(dest)
        # Preserve source mtime
        mt = src.stat().st_mtime
        os.utime(dest, (mt, mt))
        return True
    except Exception as e:
        log.error(f'gunzip_atomic {src.name}: {e}')
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass
        return False


def verify_conus_extent(path: Path) -> bool:
    """Check already-gunzipped file for CONUS extent."""
    try:
        ds = gdal.Open(str(path))
        if ds is None:
            return False
        origin_lon = ds.GetGeoTransform()[0]
        ds = None
        return origin_lon < 0
    except Exception:
        return False


def _tif_worker(grib2_path: str, tif_path: str, result_path: str):
    """
    Runs in an isolated subprocess -- see translate_to_tiled_tif() docstring
    for why. Writes 'OK' or an error message to result_path so the parent
    can tell success from a crash without relying on exit code alone (a
    GDAL-level segfault gives no useful message).
    """
    try:
        from osgeo import gdal as _gdal
        _gdal.UseExceptions()

        grib2_path = Path(grib2_path)
        tif_path = Path(tif_path)
        tmp = tif_path.with_suffix('.tmp.tif')

        src_ds = _gdal.Open(str(grib2_path))
        if src_ds is None:
            raise RuntimeError('gdal.Open returned None')
        is_float = _gdal.GetDataTypeName(src_ds.GetRasterBand(1).DataType).startswith('Float')
        src_ds = None
        predictor = 3 if is_float else 2

        ds = _gdal.Translate(
            str(tmp), str(grib2_path),
            format='GTiff',
            creationOptions=[
                'TILED=YES', 'BLOCKXSIZE=256', 'BLOCKYSIZE=256',
                'COMPRESS=DEFLATE', f'PREDICTOR={predictor}',
            ],
        )
        if ds is None:
            raise RuntimeError('gdal.Translate returned None')
        ds = None
        ds = _gdal.Open(str(tmp), _gdal.GA_Update)
        ds.BuildOverviews('NEAREST', [2, 4, 8, 16])
        ds = None
        tmp.replace(tif_path)
        mt = grib2_path.stat().st_mtime
        os.utime(tif_path, (mt, mt))

        with open(result_path, 'w') as f:
            f.write('OK')
    except Exception as e:
        try:
            Path(tif_path).with_suffix('.tmp.tif').unlink(missing_ok=True)
        except Exception:
            pass
        with open(result_path, 'w') as f:
            f.write(f'ERROR: {e}')


def translate_to_tiled_tif(grib2_path: Path, tif_path: Path) -> bool:
    """
    Convert a gunzipped grib2 into an internally-tiled GeoTIFF with
    embedded overviews. GRIB2's compression doesn't support efficient
    windowed reads -- MapServer was decoding the full multi-million-pixel
    grid on every single WMS tile request (measured ~3-10s for one 256x256
    tile on composite's 7000x3500 grid). A tiled GeoTIFF fixes that at the
    source; MapCache fixes the "don't re-render the same tile twice" half.

    Pixel values are copied verbatim (no rescaling) so existing mapfile
    CLASS/EXPRESSION thresholds keep working unchanged. NEAREST resampling
    for overviews -- this is classified/thresholded data (dBZ, mm, s^-1),
    not photographic imagery, so averaging across class/no-data boundaries
    would invent physically meaningless values.

    DEFLATE's PREDICTOR must match the source data type: 2 (horizontal
    differencing) for integer types, 3 (floating point predictor) for
    float types. Using the wrong one is a real, if intermittent, libtiff
    corruption bug -- confirmed in production: PREDICTOR=2 against
    composite's Float64 grids produced garbage on ~1 in 200 frames
    (ZIPDecode/TIFFReadEncodedTile errors on read-back, and one outright
    "Maximum TIFF file size exceeded" from a pathological expansion).

    The actual Translate/BuildOverviews calls run in a subprocess, not
    in-process. GDAL's Python bindings were observed accumulating corrupted
    internal state across many sequential Translate/BuildOverviews calls in
    one long-running process -- a file that failed during a real backfill
    run converted cleanly moments later in isolation. Same class of bug
    already fixed this way in satellite_cache_updater.py's convert_one().
    """
    result_path = str(tif_path) + '.result'
    proc = multiprocessing.Process(
        target=_tif_worker, args=(str(grib2_path), str(tif_path), result_path)
    )
    proc.start()
    proc.join(timeout=TIF_CHILD_TIMEOUT)

    if proc.is_alive():
        proc.terminate()
        proc.join(5)
        Path(result_path).unlink(missing_ok=True)
        log.error(f'translate_to_tiled_tif {grib2_path.name}: timed out after {TIF_CHILD_TIMEOUT}s')
        return False

    if not Path(result_path).exists():
        log.error(f'translate_to_tiled_tif {grib2_path.name}: child crashed (exitcode={proc.exitcode})')
        return False

    msg = Path(result_path).read_text()
    Path(result_path).unlink(missing_ok=True)
    if msg == 'OK':
        return True
    log.error(f'translate_to_tiled_tif {grib2_path.name}: {msg}')
    return False


def sync_mapcache_dims(product: str, tif_files: list[Path]):
    """
    Keep MapCache's sqlite dimension table (dims.sqlite, tileset=product)
    in sync with what's actually on disk. Without this, historical WMS
    requests (dim_ts=...) would validate against a snapshot frozen at
    whenever the table was last populated, rejecting every new frame as
    soon as the cache-updater ages the old ones out.
    """
    if not MAPCACHE_DIMS_DB.exists():
        return
    ts_re = re.compile(r'_(\d{8}-\d{6})\.tif$')
    current_ts = {'current'}
    for f in tif_files:
        m = ts_re.search(f.name)
        if m:
            current_ts.add(m.group(1))
    try:
        conn = sqlite3.connect(str(MAPCACHE_DIMS_DB), timeout=5)
        placeholders = ','.join('?' * len(current_ts))
        conn.execute(
            f'DELETE FROM frames WHERE tileset = ? AND ts NOT IN ({placeholders})',
            [product, *current_ts]
        )
        conn.executemany(
            'INSERT OR IGNORE INTO frames (tileset, ts) VALUES (?, ?)',
            [(product, ts) for ts in current_ts]
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning(f'{product}: mapcache dims sync failed: {e}')


def prewarm_mapcache(product: str, ts_str: str):
    """
    Seed MapCache's disk tile cache for the frame that just landed, so the
    first real viewer doesn't pay the cold-render cost. Best-effort: logs
    and moves on on any failure, never raises -- this must not interrupt
    the main cache-update cycle.
    """
    extent = MAPCACHE_SEED_EXTENTS.get(product)
    if extent is None:
        return
    try:
        result = subprocess.run(
            [MAPCACHE_SEED_BIN, '-c', MAPCACHE_CONFIG, '-t', product,
             '-g', 'GoogleMapsCompatible',
             '-e', ','.join(str(v) for v in extent),
             '-z', MAPCACHE_SEED_ZOOM,
             '-D', f'ts={ts_str}',
             '-n', MAPCACHE_SEED_THREADS, '-b'],
            capture_output=True, text=True, timeout=MAPCACHE_SEED_TIMEOUT,
        )
        if result.returncode != 0:
            log.warning(f'{product}: mapcache_seed exited {result.returncode}: '
                        f'{result.stderr.strip()[-300:]}')
        else:
            log.info(f'{product}: prewarmed mapcache tiles for {ts_str}')
    except Exception as e:
        log.warning(f'{product}: mapcache prewarm failed: {e}')


def update_product(product: str, cfg: dict, cutoff: datetime.datetime):
    prod_dir = CACHE_DIR / product
    prod_dir.mkdir(parents=True, exist_ok=True)

    # ── Collect source files newer than cutoff ────────────────────────────────
    sources = collect_source_files(cfg, cutoff)
    if not sources:
        log.warning(f'{product}: no source files found since {cutoff:%Y%m%d-%H%M%S}')
        return

    # ── Gunzip any files not yet in cache, then convert to tiled GeoTIFF ──────
    added, tif_added = 0, 0
    for ts, src in sources:
        ts_str = ts.strftime('%Y%m%d-%H%M%S')
        dest = prod_dir / f'{product}_{ts_str}.grib2'
        tif_dest = prod_dir / f'{product}_{ts_str}.tif'
        if not dest.exists():
            if not gunzip_atomic(src, dest):
                continue
            # For MESH, verify extent after gunzip
            if cfg['conus'] == 'extent':
                if not verify_conus_extent(dest):
                    log.debug(f'{product}: {dest.name} is not CONUS, removing')
                    dest.unlink(missing_ok=True)
                    continue
            added += 1
        # grib2 is the archival copy (kept for incident-documentation
        # fidelity); the tif is what MapServer actually serves from
        if dest.exists() and not tif_dest.exists():
            if translate_to_tiled_tif(dest, tif_dest):
                tif_added += 1

    if added:
        log.info(f'{product}: added {added} new frames')
    if tif_added:
        log.info(f'{product}: converted {tif_added} frames to tiled GeoTIFF')

    # ── Update _current symlinks to most recent file ──────────────────────────
    cached = sorted(prod_dir.glob(f'{product}_*.grib2'))
    if not cached:
        log.warning(f'{product}: cache empty after update')
        return

    latest = cached[-1]
    latest_tif_ts = None
    for ext, cache_glob in (('grib2', prod_dir.glob(f'{product}_*.grib2')),
                             ('tif',   prod_dir.glob(f'{product}_*.tif'))):
        matching = sorted(cache_glob)
        if not matching:
            continue
        latest_ext = matching[-1]
        if ext == 'tif':
            m = re.search(r'(\d{8}-\d{6})\.tif$', latest_ext.name)
            if m:
                latest_tif_ts = m.group(1)
        current_link = CACHE_DIR / f'{product}_current.{ext}'
        tmp_link = current_link.with_suffix('.tmp_link')
        try:
            tmp_link.symlink_to(latest_ext)
            tmp_link.replace(current_link)
        except Exception as e:
            log.error(f'{product}: {ext} symlink update failed: {e}')
            try:
                tmp_link.unlink(missing_ok=True)
            except Exception:
                pass

    # ── Prune files older than cutoff ─────────────────────────────────────────
    pruned = 0
    for pattern, suffix_re in ((f'{product}_*.grib2', r'(\d{8}-\d{6})\.grib2$'),
                                (f'{product}_*.tif',   r'(\d{8}-\d{6})\.tif$')):
        for f in prod_dir.glob(pattern):
            ts = parse_timestamp(f.name, suffix_re)
            if ts and ts < cutoff:
                try:
                    f.unlink()
                    pruned += 1
                except Exception as e:
                    log.warning(f'prune failed {f.name}: {e}')
    if pruned:
        log.info(f'{product}: pruned {pruned} expired frames')

    sync_mapcache_dims(product, list(prod_dir.glob(f'{product}_*.tif')))

    if tif_added and latest_tif_ts:
        prewarm_mapcache(product, latest_tif_ts)

    # Report cache state
    remaining = len(list(prod_dir.glob(f'{product}_*.grib2')))
    log.info(f'{product}: cache has {remaining} frames, latest={latest.name}')


def main():
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=RETAIN_HOURS)

    for product, cfg in PRODUCTS.items():
        try:
            update_product(product, cfg, cutoff)
        except Exception as e:
            log.error(f'{product}: unhandled exception: {e}', exc_info=True)


if __name__ == '__main__':
    main()
