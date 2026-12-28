"""
mef_api.py -- Mission Execution Forecast (MEF) builder page + API.

Rewritten 2026-12-02: the first pass (compact single-table view, reusing
observations.airport_wx_impacts directly) didn't match the USAF Training
Squadron MEF format Gerry actually wants (per the real RPP MEF sample PDF)
and had no real per-field TAF text. Gerry's own laptop MEF prototype
(found this session in ~gerry/CAP/Weather/WxCOP/MEF/Laptop_Code/,
rpp_mef.py, dated 2026-11-28) already implements exactly that format --
deterministic TAF/METAR-text parsing against a CAPR 70-10 criteria
profile, no model grid feeds the release logic directly. This module is
now a thin Flask layer over the ported engine (scripts/mef_engine.py) and
the preset config (scripts/mef_clusters.py); all the report-building logic
lives there, not here.

Supports two entry paths into the same mef_engine.build_mission():
  - Presets (RPP/KBAK, RPP/KDTO, NESA/MAS) -- scripts/mef_clusters.py.
  - MISSION (real-world) -- a fully independent manual entry form: primary
    field, satellite list, window, with no AvTrack dependency (Gerry
    confirmed 2026-12-02).

Routes:
  GET  /mef                        Page
  GET  /api/mef/presets            List configured presets
  GET  /api/mef/preset/<key>       Build MEF for a preset (HTML fragment)
  POST /api/mef/mission            Build MEF for an ad hoc mission
  GET  /api/mef/mission/<id>       Reload a saved no-legs ad hoc mission by
                                    Mission Number (shares observations.
                                    missionwatch_missions with MISSIONWATCH)
  GET  /api/mef/pdf                PDF (preset or ad hoc, via query params)
  POST /api/mef/email-request      On-demand single-send emailed snapshot
"""

import io
import json
import logging
import os
import re
import subprocess
import sys
from datetime import datetime, timezone

from flask import Blueprint, jsonify, request, render_template, send_file

sys.path.insert(0, '/var/www/cap_winds_app')
from auth import login_required_json
from scripts.mef_clusters import PRESETS, get_preset, preset_list
from scripts import mef_engine
from scripts import ground_team_mef
from scripts.missionwatch_engine import save_mission as _mw_save_mission, load_mission as _mw_load_mission
from incident_archive import _parse_mgrs_or_usng  # same MGRS/USNG grid parser the Incident Archive page uses

log = logging.getLogger(__name__)
mef_api = Blueprint('mef_api', __name__)

# Deliberately rejects a leading '-' (msmtp would parse it as a CLI flag,
# e.g. "--host=attacker.example.com@x") as well as anything with no real
# local-part/domain shape -- '@' in to_email was not enough on its own.
EMAIL_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._%+-]*@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$')

# Separate, www-data-readable msmtp config -- deliberately NOT /etc/msmtprc,
# whose ACL excludes www-data on purpose (only gerry/ldm can read it; see
# mef_cluster_outlook.py's own comment on this same restriction). Gerry
# provides this file; if it's missing, email-request fails with a clear
# error rather than falling back to the restricted system config.
MSMTP_CONFIG = '/etc/msmtprc-wxcop'
MSMTP_ACCOUNT = 'wxcop'
MSMTP_FROM = 'capwxcop.alerts@gmail.com'  # update if the account uses a different From


