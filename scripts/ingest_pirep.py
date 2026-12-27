#!/var/www/cap_winds_app/venv/bin/python3
"""
ingest_pirep.py — CAP WxCOP PIREP Ingest
==========================================
Parses PIREP bulletin files from /LDM/text/pirep/ and ingests into
observations.pirep on data2. Built for MISSIONWATCH's icing/turbulence
threshold checks (DAFI 15-129 Attachment 2, Table A2.1 rules 2-3) --
no automated TAF/METAR source carries icing/turbulence, only pilot
reports do.

Handles the standard US domestic encoding only:
    [SSS] (UA|UUA) /OV<loc>/TM<hhmm>/FL<lvl>/TP<type>[/SK<sky>][/TA<temp>]
    [/WV<dir>/<spd>KT][/TB<turb>][/IC<icing>][/RM<remarks>]=
e.g. "LIH UA /OV LIH134026/TM 1939/FL049/TP B900/SK OVC060-TOP080/TB LGT
CHOP 049 ="

Known, deliberate gap, not an oversight: international/oceanic AIREP-style
reports (header "ARP <callsign> <lat> <lon> <time> F<level> ..." with no
/OV-style fields, seen from KWBC/CWAO/foreign WMO offices) are skipped.
CAP missions operate domestically; the /OV format is what CAP members and
FAA domestic PIREP-issuing offices (e.g. KMSC for Hawaii) actually use.

/OV location is a fix/navaid identifier, optionally with a 3-digit radial
+ 3-digit distance suffix (e.g. "LIH134026" = LIH navaid, radial 134,
26nm) -- resolved against the NASR fixes/navaids tables already loaded
for the aviation-detail layer, via PostGIS ST_Project for the
radial/distance case. A bare named fix (e.g. "AUNTI") resolves directly.
"""

import hashlib
import re
import signal
import sys
from datetime import datetime, timedelta
from pathlib import Path
import logging

import psycopg2

logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s: %(message)s',
    handlers=[
        logging.FileHandler('/var/log/pirep_ingest.log'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

DB_CONFIG = {
    'dbname': 'avwx_data',
    'user':   'avwx_user',
    'host':   '192.168.0.60'
}

# ---------------------------------------------------------------------------
# Timeout (same pattern as ingest_taf.py)
# ---------------------------------------------------------------------------
class TimeoutError(Exception):
    pass

def timeout_handler(signum, frame):
    raise TimeoutError("File parsing timed out")

# ---------------------------------------------------------------------------
# WMO bulletin header, e.g. "UAHW01 KMSC 272000"
# ---------------------------------------------------------------------------
_WMO_HEADER = re.compile(r'^[A-Z]{2}[A-Z0-9]{2}\d{2}\s+([A-Z]{4})\s+(\d{2})(\d{2})(\d{2})')
_BYTE_COUNT = re.compile(r'^\d+\s*$')

# One domestic PIREP record: optional 3-letter issuing station, UA/UUA,
# then /OV.../TM.../FL.../TP... (SK/TA/WV/TB/IC/RM all optional), to '='.
_PIREP_RECORD = re.compile(
    r'(?:[A-Z]{3}\s+)?'                 # optional issuing station (e.g. "LIH ")
    r'(UUA|UA)\s*'                      # urgent vs routine — group 1
    r'((?:/[A-Z]{2}[^/=]*)+)'           # one or more /XX<data> fields — group 2
    r'=',
    re.DOTALL
)

_FIELD = re.compile(r'/([A-Z]{2})\s*([^/]*)')

_TURB_INTENSITY = ('SEV-EXTM', 'MOD-SEV', 'LGT-MOD', 'SMTH-LGT', 'EXTM', 'SEV', 'MOD', 'LGT', 'NEG')
_TURB_TYPE = ('CAT', 'CHOP')
_ICE_INTENSITY = ('MOD-SEV', 'LGT-MOD', 'TRACE', 'SEV', 'MOD', 'LGT', 'NEG')
_ICE_TYPE = ('RIME', 'CLR', 'MXD')


def _split_intensity_type(text, intensities, types):
    """'OCNL LGT CHOP 280' -> (intensity='LGT', type='CHOP', rest='OCNL ... 280').
    Frequency qualifiers (OCNL/CONT/INTMT) and trailing altitude are kept
    in `rest` rather than modeled as separate columns -- not needed for
    the Table A2.1 threshold check, just for display."""
    tokens = text.split()
    intensity = next((t for t in tokens if t in intensities), None)
    typ = next((t for t in tokens if t in types), None)
    return intensity, typ


def parse_pirep_time(hhmm, header_year, header_month, header_day, header_hour):
    """PIREP /TM is HHMM only (no day) -- anchor to the bulletin header's
    own DDHHMM, stepping back a day if the report time is well after the
    header time (crossing a UTC day boundary between observation and
    relay), mirroring ingest_taf.py's month-rollover safety pattern."""
    try:
        hour = int(hhmm[0:2]); minute = int(hhmm[2:4])
        dt = datetime(header_year, header_month, header_day, hour, minute)
        if hour > header_hour + 6:  # observation time is "after" relay time
            dt -= timedelta(days=1)
        return dt
    except Exception as e:
        logger.debug(f"Error parsing PIREP time '{hhmm}': {e}")
        return None


def parse_pirep_file(filepath, timeout_seconds=30):
    pireps = []
    signal.signal(signal.SIGALRM, timeout_handler)
    signal.alarm(timeout_seconds)

    try:
        with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
            content = f.read()

        if len(content) > 200_000:
            logger.warning(f"Skipping very large file (>200KB): {filepath.name}")
            signal.alarm(0)
            return []

        header_year = header_month = header_day = header_hour = None
        for raw_line in content.splitlines():
            line = raw_line.strip()
            if not line or _BYTE_COUNT.match(line):
                continue
            m = _WMO_HEADER.match(line)
            if m:
                day, hour, _minute = int(m.group(2)), int(m.group(3)), int(m.group(4))
                # Reference year/month from the file's own path (file is
                # already date-stamped by pqact's FILE action), not parsed
                # from the WMO header which carries day only.
                header_day, header_hour = day, hour
                continue

        # Reference year/month from filepath: .../pirep/YYYY/MM/DD/....txt
        parts = filepath.parts
        ref_year, ref_month = int(parts[-4]), int(parts[-3])
        if header_day is None:
            header_day = int(parts[-2])
        if header_hour is None:
            header_hour = 12  # no WMO header found — assume mid-day, best effort

        for m in _PIREP_RECORD.finditer(content):
            is_urgent = m.group(1) == 'UUA'
            fields = dict(_FIELD.findall(m.group(2)))
            if 'OV' not in fields or 'TM' not in fields:
                continue  # not a usable domestic-format record

            report_time = parse_pirep_time(
                fields['TM'].strip()[:4], ref_year, ref_month, header_day, header_hour)
            if report_time is None:
                continue

            turb_intensity = turb_type = ice_intensity = ice_type = None
            if 'TB' in fields:
                turb_intensity, turb_type = _split_intensity_type(
                    fields['TB'], _TURB_INTENSITY, _TURB_TYPE)
            if 'IC' in fields:
                ice_intensity, ice_type = _split_intensity_type(
                    fields['IC'], _ICE_INTENSITY, _ICE_TYPE)

            wind_dir = wind_spd = None
            if 'WV' in fields:
                wv = re.match(r'\s*(\d{3})(\d{2,3})KT', fields['WV'])
                if wv:
                    wind_dir, wind_spd = int(wv.group(1)), int(wv.group(2))

            temp_c = None
            if 'TA' in fields:
                ta = fields['TA'].strip()
                try:
                    temp_c = -int(ta[2:]) if ta.startswith('MS') else int(ta)
                except ValueError:
                    pass

            raw_text = m.group(0)
            pireps.append({
                'report_time': report_time,
                'is_urgent': is_urgent,
                'ov_text': fields['OV'].strip()[:32],
                'flight_level': fields.get('FL', '').strip()[:8] or None,
                'aircraft_type': fields.get('TP', '').strip()[:16] or None,
                'sky_condition': fields.get('SK', '').strip()[:64] or None,
                'temp_c': temp_c,
                'wind_dir_deg': wind_dir,
                'wind_speed_kt': wind_spd,
                'turbulence_intensity': turb_intensity,
                'turbulence_type': turb_type,
                'turbulence_altitude': fields.get('TB', '').strip()[:16] or None,
                'icing_intensity': ice_intensity,
                'icing_type': ice_type,
                'icing_altitude': fields.get('IC', '').strip()[:16] or None,
                'remarks': fields.get('RM', '').strip() or None,
                'raw_text': raw_text,
                'raw_text_hash': hashlib.sha256(raw_text.encode()).hexdigest(),
            })

        if pireps:
            logger.info(f"Parsed {len(pireps)} PIREPs from {filepath.name}")
        signal.alarm(0)
        return pireps

    except TimeoutError:
        logger.error(f"TIMEOUT parsing {filepath} after {timeout_seconds}s — skipping")
        signal.alarm(0)
        return []
    except Exception as e:
        logger.error(f"Error parsing {filepath}: {e}")
        signal.alarm(0)
        return []


# ---------------------------------------------------------------------------
# /OV location resolution
# ---------------------------------------------------------------------------

_OV_RADIAL_DIST = re.compile(r'^([A-Z0-9]{3,4})(\d{3})(\d{3})$')


def resolve_ov_location(conn, ov_text):
    """Resolve an /OV field to a point. Returns None if the identifier
    isn't found in NASR fixes/navaids (expected for some private strips
    and non-US identifiers) -- the PIREP is still stored, just without a
    map position; MISSIONWATCH's area join falls back to the issuing
    office's generic area in that case."""
    ov = ov_text.strip().split()[0] if ov_text.strip() else ''
    m = _OV_RADIAL_DIST.match(ov)
    cur = conn.cursor()
    if m:
        ident, radial, distance_nm = m.group(1), int(m.group(2)), int(m.group(3))
        cur.execute("""
            SELECT ST_Project(geom::geography, %s * 1852.0, radians(%s))::geometry
            FROM nasr.navaids WHERE nav_id = %s
            UNION ALL
            SELECT ST_Project(geom::geography, %s * 1852.0, radians(%s))::geometry
            FROM nasr.fixes WHERE fix_id = %s
            LIMIT 1
        """, (distance_nm, radial, ident, distance_nm, radial, ident))
    else:
        cur.execute("""
            SELECT geom FROM nasr.navaids WHERE nav_id = %s
            UNION ALL
            SELECT geom FROM nasr.fixes WHERE fix_id = %s
            LIMIT 1
        """, (ov, ov))
    row = cur.fetchone()
    cur.close()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# Database insert
# ---------------------------------------------------------------------------

def insert_pirep(conn, pirep):
    try:
        location = resolve_ov_location(conn, pirep['ov_text'])
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO observations.pirep
                (report_time, is_urgent, ov_text, location, flight_level,
                 aircraft_type, sky_condition, temp_c, wind_dir_deg, wind_speed_kt,
                 turbulence_intensity, turbulence_type, turbulence_altitude,
                 icing_intensity, icing_type, icing_altitude, remarks,
                 raw_text, raw_text_hash, source)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, 'FAA_RELAY')
            ON CONFLICT (raw_text_hash) DO NOTHING
        """, (
            pirep['report_time'], pirep['is_urgent'], pirep['ov_text'], location,
            pirep['flight_level'], pirep['aircraft_type'], pirep['sky_condition'],
            pirep['temp_c'], pirep['wind_dir_deg'], pirep['wind_speed_kt'],
            pirep['turbulence_intensity'], pirep['turbulence_type'], pirep['turbulence_altitude'],
            pirep['icing_intensity'], pirep['icing_type'], pirep['icing_altitude'],
            pirep['remarks'], pirep['raw_text'], pirep['raw_text_hash'],
        ))
        cur.close()
        return True
    except Exception as e:
        logger.error(f"Error inserting PIREP: {e}")
        conn.rollback()
        return False


# ---------------------------------------------------------------------------
# Directory ingest
# ---------------------------------------------------------------------------

def ingest_pirep_directory(directory, conn):
    pirep_count = file_count = error_count = 0
    for filepath in sorted(Path(directory).glob('*.txt')):
        file_count += 1
        for pirep in parse_pirep_file(filepath):
            if insert_pirep(conn, pirep):
                pirep_count += 1
            else:
                error_count += 1
    logger.info(f"Directory {directory}: {file_count} files processed, "
                f"{pirep_count} PIREPs ingested, {error_count} errors")
    return pirep_count


def ingest_recent_pireps(hours=24):
    base_dir = Path('/LDM/text/pirep')
    now = datetime.utcnow()
    dates_to_process = []
    for i in range(int(hours / 24) + 2):
        d = base_dir / (now - timedelta(days=i)).strftime('%Y/%m/%d')
        if d.exists():
            dates_to_process.append(d)

    logger.info(f"Processing {len(dates_to_process)} date directories")
    conn = psycopg2.connect(**DB_CONFIG)
    conn.autocommit = True
    total = 0
    for d in dates_to_process:
        logger.info(f"Processing: {d}")
        total += ingest_pirep_directory(d, conn)
    conn.close()
    logger.info(f"Total ingested: {total} PIREPs")
    return total


def cleanup_old_pireps(hours=6):
    """PIREPs are short-lived situational data (unlike TAF/METAR's own
    7-day retention) -- MISSIONWATCH only cares about recent reports
    for an in-progress mission."""
    try:
        conn = psycopg2.connect(**DB_CONFIG)
        cur = conn.cursor()
        cutoff = datetime.utcnow() - timedelta(hours=hours)
        cur.execute("DELETE FROM observations.pirep WHERE report_time < %s", (cutoff,))
        deleted = cur.rowcount
        conn.commit(); cur.close(); conn.close()
        logger.info(f"Deleted {deleted} old PIREPs (>{hours}h)")
        return deleted
    except Exception as e:
        logger.error(f"Error cleaning up old PIREPs: {e}")
        return 0


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description='PIREP Ingest')
    ap.add_argument('--recent', type=int, default=90,
                    help='Lookback in minutes (default 90)')
    args = ap.parse_args()

    hours = args.recent / 60.0

    logger.info('=' * 70)
    logger.info('PIREP Ingest Starting')
    logger.info('=' * 70)

    count = ingest_recent_pireps(hours=hours)
    cleanup_old_pireps(hours=6)

    logger.info('=' * 70)
    logger.info(f'PIREP Ingest Complete — {count} PIREPs processed')
    logger.info('=' * 70)
