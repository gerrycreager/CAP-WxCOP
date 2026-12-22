#!/usr/bin/env python3
"""
ingest_codsus_fronts.py — WPC coded surface bulletin ingest for CAP WxCOP
===========================================================================
Parses NCEP/WPC's high-resolution coded surface bulletin (WMO header
ASUS02 KWBC, AWIPS ID CODSUS) and loads front/trough lines + high/low
pressure-center points into PostGIS. Decode reference:
https://www.wpc.ncep.noaa.gov/html/read_coded_bull_hr.shtml

AWIPS ID CODSUS is shared by TWO WMO headers at different resolutions:
  ASUS01 KWBC - whole-degree positions (2-digit lat, 2-or-3-digit lon)
  ASUS02 KWBC - this script: 0.1 deg positions, fixed 7-digit tokens
                (3-digit lat in tenths N, 4-digit lon in tenths W, no
                delimiter) -- chosen over ASUS01 for finer spatial detail.
Both bulletins' bodies contain the literal string "CODSUS", so a pqact
rule (or this script, run standalone) MUST match on the WMO header line,
not the AWIPS ID, or it would ambiguously catch both resolutions.

Live sample confirms the hi-res product carries NO intensity token
(WK/MDT/STG) on front lines, unlike the whole-degree ASUS01 page's
documented format -- intensity is parsed defensively (in case WPC ever
adds it back) but is expected to be NULL for every row today.

Two modes:
  1. pqact PIPE: reads product from stdin
     IDS|DDPLUS ^ASUS02 KWBC
         PIPE -strip -close /var/www/cap_winds_app/venv/bin/python3 \
              /var/www/cap_winds_app/scripts/ingest_codsus_fronts.py

  2. Single file: --file PATH (for testing/backfill)
     python3 ingest_codsus_fronts.py --file /LDM/text/sfc_analysis/2026/12/22/CODSUS-20261222-1500.txt

Coordinate decode (hi-res only):
  HIGHS/LOWS: <pressure_mb> <7-digit coord> pairs, e.g.
      HIGHS 1026 4190757  ->  1026mb high at 41.9N 75.7W
  Fronts/troughs: <label> [intensity] <7-digit coord> <7-digit coord> ...
      WARM 4440931 4400895 ...  ->  warm front 44.4N 93.1W -> 44.0N 89.5W -> ...
  A 7-digit token is ddd+dddd: first 3 digits = lat in tenths N (0-900),
  last 4 digits = lon in tenths W (0-1800). No sign/hemisphere letters --
  product is CONUS/adjacent-waters only, always N/W.

Schema: observations.sfc_analysis_bulletins (one row per issuance, history
kept -- NOT truncate+insert, unlike the ArcGIS-sourced wpc_fronts table)
plus observations.sfc_analysis_fronts / sfc_analysis_pressure_centers,
each with a nullable refined_geom column reserved for a later METAR-based
refinement pass (never overwrites the raw decoded geom).
"""

import argparse
import logging
import re
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, '/var/www/cap_winds_app')
from db_config import get_connection

# ── Logging ──────────────────────────────────────────────────────────────────
# PIPE-invoked by pqact -- stderr alone goes nowhere persistent, so log to a
# durable file too. "Done: ..." line at the end of every invocation is the
# "the pipe is alive" heartbeat, matching ingest_wwa_vtec.py's convention.
LOG_FILE = Path('/var/log/cap_wxcop/codsus_ingest.log')
_handlers = [logging.StreamHandler()]
if LOG_FILE.parent.exists():
    _handlers.append(logging.FileHandler(LOG_FILE))
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%SZ',
    handlers=_handlers,
)
log = logging.getLogger('ingest_codsus_fronts')

# ── Regex ────────────────────────────────────────────────────────────────────
RE_WMO   = re.compile(r'([A-Z]{4}\d{2})\s+([A-Z]{4})\s+(\d{6})', re.MULTILINE)
RE_VALID = re.compile(r'VALID\s+(\d{2})(\d{2})(\d{2})Z')
RE_LABEL = re.compile(r'\b(HIGHS|LOWS|WARM|COLD|STNRY|OCFNT|TROF)\b')

INTENSITY_MAP = {'WK': 'weak', 'MDT': 'moderate', 'STG': 'strong'}
FEATURE_TYPE_MAP = {
    'COLD': 'cold', 'WARM': 'warm', 'STNRY': 'stationary',
    'OCFNT': 'occluded', 'TROF': 'trough',
}
PRESSURE_LABELS = {'HIGHS': 'high', 'LOWS': 'low'}