def _mission_from_request(args):
    """args is any mapping (request.args or a JSON body dict). 'preset'
    present -> preset mission; otherwise 'primary' -> ad hoc MISSION,
    with 'satellites' accepted either as a list (JSON body) or a
    comma-separated string (query string, e.g. a GET PDF link)."""
    key = args.get('preset')
    if key:
        preset = get_preset(key)
        if not preset:
            raise ValueError(f'Unknown preset {key!r}')
        # The interactive page now requires a real mission number (even for
        # RPP/NESA) and sends it as mission_id -- prefer that over the bare
        # preset key so load_prior()'s archive comparison and the PDF/email
        # filename are keyed by the real-world mission, not just "whichever
        # training cluster this is." Falls back to the preset key when
        # mission_id isn't given, since ArcGIS Enterprise's GeoJSON layer
        # URLs (api_build_preset_geojson) hit this same path without one and
        # must keep working unchanged.
        mission_id = (args.get('mission_id') or '').strip() or key
        mission = mef_engine.build_mission(
            preset['primary'], preset['satellites'], mission_id=mission_id, mission_name=preset['label'],
            header=preset.get('header', 'Civil Air Patrol'), criteria_name=preset.get('criteria', 'capr7010_afam'),
            window_start=preset.get('window_start', '1300'), window_end=preset.get('window_end', '2200'),
            syllabus=preset.get('syllabus', ''), program_constraint=preset.get('program_constraint', ''))
        return mission

    primary = (args.get('primary') or '').strip().upper()
    if not primary:
        raise ValueError('Either preset or primary field is required')
    raw_sats = args.get('satellites') or []
    satellites = (raw_sats if isinstance(raw_sats, list) else raw_sats.split(','))
    satellites = [s.strip().upper() for s in satellites if s.strip()]

    # Route of flight: home -> ordered legs -> back to home. A real object
    # in a JSON POST body, or a JSON string in a GET query string (PDF
    # export) -- either way it supersedes the flat satellites list once
    # parsed (see build_mission()). "icao" may be an airport, NAVAID, or
    # fix/intersection identifier (mef_engine.resolve_waypoint() sorts out
    # which). ete_min/return_ete_min are optional -- when omitted,
    # mef_engine computes them from great-circle distance and airspeed_kt
    # instead of requiring a hand-computed ETE.
    def _int_or_none(v):
        try:
            return int(v) if v not in (None, '') else None
        except (TypeError, ValueError):
            return None

    route = args.get('route')
    if isinstance(route, str) and route.strip():
        try:
            route = json.loads(route)
        except ValueError:
            route = None
    if route:
        legs = [{'icao': (l.get('icao') or '').strip().upper(),
                 'ete_min': _int_or_none(l.get('ete_min')),
                 'onstation_min': int(l.get('onstation_min') or 0),
                 'altitude_ft': _int_or_none(l.get('altitude_ft')),
                 'altitude_ref': (l.get('altitude_ref') or 'MSL').strip().upper(),
                 'airspeed_kt': _int_or_none(l.get('airspeed_kt'))}
                for l in (route.get('legs') or []) if (l.get('icao') or '').strip()]
        route = {'legs': legs, 'return_ete_min': _int_or_none(route.get('return_ete_min')),
                 'return_airspeed_kt': _int_or_none(route.get('return_airspeed_kt'))} if legs else None

    mission_id = (args.get('mission_id') or '').strip()

    # Ad hoc MISSION defaults to the IFR-capable corporate (non-AFAM) profile,
    # not the AFAM VFR-only gate the RPP/NESA presets use -- confirmed this
    # matters: a real-world test mission (KDFW) came back RED purely from
    # the VFR-only gate tripping on a TEMPO ceiling that an IFR-capable
    # release could handle fine. Exposed as a selector on the page so Gerry
    # can pick AFAM for an AFAM real-world mission when that's the case.
    mission = mef_engine.build_mission(
        primary, satellites,
        mission_id=mission_id,
        mission_name=args.get('mission_name') or f'Mission -- {primary}',
        header=args.get('header') or 'Civil Air Patrol',
        criteria_name=args.get('criteria') or 'capr7010_corporate',
        window_start=args.get('window_start') or '1300',
        window_end=args.get('window_end') or '2200',
        route=route)
    return mission


