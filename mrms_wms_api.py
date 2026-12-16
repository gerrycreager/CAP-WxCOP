"""
mrms_wms_api.py — Flask blueprint for MRMS MapServer WMS proxy + frame index.

Endpoints:
  GET /CAP_WxCOP/api/mrms/frames?product=composite&hours=3
      Returns JSON list of available cached timestamps for the product.

  GET /CAP_WxCOP/api/mrms/wms?product=composite&ts=20260406-200438
                              &SERVICE=WMS&VERSION=1.1.1&REQUEST=GetMap
                              &LAYERS=composite&SRS=EPSG:4326
                              &BBOX=-100,35,-90,45&WIDTH=256&HEIGHT=256
                              &FORMAT=image/png&TRANSPARENT=TRUE
      Proxies a MapServer WMS GetMap for the specified cached frame.
      Falls back to _current.grib2 if ts is omitted or not found.

Author: CAP WxCOP
"""

import re
import datetime
import requests
from pathlib import Path
from flask import Blueprint, request, jsonify, Response, abort

mrms_wms_bp = Blueprint('mrms_wms', __name__)

CACHE_DIR = Path('/var/www/mapserver/cache')

# MapServer runs behind mod_fcgid on this vhost (see infrastructure/apache/
# mapserver.conf) -- a persistent worker pool instead of a fresh mapserv
# fork/exec per request. Each mrms_*.map uses MapServer's Runtime
# Substitution feature (%data_path%, validated server-side against a
# per-product regex) so the same static mapfile serves any cached frame;
# this module's only job is resolving product+ts to the real file path.
MAPSERV_FCGI_BASE = 'http://127.0.0.1:8080'

# Product → mapfile template and WMS layer name
PRODUCT_CONFIG = {
    # CONUS products
    'composite':          {'mapfile': 'mrms_composite.map',          'layer': 'composite'},
    'azshear_low':        {'mapfile': 'mrms_azshear_low.map',        'layer': 'azshear_low'},
    'mesh':               {'mapfile': 'mrms_mesh.map',               'layer': 'mesh'},
    'lightning':          {'mapfile': 'mrms_lightning.map',          'layer': 'lightning'},
    # OCONUS composite sectors
    'composite_alaska':   {'mapfile': 'mrms_composite_alaska.map',   'layer': 'composite_alaska'},
    'composite_hawaii':   {'mapfile': 'mrms_composite_hawaii.map',   'layer': 'composite_hawaii'},
    'composite_carib':    {'mapfile': 'mrms_composite_carib.map',    'layer': 'composite_carib'},
    'composite_guam':     {'mapfile': 'mrms_composite_guam.map',     'layer': 'composite_guam'},
}

TS_RE = re.compile(r'^\d{8}-\d{6}$')


def get_cache_path(product: str, ts: str | None) -> Path | None:
    """
    Resolve product + optional timestamp to a cached file path.

    Prefers the tiled GeoTIFF (what the mapfiles are set up to read --
    genuine windowed reads, not a full-grid decode per tile). Falls back
    to grib2 for the rare case a frame hasn't finished tif conversion yet
    (cache-updater runs every 2 min; this closes that brief gap rather
    than silently 404ing).
    """
    prod_dir = CACHE_DIR / product
    if ts and TS_RE.match(ts):
        for ext in ('tif', 'grib2'):
            candidate = prod_dir / f'{product}_{ts}.{ext}'
            if candidate.exists():
                return candidate
    # Fall back to current symlink
    for ext in ('tif', 'grib2'):
        current = CACHE_DIR / f'{product}_current.{ext}'
        if current.exists():
            return current
    return None