# ── Time helpers ─────────────────────────────────────────────────────────────
def parse_wmo_time(ddhhmm, ref):
    """Parse DDHHMM -> UTC datetime near ref. Same convention as
    ingest_wwa_vtec.py's parse_wmo_time."""
    try:
        dy = int(ddhhmm[0:2])
        hr = int(ddhhmm[2:4])
        mn = int(ddhhmm[4:6])
        dt = ref.replace(day=dy, hour=hr, minute=mn, second=0, microsecond=0)
        if dt > ref + timedelta(days=15):
            mo = ref.month - 1 or 12
            yr = ref.year if ref.month > 1 else ref.year - 1
            dt = dt.replace(year=yr, month=mo)
        return dt
    except (ValueError, IndexError):
        return ref


def parse_valid_time(text, ref):
    """Parse 'VALID MMDDHHZ' -> UTC datetime near ref, or None if absent.
    Handles month/year rollover in either direction since a delayed/
    corrected bulletin could in principle straddle a year boundary."""
    m = RE_VALID.search(text)
    if not m:
        return None
    mo, dy, hr = (int(g) for g in m.groups())
    try:
        dt = ref.replace(month=mo, day=dy, hour=hr, minute=0, second=0, microsecond=0)
    except ValueError:
        return None
    if dt > ref + timedelta(days=15):
        dt = dt.replace(year=ref.year - 1)
    elif dt < ref - timedelta(days=350):
        dt = dt.replace(year=ref.year + 1)
    return dt


# ── Product deduplication ───────────────────────────────────────────────────
def deduplicate(text):
    """LDM sometimes writes the product twice; truncate at second WMO header.
    Same approach as ingest_wwa_vtec.py's deduplicate()."""
    m = list(re.finditer(r'\n[A-Z]{4}\d{2} [A-Z]{4} \d{6}', text))
    if len(m) >= 2:
        return text[:m[1].start()]
    return text


# ── Coordinate decode ────────────────────────────────────────────────────────
def decode_latlon(token):
    """Decode a 7-digit hi-res CODSUS coordinate token: ddd = lat in tenths
    N, dddd = lon in tenths W. Returns (lon, lat) in decimal degrees (lon
    negative-west, matching GeoJSON/WKT X,Y order), or None if malformed
    or out of range."""
    if len(token) != 7 or not token.isdigit():
        return None
    lat = int(token[:3]) / 10.0
    lon = int(token[3:]) / 10.0
    if lat > 90.0 or lon > 180.0:
        log.warning('Out-of-range coordinate token %r (lat=%.1f lon=%.1f) -- skipping',
                     token, lat, lon)
        return None
    return (-lon, lat)


# ── Block parsing ────────────────────────────────────────────────────────────
def split_blocks(body):
    """Split the bulletin body into (label, [tokens]) blocks. Labels
    (HIGHS/LOWS/WARM/COLD/STNRY/OCFNT/TROF) can repeat (e.g. multiple
    separate COLD fronts in one bulletin) -- each occurrence is its own
    block, not merged."""
    matches = list(RE_LABEL.finditer(body))
    blocks = []
    for i, m in enumerate(matches):
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(body)
        blocks.append((m.group(1), body[start:end].split()))
    return blocks


def parse_pressure_block(tokens):
    """HIGHS/LOWS block: <pressure_mb> <coord> pairs. Returns list of
    (pressure_mb, (lon, lat))."""
    if len(tokens) % 2:
        log.warning('Odd token count in pressure block, dropping last token: %r', tokens[-1])
        tokens = tokens[:-1]
    centers = []
    for i in range(0, len(tokens), 2):
        try:
            pressure = int(tokens[i])
        except ValueError:
            log.warning('Non-numeric pressure token %r -- skipping pair', tokens[i])
            continue
        coord = decode_latlon(tokens[i + 1])
        if coord:
            centers.append((pressure, coord))
    return centers


def parse_front_block(tokens):
    """Front/trough block: optional intensity token (WK/MDT/STG -- not
    seen in live hi-res bulletins, but handled defensively), then a chain
    of coordinate tokens. Returns (intensity_or_None, [(lon, lat), ...])."""
    intensity = None
    if tokens and tokens[0] in INTENSITY_MAP:
        intensity = INTENSITY_MAP[tokens[0]]
        tokens = tokens[1:]
    coords = [c for c in (decode_latlon(t) for t in tokens) if c]
    return intensity, coords