def _generate_from_request(args):
    mission = _mission_from_request(args)
    date_s = args.get('date')
    day = None
    if date_s:
        day = datetime.strptime(date_s, '%Y-%m-%d').replace(tzinfo=timezone.utc)
    start = args.get('window_start') or None
    end = args.get('window_end') or None
    issue = str(args.get('issue', '')).lower() in ('1', 'true', 'yes')
    return mef_engine.generate(mission, start=start, end=end, day=day, issue=issue)


# ── Page ─────────────────────────────────────────────────────────────────
@mef_api.route('/mef')
def mef_page():
    return render_template('mef.html', presets=preset_list())


# ── API ──────────────────────────────────────────────────────────────────
@mef_api.route('/api/mef/presets', methods=['GET'])
def api_presets():
    return jsonify({'presets': [
        {'key': k, 'label': v['label'], 'mission_type': v['mission_type'],
         'primary': v['primary'], 'satellites': v['satellites'],
         'window_start': v.get('window_start', '1300'), 'window_end': v.get('window_end', '2200')}
        for k, v in PRESETS.items()
    ]})


@mef_api.route('/api/mef/preset/<key>', methods=['GET'])
def api_build_preset(key):
    try:
        rep = _generate_from_request({**request.args, 'preset': key})
        return jsonify({'html': mef_engine.render_body_html(rep), 'overall': rep['overall'],
                        'meta': rep['meta'], 'notes': rep['notes']})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error building preset MEF %s', key)
        return jsonify({'error': str(e)}), 500


def _pick_hour(hourly, now):
    """Closest hour-detail dict to `now` from a site's `hourly` series, or
    None if it's empty (e.g. a satellite with no TAF at all -- obs-only)."""
    if not hourly:
        return None
    return min(hourly, key=lambda h: abs(datetime.fromisoformat(h['hour']) - now))


def _site_point_features(rep, series=False):
    """Point Feature per site. Default: one feature per site, holding
    whichever forecast hour is closest to right now -- a live snapshot,
    same shape the first-pass layer always had. With `series=True`: one
    feature per site *per forecast hour*, each carrying its own
    `valid_time` -- enables ArcGIS Enterprise's time slider to animate the
    mission instead of showing one static hour, since Map Viewer times a
    layer by filtering features on a date field, not by parsing an
    embedded array inside one feature."""
    now = datetime.now(timezone.utc)
    out = []
    for s in rep['sites']:
        hourly = s.get('hourly') or []
        rows = hourly if (series and hourly) else [_pick_hour(hourly, now)]
        for h in rows:
            status = h['status'] if h else s['status']
            props = {
                'icao': s['icao'], 'name': s['name'], 'role': s['role'],
                'status': status,
                'color': mef_engine.CHIP_COLORS.get(status, mef_engine.CHIP_COLORS['UNKNOWN']),
                'drivers': '; '.join((h or {}).get('drivers') or []),
                'watch': ' '.join((h or {}).get('watch') or []),
                'wind': mef_engine.fmt_wind((h or {}).get('wdir'), (h or {}).get('wspd'), (h or {}).get('wgst')) if h else '--',
                'crosswind_kt': (h or {}).get('xw'), 'crosswind_rwy': (h or {}).get('rwy'),
                'vis_sm': (h or {}).get('vis'), 'ceiling_ft': (h or {}).get('ceil_ft'), 'ceiling_txt': (h or {}).get('ceil_txt'),
                'wx': ''.join((h or {}).get('wx') or []), 'flight_cat': (h or {}).get('cat'), 'altimeter': (h or {}).get('alt'),
                'mission': rep['meta'].get('title'), 'header': rep['meta'].get('header'),
                'product_type': rep['meta'].get('product_type'),
                'issued': rep['meta'].get('issued'), 'valid': rep['meta'].get('valid'),
            }
            if series:
                props['valid_time'] = h['hour'] if h else None
            out.append({'type': 'Feature', 'geometry': {'type': 'Point', 'coordinates': [s['lon'], s['lat']]}, 'properties': props})
    return out


