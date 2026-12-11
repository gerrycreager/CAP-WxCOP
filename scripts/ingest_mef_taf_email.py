#!/usr/bin/env python3
"""
ingest_mef_taf_email.py -- AFAM ad hoc mission TAF email ingest for CAP WxCOP
==============================================================================
Polls cap.wxcop.mef@gmail.com (a separate mailbox from
ingest_afwx_email.py's capwxcop.alerts@gmail.com, which stays dedicated to
the KBAK/KDTO 15th OWS / 26th OWS feed -- that address is now on file with
them, so it isn't being repurposed) for TAF emails covering ad hoc AFAM
mission airfields that aren't part of a fixed cluster/preset.

Unlike ingest_afwx_email.py, there is no fixed [airfields] allowlist here --
an ad hoc AFAM mission can be at any field, so any station_id found in a
TAF header is accepted as long as it's a real station in
observations.airports (same safety net manual_taf.py's web form already
relies on: rejects typos/unknown codes, not restricted to a pre-registered
list). No WWA/cadet-notification handling -- that's cadet_sites-specific
and not relevant to this mailbox's purpose.

Trusted senders: AF Weather units directly (afweather.mil / af.mil) or CAP
staff forwarding a TAF they received (capnhq.gov).

Feeds observations.taf directly, so mef_engine.py's TAF lookup (own
station_id, checked first, ahead of RRFS-synthetic) and the Manual TAF
Entry "recent" list both pick these up automatically -- Manual TAF Entry
remains the fallback for anything that doesn't arrive by email.

Runs every 60 seconds via cron:
  * * * * * /var/www/cap_winds_app/venv/bin/python3 \
      /var/www/cap_winds_app/scripts/ingest_mef_taf_email.py \
      >> /var/log/cap_wxcop/mef_taf_email.log 2>&1
"""

import email
import email.header
import imaplib
import logging
import re
import sys
from datetime import datetime, timezone

import psycopg2

# -- Configuration -------------------------------------------------------------
IMAP_CONF   = '/etc/cap_wxcop_mef_imap.conf'
DB_HOST     = '192.168.0.60'
DB_NAME     = 'avwx_data'
DB_USER     = 'avwx_user'
DB_PASS     = 'avwx_pass'
AFWX_SENDER = 'afweather.mil'   # primary trusted domain
CAP_SENDER  = 'capnhq.gov'      # allow forwarded TAFs from CAP staff
AFWX_MIL    = 'af.mil'

# -- Logging -------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    datefmt='%Y-%m-%dT%H:%M:%SZ',
)
log = logging.getLogger('ingest_mef_taf')

# -- Regex patterns (same grammar as ingest_afwx_email.py -- genuine ICAO TAF
# text doesn't differ by sender) ------------------------------------------------
RE_TAF_START = re.compile(r'^TAF\s+([A-Z0-9]{3,4})\s+', re.IGNORECASE | re.MULTILINE)
RE_TAF_HEADER = re.compile(
    r'TAF\s+(?:AMD\s+|COR\s+)?([A-Z0-9]{3,4})\s+(\d{6}Z)\s+(\d{4})/(\d{4})',
    re.IGNORECASE
)
STOP_PATTERNS = re.compile(
    r'^(V/R|--|From:|_{10,}|Sent:|To:|Cc:|Subject:|Phone:|Email:)',
    re.IGNORECASE
)


# -- Email helpers (identical to ingest_afwx_email.py) --------------------------
def decode_header(raw):
    parts = email.header.decode_header(raw)
    decoded = []
    for part, enc in parts:
        if isinstance(part, bytes):
            decoded.append(part.decode(enc or 'utf-8', errors='replace'))
        else:
            decoded.append(part)
    return ' '.join(decoded)


def get_body(msg):
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == 'text/plain':
                charset = part.get_content_charset() or 'utf-8'
                return part.get_payload(decode=True).decode(charset, errors='replace')
    else:
        charset = msg.get_content_charset() or 'utf-8'
        return msg.get_payload(decode=True).decode(charset, errors='replace')
    return ''


def is_trusted_sender(from_hdr):
    from_lower = from_hdr.lower()
    return AFWX_SENDER in from_lower or CAP_SENDER in from_lower or AFWX_MIL in from_lower


# -- TAF extraction --------------------------------------------------------------
def extract_taf(body, known_station_fn):
    """Extract a TAF block from an email body. `known_station_fn(station_id)`
    decides whether the station is real (DB lookup) -- there's no fixed
    allowlist here since an ad hoc AFAM mission can be at any field."""
    body = body.replace('\r\n', '\n').replace('\r', '\n')

    m = RE_TAF_START.search(body)
    if not m:
        return None

    station_id = m.group(1).upper()
    if not known_station_fn(station_id):
        log.debug("TAF found for unknown station %s -- skipping", station_id)
        return None

    taf_body = body[m.start():]
    lines, taf_lines = taf_body.split('\n'), []
    for line in lines:
        stripped = line.strip()
        if STOP_PATTERNS.match(stripped):
            break
        taf_lines.append(stripped)
        if stripped.endswith('='):
            break

    raw_taf = ' '.join(l for l in taf_lines if l)
    if not raw_taf or not RE_TAF_HEADER.search(raw_taf):
        return None
    return raw_taf