# ── Database schema ──────────────────────────────────────────────────────────
CREATE_BULLETINS_SQL = """
    CREATE TABLE IF NOT EXISTS observations.sfc_analysis_bulletins (
        id          SERIAL PRIMARY KEY,
        valid_time  TIMESTAMPTZ NOT NULL,
        wmo_header  VARCHAR(32),
        raw_text    TEXT,
        received_at TIMESTAMPTZ DEFAULT NOW(),
        UNIQUE (valid_time)
    )
"""
CREATE_FRONTS_SQL = """
    CREATE TABLE IF NOT EXISTS observations.sfc_analysis_fronts (
        id           SERIAL PRIMARY KEY,
        bulletin_id  INTEGER NOT NULL REFERENCES observations.sfc_analysis_bulletins(id) ON DELETE CASCADE,
        feature_type VARCHAR(12) NOT NULL,
        raw_label    VARCHAR(10) NOT NULL,
        intensity    VARCHAR(10),
        vertex_count SMALLINT,
        geom         GEOMETRY(LINESTRING, 4326) NOT NULL,
        refined_geom GEOMETRY(LINESTRING, 4326),
        inserted_at  TIMESTAMPTZ DEFAULT NOW()
    )
"""
CREATE_PCENTERS_SQL = """
    CREATE TABLE IF NOT EXISTS observations.sfc_analysis_pressure_centers (
        id           SERIAL PRIMARY KEY,
        bulletin_id  INTEGER NOT NULL REFERENCES observations.sfc_analysis_bulletins(id) ON DELETE CASCADE,
        center_type  VARCHAR(4) NOT NULL,
        pressure_mb  SMALLINT NOT NULL,
        geom         GEOMETRY(POINT, 4326) NOT NULL,
        refined_geom GEOMETRY(POINT, 4326),
        inserted_at  TIMESTAMPTZ DEFAULT NOW()
    )
"""
CREATE_INDEX_SQL = [
    "CREATE INDEX IF NOT EXISTS idx_sfc_analysis_fronts_geom     ON observations.sfc_analysis_fronts USING GIST (geom)",
    "CREATE INDEX IF NOT EXISTS idx_sfc_analysis_fronts_bulletin ON observations.sfc_analysis_fronts (bulletin_id)",
    "CREATE INDEX IF NOT EXISTS idx_sfc_analysis_pc_geom         ON observations.sfc_analysis_pressure_centers USING GIST (geom)",
    "CREATE INDEX IF NOT EXISTS idx_sfc_analysis_pc_bulletin     ON observations.sfc_analysis_pressure_centers (bulletin_id)",
]


def ensure_schema(cur):
    cur.execute(CREATE_BULLETINS_SQL)
    cur.execute(CREATE_FRONTS_SQL)
    cur.execute(CREATE_PCENTERS_SQL)
    for stmt in CREATE_INDEX_SQL:
        cur.execute(stmt)


# ── Database writes ──────────────────────────────────────────────────────────
def upsert_bulletin(cur, valid_time, wmo_header, raw_text):
    """Insert or, on a same-valid_time redelivery/correction, refresh the
    bulletin row. Returns its id."""
    cur.execute("""
        INSERT INTO observations.sfc_analysis_bulletins (valid_time, wmo_header, raw_text)
        VALUES (%s, %s, %s)
        ON CONFLICT (valid_time) DO UPDATE SET
            wmo_header = EXCLUDED.wmo_header,
            raw_text   = EXCLUDED.raw_text,
            received_at = NOW()
        RETURNING id
    """, (valid_time, wmo_header, raw_text))
    return cur.fetchone()[0]


def replace_fronts(cur, bulletin_id, front_rows):
    """Delete+reinsert this bulletin's front rows, so a redelivery/
    correction with the same valid_time cleanly replaces prior geometry
    rather than appending duplicates."""
    cur.execute("DELETE FROM observations.sfc_analysis_fronts WHERE bulletin_id = %s", (bulletin_id,))
    for row in front_rows:
        pts = ', '.join(f'{lon:.4f} {lat:.4f}' for lon, lat in row['coords'])
        cur.execute(f"""
            INSERT INTO observations.sfc_analysis_fronts
                (bulletin_id, feature_type, raw_label, intensity, vertex_count, geom)
            VALUES (%s, %s, %s, %s, %s, ST_SetSRID(ST_GeomFromText('LINESTRING({pts})'), 4326))
        """, (bulletin_id, row['feature_type'], row['raw_label'],
              row['intensity'], len(row['coords'])))


def replace_pressure_centers(cur, bulletin_id, center_rows):
    cur.execute("DELETE FROM observations.sfc_analysis_pressure_centers WHERE bulletin_id = %s", (bulletin_id,))
    for row in center_rows:
        lon, lat = row['coord']
        cur.execute("""
            INSERT INTO observations.sfc_analysis_pressure_centers
                (bulletin_id, center_type, pressure_mb, geom)
            VALUES (%s, %s, %s, ST_SetSRID(ST_MakePoint(%s, %s), 4326))
        """, (bulletin_id, row['center_type'], row['pressure_mb'], lon, lat))