@mrms_wms_bp.route('/api/mrms/frames')
def mrms_frames():
    """
    Return sorted list of available frame timestamps for a product.

    Query params:
      product : composite | azshear_low | mesh  (required)
      hours   : 1-36  (default 3)

    Response:
      {
        "product": "composite",
        "hours": 3,
        "frames": [
          {"ts": "20260406-170238", "label": "-180 min"},
          ...
          {"ts": "20260406-200438", "label": "LIVE"}
        ]
      }
    """
    product = request.args.get('product', '')
    if product not in PRODUCT_CONFIG:
        return jsonify({'error': f'Unknown product: {product}'}), 400

    try:
        hours = min(36, max(1, int(request.args.get('hours', 3))))
    except ValueError:
        hours = 3

    prod_dir = CACHE_DIR / product
    if not prod_dir.is_dir():
        return jsonify({'product': product, 'hours': hours, 'frames': []})

    cutoff = datetime.datetime.utcnow() - datetime.timedelta(hours=hours)
    # tif is what's actually servable (mapfiles read tif, not grib2) --
    # enumerate based on that, not the grib2 archival copy
    ts_re  = re.compile(r'_(\d{8}-\d{6})\.tif$')

    frames = []
    for f in sorted(prod_dir.glob(f'{product}_*.tif')):
        m = ts_re.search(f.name)
        if not m:
            continue
        ts_str = m.group(1)
        try:
            ts_dt = datetime.datetime.strptime(ts_str, '%Y%m%d-%H%M%S')
        except ValueError:
            continue
        if ts_dt < cutoff:
            continue
        frames.append((ts_dt, ts_str))

    if not frames:
        return jsonify({'product': product, 'hours': hours, 'frames': []})

    frames.sort(key=lambda x: x[0])
    now = frames[-1][0]

    result = []
    for i, (ts_dt, ts_str) in enumerate(frames):
        delta_min = int((now - ts_dt).total_seconds() / 60)
        if i == len(frames) - 1:
            label = 'LIVE'
        else:
            label = f'-{delta_min} min'
        result.append({'ts': ts_str, 'label': label})

    return jsonify({'product': product, 'hours': hours, 'frames': result})


@mrms_wms_bp.route('/api/mrms/wms')
def mrms_wms():
    """
    MapServer WMS proxy for a specific cached MRMS frame.

    Required query params:
      product : composite | azshear_low | mesh
      ts      : timestamp string YYYYMMDD-HHMMSS (optional, defaults to current)
      + standard WMS params: SERVICE, VERSION, REQUEST, LAYERS, SRS/CRS,
                             BBOX, WIDTH, HEIGHT, FORMAT, TRANSPARENT, STYLES
    """
    product = request.args.get('product', '')
    if product not in PRODUCT_CONFIG:
        abort(400)

    ts = request.args.get('ts', None)
    cfg = PRODUCT_CONFIG[product]

    # Resolve cached grib2 file
    data_path = get_cache_path(product, ts)
    if data_path is None:
        abort(404)

    # Build WMS query string — pass through all standard WMS params
    wms_params = {k: v for k, v in request.args.items()
                  if k.upper() in ('SERVICE','VERSION','REQUEST','LAYERS',
                                   'SRS','CRS','BBOX','WIDTH','HEIGHT',
                                   'FORMAT','TRANSPARENT','STYLES',
                                   'EXCEPTIONS','MAP_RESOLUTION')}
    wms_params.setdefault('SERVICE', 'WMS')
    wms_params.setdefault('VERSION', '1.1.1')
    wms_params.setdefault('STYLES', '')
    wms_params['LAYERS'] = cfg['layer']

    # map= selects which mapfile mapserv loads (validated against
    # MS_MAP_PATTERN in /var/www/mapserver/mapserver.conf); data_path is
    # that mapfile's own Runtime Substitution value (validated again against
    # its own data_path_validation_pattern). Both are built from our own
    # PRODUCT_CONFIG / get_cache_path() resolution, never a raw client value.
    wms_params['map'] = f"/var/www/mapserver/mapfiles/{cfg['mapfile']}"
    wms_params['data_path'] = str(data_path)

    endpoint = f'{MAPSERV_FCGI_BASE}/wms/mrms_{product}'

    try:
        resp = requests.get(endpoint, params=wms_params, timeout=30)

        content_type = resp.headers.get('Content-Type', 'image/png')
        headers = {
            'Content-Type': content_type,
            'Access-Control-Allow-Origin': '*',
            'Cache-Control': 'max-age=120',
        }

        return Response(resp.content, status=resp.status_code, headers=headers)

    except requests.exceptions.Timeout:
        abort(504)
    except requests.exceptions.RequestException:
        abort(502)


def register(app):
    app.register_blueprint(mrms_wms_bp)