def _route_line_features(rep):
    """One LineString Feature per route leg (not one line for the whole
    route) -- each leg carries its own arrival/on-station status/drivers
    and timing, computed by mef_engine.build_report()'s leg_sched. Only
    present for a mission built with an explicit route; [] for presets."""
    legs = rep.get('route_legs') or []
    out = []
    for i, leg in enumerate(legs, 1):
        if leg['from_lat'] is None or leg['to_lat'] is None:
            continue
        status = leg.get('onstation_status') or leg.get('arr_status') or 'UNKNOWN'
        drivers = leg.get('onstation_drivers') or leg.get('arr_drivers') or []
        out.append({
            'type': 'Feature',
            'geometry': {'type': 'LineString', 'coordinates': [[leg['from_lon'], leg['from_lat']], [leg['to_lon'], leg['to_lat']]]},
            'properties': {
                'leg': i, 'from': leg['from'], 'to': leg['to'], 'wp_type': leg['wp_type'], 'wp_name': leg['wp_name'],
                'is_return': leg['is_return'], 'etd_out': leg['etd_out'], 'eta': leg['eta'], 'etd': leg['etd'],
                'ete_min': leg['ete_min'], 'onstation_min': leg['onstation_min'], 'dist_nm': leg['dist_nm'],
                'airspeed_kt': leg['airspeed_kt'], 'alt_msl': leg['alt_msl'], 'alt_agl': leg['alt_agl'],
                'mgrs': leg['mgrs'], 'usng': leg['usng'],
                'status': status, 'color': mef_engine.CHIP_COLORS.get(status, mef_engine.CHIP_COLORS['UNKNOWN']),
                'drivers': '; '.join(drivers),
            },
        })
    return out


@mef_api.route('/api/mef/preset/<key>/geojson', methods=['GET'])
def api_build_preset_geojson(key):
    """ArcGIS Enterprise layer: one Point Feature per airfield in the
    preset (primary + satellites), colored by release-level status and
    carrying real wind/vis/ceiling/crosswind detail, not just the color --
    see _site_point_features(). Pass ?series=1 for one feature per
    airfield per forecast hour instead of a single live snapshot, to drive
    Map Viewer's time slider. Route-of-flight legs (_route_line_features)
    are included generically but are always [] for presets today -- they
    have no explicit route, only ad hoc missions do (see
    /api/mef/mission/geojson below)."""
    try:
        rep = _generate_from_request({**request.args, 'preset': key})
        series = str(request.args.get('series', '')).lower() in ('1', 'true', 'yes')
        features = _site_point_features(rep, series=series) + _route_line_features(rep)
        return jsonify({'type': 'FeatureCollection', 'features': features})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error building preset MEF GeoJSON %s', key)
        return jsonify({'error': str(e)}), 500


@mef_api.route('/api/mef/mission/geojson', methods=['GET'])
def api_build_mission_geojson():
    """GET-based ad hoc-mission GeoJSON layer -- same query-string shape as
    /api/mef/pdf (primary/satellites, or route=<json> for a real route of
    flight, window_start/end, criteria, etc.) so it can be added to
    ArcGIS Enterprise as a plain "Add Layer from URL" the same way the
    preset layers already are: Enterprise's GeoJSON layer-add issues a
    real GET request (confirmed live via browser devtools), so a POST-only
    endpoint can't be added that way.

    Deliberately NOT the ad hoc mission *creation* API (auth, a stable
    mission ID, persistence, retention) -- that's a separate, not-yet-built
    piece, scoped in MEF_ENTERPRISE_SCOPING.md in the CAP-WxCOP-enterprise
    repo. This route is read-only and unauthenticated, same posture as the
    preset view/GeoJSON routes today -- it computes live from whatever
    mission is described in the query string and returns it, nothing is
    stored."""
    try:
        rep = _generate_from_request(request.args)
        series = str(request.args.get('series', '')).lower() in ('1', 'true', 'yes')
        features = _site_point_features(rep, series=series) + _route_line_features(rep)
        return jsonify({'type': 'FeatureCollection', 'features': features})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error building ad hoc mission MEF GeoJSON')
        return jsonify({'error': str(e)}), 500