# ── Core processor ───────────────────────────────────────────────────────────
def process(text, dry_run=False, debug=False):
    """Parse one CODSUS (ASUS02 KWBC) product; return (front_count, pressure_center_count),
    or None if the product couldn't be processed at all."""
    text = deduplicate(text)

    wmo_m = RE_WMO.search(text)
    if not wmo_m:
        log.warning('No WMO header found -- skipping')
        return None
    wmo_class, office, ddhhmm = wmo_m.groups()
    if wmo_class != 'ASUS02' or office != 'KWBC':
        log.error('Expected ASUS02 KWBC (0.1 deg CODSUS), got %s %s -- refusing to '
                  'parse as hi-res (would silently fail: whole-degree ASUS01 uses a '
                  'different 4/5-digit coordinate grouping, not this script\'s 7-digit decode)',
                  wmo_class, office)
        return None
    wmo_header = f'{wmo_class} {office} {ddhhmm}'

    now = datetime.now(timezone.utc)
    valid_time = parse_valid_time(text, now)
    if valid_time is None:
        log.warning('No VALID line found -- falling back to WMO header time')
        valid_time = parse_wmo_time(ddhhmm, now)
    valid_time = valid_time.replace(tzinfo=timezone.utc)

    body = text[RE_VALID.search(text).end():] if RE_VALID.search(text) else text
    body = body.split('$$')[0]
    blocks = split_blocks(body)

    front_rows = []
    center_rows = []
    for label, tokens in blocks:
        if label in PRESSURE_LABELS:
            for pressure, coord in parse_pressure_block(tokens):
                center_rows.append({
                    'center_type': PRESSURE_LABELS[label],
                    'pressure_mb': pressure,
                    'coord': coord,
                })
        else:
            intensity, coords = parse_front_block(tokens)
            if len(coords) < 2:
                log.warning('%s block has <2 valid vertices -- skipping', label)
                continue
            front_rows.append({
                'feature_type': FEATURE_TYPE_MAP[label],
                'raw_label': label,
                'intensity': intensity,
                'coords': coords,
            })

    if not front_rows and not center_rows:
        log.warning('No features parsed from product valid %s -- nothing to write', valid_time)
        return (0, 0)

    if dry_run:
        log.info('[DRY RUN] valid=%s wmo=%s -- would write %d fronts, %d pressure centers',
                  valid_time, wmo_header, len(front_rows), len(center_rows))
        if debug:
            for row in front_rows:
                log.debug('  %s (%s) intensity=%s vertices=%d',
                          row['raw_label'], row['feature_type'], row['intensity'], len(row['coords']))
            for row in center_rows:
                log.debug('  %s %dmb at %s', row['center_type'], row['pressure_mb'], row['coord'])
        return (len(front_rows), len(center_rows))

    conn = get_connection()
    try:
        cur = conn.cursor()
        ensure_schema(cur)
        bulletin_id = upsert_bulletin(cur, valid_time, wmo_header, text[:8000])
        replace_fronts(cur, bulletin_id, front_rows)
        replace_pressure_centers(cur, bulletin_id, center_rows)
        conn.commit()
        log.info('Committed bulletin id=%d valid=%s: %d fronts, %d pressure centers',
                  bulletin_id, valid_time, len(front_rows), len(center_rows))
        return (len(front_rows), len(center_rows))
    except Exception as e:
        conn.rollback()
        log.error('DB write failed for bulletin valid %s: %s', valid_time, e)
        return None
    finally:
        conn.close()


# ── Main ─────────────────────────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description='CAP WxCOP CODSUS (ASUS02 KWBC, 0.1 deg) ingest')
    ap.add_argument('--file',    metavar='PATH', help='Process single file')
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--debug',   action='store_true')
    args = ap.parse_args()

    if args.debug:
        log.setLevel(logging.DEBUG)

    if args.file:
        try:
            with open(args.file, errors='replace') as f:
                text = f.read()
        except OSError as e:
            log.error('Cannot read %s: %s', args.file, e)
            sys.exit(1)
    else:
        text = sys.stdin.read()

    if not text.strip():
        log.warning('Empty input')
        sys.exit(0)

    result = process(text, dry_run=args.dry_run, debug=args.debug)
    if result is None:
        log.info('Done: 0 op(s) (processing failed or skipped)')
        sys.exit(1)
    n_fronts, n_centers = result
    log.info('Done: %d front(s), %d pressure center(s)', n_fronts, n_centers)


if __name__ == '__main__':
    main()
