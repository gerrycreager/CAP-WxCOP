"""
terrain_elevation.py -- point ground-elevation lookups from SRTM1 (30m, 1
arc-second) data, for MEF route-of-flight AGL at fix/intersection waypoints
(airports and NAVAIDs already carry a published elevation; fixes don't).

Also the terrain/DEM infrastructure flagged in project_srtm_topography_ingest
memory for a separate collaborating app's radar beam-height-above-terrain
need -- elevation_ft() is the same general-purpose point lookup either
use needs, just exercised here per-fix rather than as a full raster.

Lazy, on-demand tile cache, NOT a bulk CONUS pre-download: r815 had only
~49GB free on / at the time this was built, and a full CONUS SRTM1 set
would be tens of GB of mostly-never-queried tiles. Each 1x1-degree .hgt
tile (~25MB uncompressed) is fetched once, on first point lookup that
needs it, from the public ESA STEP mirror of NASA's SRTMGL1 (no login
required, unlike USGS EarthExplorer/NASA Earthdata) and kept on disk
under TILE_DIR for every later lookup in that degree cell. A failed
fetch (tile doesn't exist -- open ocean, or outside SRTM1's ~60N-56S
coverage, e.g. most of Alaska) is marked with an empty .nodata file so
later lookups in that cell don't re-hit the mirror every time.
"""
import math
import os
import struct
import urllib.request
import zipfile
from pathlib import Path

TILE_DIR = Path(os.environ.get("SRTM_CACHE_DIR", "/var/www/cap_winds_app/data/srtm_cache"))
MIRROR = "https://step.esa.int/auxdata/dem/SRTMGL1/{name}.SRTMGL1.hgt.zip"
SAMPLES = 3601  # SRTM1: 3601x3601 samples per 1x1-degree tile, 1 arc-second spacing
VOID = -32768
M_TO_FT = 3.28084


def _tile_name(lat, lon):
    lat_floor, lon_floor = math.floor(lat), math.floor(lon)
    ns = "N" if lat_floor >= 0 else "S"
    ew = "E" if lon_floor >= 0 else "W"
    return "%s%02d%s%03d" % (ns, abs(lat_floor), ew, abs(lon_floor)), lat_floor, lon_floor


def _ensure_tile(name):
    """Returns the local .hgt path, or None if this cell has no SRTM1
    coverage (ocean, or outside ~60N-56S -- most of Alaska isn't covered;
    see project_srtm_topography_ingest memory)."""
    TILE_DIR.mkdir(parents=True, exist_ok=True)
    hgt_path = TILE_DIR / ("%s.hgt" % name)
    if hgt_path.exists():
        return hgt_path
    nodata_path = TILE_DIR / ("%s.nodata" % name)
    if nodata_path.exists():
        return None

    zip_path = TILE_DIR / ("%s.zip" % name)
    try:
        req = urllib.request.Request(MIRROR.format(name=name), headers={"User-Agent": "cap-wxcop-mef/1.0"})
        with urllib.request.urlopen(req, timeout=30) as resp, open(zip_path, "wb") as out:
            out.write(resp.read())
        with zipfile.ZipFile(zip_path) as zf:
            zf.extract("%s.hgt" % name, TILE_DIR)
    except Exception:
        nodata_path.touch()
        return None
    finally:
        zip_path.unlink(missing_ok=True)
    return hgt_path if hgt_path.exists() else None


def elevation_m(lat, lon):
    """Ground elevation in meters at (lat, lon), or None if outside SRTM1
    coverage or the point is a void sample."""
    name, lat_floor, lon_floor = _tile_name(lat, lon)
    hgt_path = _ensure_tile(name)
    if not hgt_path:
        return None
    row = round((1 - (lat - lat_floor)) * (SAMPLES - 1))
    col = round((lon - lon_floor) * (SAMPLES - 1))
    row = min(max(row, 0), SAMPLES - 1)
    col = min(max(col, 0), SAMPLES - 1)
    with open(hgt_path, "rb") as f:
        f.seek((row * SAMPLES + col) * 2)
        val = struct.unpack(">h", f.read(2))[0]
    return None if val == VOID else val


def elevation_ft(lat, lon):
    m = elevation_m(lat, lon)
    return None if m is None else m * M_TO_FT