@mef_api.route('/api/mef/mission', methods=['POST'])
def api_build_mission():
    try:
        body = request.get_json(force=True)
        rep = _generate_from_request(body)

        # Mission Number save -- only for the no-legs hub+satellite shape
        # (shares observations.missionwatch_missions with MISSIONWATCH).
        # Deliberately NOT inside _mission_from_request(): that helper is
        # also used by the read-only GeoJSON layer route
        # (api_build_mission_geojson, "nothing is stored" by design) and
        # the GET reload route -- a real mission (27-T-3917) had its
        # satellites silently wiped when something polled the GeoJSON
        # route with mission_id set but no satellites, which re-saved an
        # empty list. Only this explicit POST save path writes, and only
        # after a successful build.
        mission_id = (body.get('mission_id') or '').strip()
        if mission_id and not body.get('route'):
            primary = (body.get('primary') or '').strip().upper()
            raw_sats = body.get('satellites') or []
            satellites = [s.strip().upper() for s in raw_sats if s.strip()]
            _mw_save_mission(mission_id, primary, satellites,
                              mission_name=body.get('mission_name') or None)

        return jsonify({'html': mef_engine.render_body_html(rep), 'overall': rep['overall'],
                        'meta': rep['meta'], 'notes': rep['notes']})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error building mission MEF')
        return jsonify({'error': str(e)}), 500


@mef_api.route('/api/mef/mission/<mission_id>', methods=['GET'])
def api_build_saved_mission(mission_id):
    """Reload a no-legs ad hoc mission previously saved via api_build_mission
    (shares observations.missionwatch_missions with MISSIONWATCH -- a
    mission number saved in either tool is reloadable from both)."""
    try:
        saved = _mw_load_mission(mission_id)
        args = {'mission_id': saved['mission_id'], 'mission_name': saved['mission_name'],
                'primary': saved['primary_icao'], 'satellites': saved['satellites'],
                'criteria': saved.get('criteria')}
        rep = _generate_from_request(args)
        return jsonify({'html': mef_engine.render_body_html(rep), 'overall': rep['overall'],
                        'meta': rep['meta'], 'notes': rep['notes'],
                        'primary': saved['primary_icao'], 'satellites': saved['satellites'],
                        'mission_name': saved['mission_name'] or '', 'criteria': saved.get('criteria') or ''})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error reloading saved mission MEF')
        return jsonify({'error': str(e)}), 500


# ── PDF export ───────────────────────────────────────────────────────────
@mef_api.route('/api/mef/pdf', methods=['GET'])
def api_pdf():
    try:
        rep = _generate_from_request(request.args)
        pdf_bytes = mef_engine.render_pdf(rep)
        label = (rep['meta'].get('mission_id') or rep['meta']['site']).replace(' ', '_').replace('/', '-')
        fname = f"MEF_{label}_{datetime.now(timezone.utc):%Y%m%dT%H%MZ}.pdf"
        return send_file(io.BytesIO(pdf_bytes), mimetype='application/pdf', as_attachment=True, download_name=fname)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error rendering MEF PDF')
        return jsonify({'error': str(e)}), 500