def parse_taf_times(raw_taf):
    m = RE_TAF_HEADER.search(raw_taf)
    if not m:
        raise ValueError("Cannot parse TAF header: " + raw_taf[:80])

    station_id = m.group(1).upper()
    issue_str, vf_str, vt_str = m.group(2), m.group(3), m.group(4)
    now = datetime.now(timezone.utc)

    issue_time = datetime(now.year, now.month, int(issue_str[0:2]), int(issue_str[2:4]), int(issue_str[4:6]))
    vf_day, vf_hour = int(vf_str[0:2]), int(vf_str[2:4])
    vt_day, vt_hour = int(vt_str[0:2]), int(vt_str[2:4])
    valid_from = datetime(now.year, now.month, vf_day, vf_hour, 0)
    valid_to = datetime(now.year, now.month, vt_day, vt_hour, 0)
    if vt_day < vf_day:
        valid_to = (valid_to.replace(year=now.year + 1, month=1) if now.month == 12
                    else valid_to.replace(month=now.month + 1))
    return station_id, issue_time, valid_from, valid_to


# -- Database ----------------------------------------------------------------------
def db_connect():
    return psycopg2.connect(host=DB_HOST, dbname=DB_NAME, user=DB_USER, password=DB_PASS)


def known_station(conn, station_id):
    cur = conn.cursor()
    cur.execute("SELECT 1 FROM observations.airports WHERE station_id = %s", (station_id,))
    row = cur.fetchone()
    cur.close()
    return row is not None


def already_processed_taf(conn, station_id, issue_time):
    cur = conn.cursor()
    cur.execute("SELECT id FROM observations.taf WHERE station_id = %s AND issue_time = %s LIMIT 1",
                (station_id, issue_time))
    row = cur.fetchone()
    cur.close()
    return row is not None


def insert_taf(conn, station_id, issue_time, valid_from, valid_to, raw_taf):
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO observations.taf (station_id, issue_time, valid_from, valid_to, raw_text, location)
        VALUES (%s, %s, %s, %s, %s, (SELECT location FROM observations.airports WHERE station_id = %s))
        ON CONFLICT (station_id, issue_time) DO UPDATE SET
            valid_from = EXCLUDED.valid_from, valid_to = EXCLUDED.valid_to,
            raw_text = EXCLUDED.raw_text, location = EXCLUDED.location
    """, (station_id, issue_time, valid_from, valid_to, raw_taf, station_id))
    conn.commit()
    cur.close()
    log.info("TAF inserted: %s issued %s valid %s/%s", station_id, issue_time, valid_from, valid_to)


# -- Main ----------------------------------------------------------------------
def main():
    import configparser
    imap_cfg = configparser.ConfigParser()
    imap_cfg.read(IMAP_CONF)
    if 'imap' not in imap_cfg:
        log.error("IMAP config not found: %s", IMAP_CONF)
        sys.exit(1)

    try:
        mail = imaplib.IMAP4_SSL(imap_cfg['imap']['host'], int(imap_cfg['imap']['port']))
        mail.login(imap_cfg['imap']['username'], imap_cfg['imap']['password'])
        mail.select('INBOX')
    except Exception as e:
        log.error("IMAP connect failed: %s", e)
        sys.exit(1)

    typ, data = mail.search(None, 'UNSEEN')
    if typ != 'OK' or not data[0]:
        log.info("poll complete: no unread messages")
        mail.logout()
        return

    msg_ids = data[0].split()
    log.info("Found %d unread message(s)", len(msg_ids))

    conn = db_connect()
    processed = 0

    for mid in msg_ids:
        try:
            typ, msg_data = mail.fetch(mid, '(RFC822)')
            if typ != 'OK':
                continue

            msg = email.message_from_bytes(msg_data[0][1])
            from_hdr = decode_header(msg.get('From', ''))
            subject = decode_header(msg.get('Subject', ''))
            body = get_body(msg)

            log.info("Processing: %s (from %s)", subject, from_hdr)

            if not is_trusted_sender(from_hdr):
                log.debug("Skipping untrusted sender: %s", from_hdr)
                mail.store(mid, '+FLAGS', '\\Seen')
                continue

            raw_taf = extract_taf(body, lambda sid: known_station(conn, sid))
            if raw_taf:
                try:
                    station_id, issue_time, valid_from, valid_to = parse_taf_times(raw_taf)
                    if already_processed_taf(conn, station_id, issue_time):
                        log.info("TAF already in DB: %s %s", station_id, issue_time)
                    else:
                        insert_taf(conn, station_id, issue_time, valid_from, valid_to, raw_taf)
                except ValueError as e:
                    log.warning("TAF parse error: %s", e)
            else:
                log.warning("Message not recognized as a TAF: %s", subject)

            mail.store(mid, '+FLAGS', '\\Seen')
            processed += 1

        except Exception as e:
            log.error("Error processing message %s: %s", mid, e)

    conn.close()
    mail.logout()
    log.info("poll complete: %d message(s) processed", processed)


if __name__ == '__main__':
    main()