# ── On-demand email request (single send; recurring sequence not yet built) ──
@mef_api.route('/api/mef/email-request', methods=['POST'])
@login_required_json
def api_email_request():
    """Sends ONE snapshot immediately to the requested address. Gerry asked
    for an on-demand *sequence* (cadence/count) -- that needs a small
    queue table + sender timer that doesn't exist yet; this is flagged back
    to him rather than silently only doing part of the job. For now every
    request (regardless of a submitted cadence/count) sends once, now."""
    try:
        body = request.get_json(force=True)
        to_email = (body.get('email') or '').strip()
        if not EMAIL_RE.match(to_email):
            return jsonify({'error': 'A valid email address is required'}), 400

        rep = _generate_from_request(body)
        pdf_bytes = mef_engine.render_pdf(rep)
        label = rep['meta'].get('mission_id') or rep['meta']['site']

        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.mime.application import MIMEApplication

        msg = MIMEMultipart('mixed')
        msg['Subject'] = f"MEF Snapshot -- {label}"
        msg['To'] = to_email
        msg['From'] = MSMTP_FROM
        msg.attach(MIMEText(
            f"Mission Execution Forecast snapshot for {label} "
            f"({rep['meta']['valid']}), requested on demand.\n\n"
            "Note: recurring multi-snapshot sequences aren't implemented yet -- "
            "this is a single snapshot sent now.", 'plain'))
        part = MIMEApplication(pdf_bytes, _subtype='pdf')
        part.add_header('Content-Disposition', 'attachment', filename='MEF_snapshot.pdf')
        msg.attach(part)

        if not os.path.exists(MSMTP_CONFIG):
            return jsonify({'error': f'{MSMTP_CONFIG} not found -- ask Gerry to provision it '
                                      '(www-data-readable, separate from the restricted '
                                      '/etc/msmtprc)'}), 503

        p = subprocess.run(['msmtp', '-C', MSMTP_CONFIG, '-a', MSMTP_ACCOUNT, '--', to_email],
                            input=msg.as_string(), capture_output=True, text=True)
        if p.returncode != 0:
            log.error('MEF email send failed: %s', p.stderr)
            return jsonify({'error': 'Email send failed', 'detail': p.stderr}), 502

        return jsonify({'sent': True, 'to': to_email})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except Exception as e:
        log.exception('Error handling MEF email request')
        return jsonify({'error': str(e)}), 500


# ── Ground Team Activities MEF (multi-site deployment chain) ───────────────
# Real, on-demand RRFS-driven outlook for an ICP -> marshalling -> search-area
# style site chain -- added 2026-12-04 per Gerry's go-ahead on the concept
# mockup (see memory project_ground_team_mef_concept.md). Independent of the
# mission_engine presets above (no TAF/METAR text, no AF criteria profile --
# ground teams aren't airfields), so it gets its own small request parser
# and its own renderer module (scripts/ground_team_mef.py).

_LATLON_PAIR_RE = re.compile(r'^(-?\d+(?:\.\d+)?)\s*[, ]\s*(-?\d+(?:\.\d+)?)$')


def _parse_site_coord(raw):
    """A ground-team site's location field accepts plain decimal lat,lon
    ('38.8058,-104.7008' or space-separated) or an MGRS/USNG grid string --
    reuses incident_archive._parse_mgrs_or_usng rather than re-implementing
    it (same NAD83/WGS84 grid, same convention as AvTrack's locate.py/
    sorties.py). Returns None for a blank string; raises ValueError on a
    non-blank string that's neither shape."""
    s = (raw or '').strip()
    if not s:
        return None
    m = _LATLON_PAIR_RE.match(s)
    if m:
        return float(m.group(1)), float(m.group(2))
    return _parse_mgrs_or_usng(s)


def _groundteam_sites_from_request(args):
    raw_sites = args.get('sites')
    if isinstance(raw_sites, str):
        raw_sites = json.loads(raw_sites) if raw_sites.strip() else []
    if not raw_sites:
        raise ValueError('At least one site is required')
    sites = []
    for s in raw_sites:
        name = (s.get('name') or '').strip()
        if not name:
            raise ValueError('Every site needs a name')
        icao = (s.get('icao') or '').strip().upper() or None
        elev_ft_raw = s.get('elev_ft')

        lat = lon = None
        try:
            parsed = _parse_site_coord(s.get('coord'))
        except ValueError as e:
            raise ValueError(f'Site {name!r}: {e}')
        if parsed is not None:
            lat, lon = parsed
        if lat is None and s.get('lat') not in (None, '') and s.get('lon') not in (None, ''):
            try:  # back-compat: bare numeric lat/lon fields, pre-dates the combined coord field
                lat, lon = float(s['lat']), float(s['lon'])
            except (TypeError, ValueError):
                raise ValueError(f'Site {name!r} has invalid lat/lon')

        resolved_elev_ft = None
        if lat is None:
            if not icao:
                raise ValueError(f'Site {name!r} needs a location: lat/lon, MGRS/USNG, or a resolvable ICAO/ID')
            wp = mef_engine.resolve_waypoint(icao)
            if not wp:
                raise ValueError(f'Site {name!r}: {icao!r} not found -- provide lat/lon or MGRS/USNG instead')
            lat, lon, resolved_elev_ft = wp['lat'], wp['lon'], wp.get('elev_ft')

        try:
            elev_ft = float(elev_ft_raw) if elev_ft_raw not in (None, '') else float(resolved_elev_ft or 0)
        except (TypeError, ValueError):
            raise ValueError(f'Site {name!r} has an invalid elev_ft')

        sites.append({
            'name': name, 'icao': icao, 'lat': lat, 'lon': lon, 'elev_ft': elev_ft,
            'role': (s.get('role') or '').strip(),
        })
    return sites


@mef_api.route('/api/mef/waypoint-lookup', methods=['GET'])
def api_waypoint_lookup():
    """Read-only airport/NAVAID/fix lookup by ICAO/ID -- used by the Ground
    Team MEF form to auto-populate a site's coordinates as soon as an ICAO
    is entered. Same resolver the MISSION route-of-flight path already
    relies on (mef_engine.resolve_waypoint); unauthenticated like the other
    read-only MEF lookup/preset routes -- no admin action, no external
    command, just a DB read of public airport/NAVAID/fix data."""
    ident = (request.args.get('icao') or '').strip().upper()
    if not ident:
        return jsonify({'error': 'icao is required'}), 400
    wp = mef_engine.resolve_waypoint(ident)
    if not wp:
        return jsonify({'error': f'{ident!r} not found'}), 404
    return jsonify(wp)


def _groundteam_params_from_request(args):
    try:
        days = int(args.get('days') or 3)
    except (TypeError, ValueError):
        days = 3
    days = max(1, min(days, 3))  # RRFS synoptic-cycle coverage caps this at ~3.5 days anyway
    try:
        step_hours = int(args.get('step_hours') or 6)
    except (TypeError, ValueError):
        step_hours = 6
    try:
        tz_offset_hours = int(args.get('tz_offset_hours') if args.get('tz_offset_hours') is not None else -7)
    except (TypeError, ValueError):
        tz_offset_hours = -7
    tz_label = (args.get('tz_label') or 'MST').strip() or 'MST'
    start_time = None
    raw_start = (args.get('start_time') or '').strip()
    if raw_start:
        try:
            start_time = datetime.fromisoformat(raw_start)
        except ValueError:
            raise ValueError(f'start_time {raw_start!r} is not a valid date/time')
    return dict(days=days, step_hours=step_hours, tz_offset_hours=tz_offset_hours, tz_label=tz_label,
                start_time=start_time)


@mef_api.route('/api/mef/groundteam', methods=['POST'])
def api_groundteam():
    try:
        body = request.get_json(force=True)
        sites = _groundteam_sites_from_request(body)
        params = _groundteam_params_from_request(body)
        rep = ground_team_mef.build_ground_team_report(sites, **params)
        return jsonify({'html': ground_team_mef.render_html(rep), 'cycle': rep['cycle'],
                        'generated_at': rep['generated_at'].isoformat()})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 503
    except Exception as e:
        log.exception('Error building Ground Team MEF')
        return jsonify({'error': str(e)}), 500


@mef_api.route('/api/mef/groundteam/pptx', methods=['GET'])
def api_groundteam_pptx():
    try:
        sites = _groundteam_sites_from_request(request.args)
        params = _groundteam_params_from_request(request.args)
        rep = ground_team_mef.build_ground_team_report(sites, **params)
        tmp_path = f'/tmp/gtm_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.pptx'
        chain = ' -> '.join(s['name'] for s in sites)
        ground_team_mef.render_pptx(rep, tmp_path, subtitle=chain)
        with open(tmp_path, 'rb') as f:
            pptx_bytes = f.read()
        os.remove(tmp_path)
        fname = f"GroundTeamMEF_{datetime.now(timezone.utc):%Y%m%dT%H%MZ}.pptx"
        return send_file(io.BytesIO(pptx_bytes),
                          mimetype='application/vnd.openxmlformats-officedocument.presentationml.presentation',
                          as_attachment=True, download_name=fname)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 503
    except Exception as e:
        log.exception('Error rendering Ground Team MEF PPTX')
        return jsonify({'error': str(e)}), 500


@mef_api.route('/api/mef/groundteam/email', methods=['POST'])
@login_required_json
def api_groundteam_email():
    """Sends the PPTX briefing package (not the PDF path above -- Gerry's
    original ask was specifically a PPTX for group briefings / the ground
    leader to carry) to one address, immediately."""
    try:
        body = request.get_json(force=True)
        to_email = (body.get('email') or '').strip()
        if not EMAIL_RE.match(to_email):
            return jsonify({'error': 'A valid email address is required'}), 400

        sites = _groundteam_sites_from_request(body)
        params = _groundteam_params_from_request(body)
        rep = ground_team_mef.build_ground_team_report(sites, **params)
        tmp_path = f'/tmp/gtm_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.pptx'
        chain = ' -> '.join(s['name'] for s in sites)
        ground_team_mef.render_pptx(rep, tmp_path, subtitle=chain)
        with open(tmp_path, 'rb') as f:
            pptx_bytes = f.read()
        os.remove(tmp_path)

        from email.mime.multipart import MIMEMultipart
        from email.mime.text import MIMEText
        from email.mime.application import MIMEApplication

        msg = MIMEMultipart('mixed')
        msg['Subject'] = f"Ground Team Activities MEF -- {chain}"
        msg['To'] = to_email
        msg['From'] = MSMTP_FROM
        msg.attach(MIMEText(
            f"Ground Team Activities MEF for {chain}, RRFS cycle "
            f"{rep['cycle'][0]} {rep['cycle'][1]}Z, generated "
            f"{rep['generated_at'].strftime('%Y-%m-%d %H:%M UTC')}.\n\n"
            "PM2.5 and lightning proximity are current observations held flat "
            "across the window -- no forecast source for either exists yet; "
            "every other value is the real RRFS-driven forecast.", 'plain'))
        part = MIMEApplication(pptx_bytes,
                                _subtype='vnd.openxmlformats-officedocument.presentationml.presentation')
        part.add_header('Content-Disposition', 'attachment', filename='GroundTeamMEF.pptx')
        msg.attach(part)

        if not os.path.exists(MSMTP_CONFIG):
            return jsonify({'error': f'{MSMTP_CONFIG} not found'}), 503

        p = subprocess.run(['msmtp', '-C', MSMTP_CONFIG, '-a', MSMTP_ACCOUNT, '--', to_email],
                            input=msg.as_string(), capture_output=True, text=True)
        if p.returncode != 0:
            log.error('Ground Team MEF email send failed: %s', p.stderr)
            return jsonify({'error': 'Email send failed', 'detail': p.stderr}), 502

        return jsonify({'sent': True, 'to': to_email})
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 503
    except Exception as e:
        log.exception('Error handling Ground Team MEF email request')
        return jsonify({'error': str(e)}), 500


