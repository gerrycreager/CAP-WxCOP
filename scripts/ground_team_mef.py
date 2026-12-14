"""
ground_team_mef.py -- CAP Ground Team Activities MEF: a real multi-site
ground-team deployment outlook (e.g. ICP -> marshalling area -> search
area, or any similar site chain), built 2026-12-04 after Gerry approved
turning the concept-sample mockup into a real MEF page element.

Reuses RRFS point extraction exactly like mission_taf_extract.py /
rrfs_model_taf.py (same rasterio + GRIB_ELEMENT decode pattern), but pulls
the fuller field set those METAR/TAF-text generators don't need (TMP/DPT/
PRES/DSWRF) to drive the real Cadet Weather Impact threshold functions
(cadet_wx_api.py) instead of formatting TAF groups. The small per-point
utility functions (load_rrfs_bands/extract_point) and the dense
issuance-anchored target-time scheduler (mef_target_times) have no
field-set coupling, so they're imported directly from mission_taf_extract
rather than re-copied -- a deliberate, narrow departure from this
codebase's usual per-script utility duplication, since duplicating them
here would be pure drift risk for zero benefit.

RRFS covers out to ~84h (3.5 days) on synoptic cycles -- enough for a
realistic short ground-search deployment window; no new forecast
infrastructure was needed. See project_ground_team_mef_concept.md.

Known, declared data-source limits (not fabricated, not silently ignored):
  - PM2.5 and lightning proximity have NO forecast source anywhere in this
    app -- RRFS carries neither. Both are taken once from real current
    observations (AirNow / GLM) and held flat across the whole outlook
    window; every rendered output says so explicitly.
  - WWA *is* genuinely forecast-relevant: NWS Watches/Warnings are often
    issued with a future begin_time, so querying "what's in effect at
    target time T" (get_wwa_for_point_at) is real forecast data, not a
    NOW-only proxy.
"""
import math
import time
from datetime import datetime, timedelta, timezone

import cadet_wx_api as cwx
from scripts.mission_taf_extract import mef_target_times, find_cycle_covering, load_rrfs_bands, extract_point
from scripts import rrfs_wind_fetch as rwf
from scripts.rrfs_model_taf import altimeter_from_surface_pressure
from scripts.ingest_model_site_wx import heat_index_c, wind_chill_c, wbgt_liljegren
from scripts.mef_engine import pa_da, sun_times, gc_distance_nm

MPS_TO_KTS = 1.94384
M_TO_FT = 3.28084

GROUND_WANTED_FIELDS = {
    ('UGRD', '10 m above ground'), ('VGRD', '10 m above ground'),
    ('GUST', 'surface'), ('VIS', 'surface'),
    ('HGT', 'cloud ceiling'),
    ('TCDC', 'entire atmosphere (considered as a single layer)'),
    ('CRAIN', 'surface'), ('CSNOW', 'surface'), ('CICEP', 'surface'), ('CFRZR', 'surface'),
    ('PRATE', 'surface'),
    ('TMP', '2 m above ground'), ('DPT', '2 m above ground'),
    ('PRES', 'surface'), ('DSWRF', 'surface'),
}

DRIVER_NAMES = {
    "W": "Wind", "P": "Precip", "TS": "Lightning (within 10nm)",
    "WWA": "Active Watch/Warning/Advisory", "H": "Heat stress", "CS": "Cold stress",
    "AQ": "Air quality",
}


def fetch_fhour(date, cyc, fhour):
    """find_cycle_covering() only confirms an idx file predicted this fhour
    would be posted -- the actual byte-range fetch can still race NOMADS's
    rolling posting (observed: a transient None/404 that succeeds moments
    later on retry), so this retries once after a short pause before
    accepting a real miss."""
    for attempt in range(2):
        path = rwf.fetch_and_cache('2dfld', date, cyc, fhour, GROUND_WANTED_FIELDS,
                                    tag='groundteam', domain='conus', resolution='3km')
        if path:
            return path
        if attempt == 0:
            time.sleep(3)
    return None


def cond_label(ptype, sky_ft):
    COND_TXT = {"rain": "Rain", "snow": "Snow", "sleet": "Sleet", "fzra": "Freezing rain"}
    if ptype:
        return COND_TXT.get(ptype, ptype.title())
    if sky_ft is not None and sky_ft <= 3000:
        return "Overcast"
    if sky_ft is not None and sky_ft <= 12000:
        return "Mostly cloudy"
    if sky_ft is None:
        return "Clear"
    return "Clear"


def _dominant_precip(vals):
    if (vals.get('cfrzr') or 0) >= 0.5:
        return 'fzra'
    if (vals.get('cicep') or 0) >= 0.5:
        return 'sleet'
    if (vals.get('csnow') or 0) >= 0.5:
        return 'snow'
    if (vals.get('crain') or 0) >= 0.5:
        return 'rain'
    return None


def block_from_rrfs(vals, elev_ft):
    """vals: raw extract_point() output (lowercased GRIB_ELEMENT keys, raw
    GRIB units) for one site/time; {} if the cycle didn't cover this hour
    or the point fell outside the grid. Returns the full computed block --
    every color/derived value from real RRFS inputs, None where an input
    was missing (never fabricated)."""
    # GDAL's GRIB driver normalizes TMP/DPT to Celsius by default
    # (GRIB_NORMALIZE_UNITS, confirmed live via src.tags() -> GRIB_UNIT='[C]'
    # on this RRFS 2dfld product) -- these are NOT raw Kelvin, unlike the
    # similarly-named fields in rrfs_model_taf.py's older fetch path.
    tmp_c = vals.get('tmp')
    dpt_c = vals.get('dpt')
    ugrd, vgrd = vals.get('ugrd'), vals.get('vgrd')
    wspd_kt = wdir = wspd_ms = None
    if ugrd is not None and vgrd is not None:
        wspd_ms = math.hypot(ugrd, vgrd)
        wspd_kt = wspd_ms * MPS_TO_KTS
        wdir = (270.0 - math.degrees(math.atan2(vgrd, ugrd))) % 360.0
    gust_ms = vals.get('gust')
    wgst_kt = gust_ms * MPS_TO_KTS if gust_ms is not None else None
    ceil_m = vals.get('ceil')
    sky_ft = None if ceil_m is None else ceil_m * M_TO_FT
    if sky_ft is not None and sky_ft > 25000:
        # Per Gerry (2026-09-22, see rrfs_model_taf.py's PLACEHOLDER_SUPPRESS_FT/
        # derive_sky): a diagnosed ceiling above 25,000 ft has zero operational
        # relevance and isn't trustworthy at 3km grid resolution anyway -- CLR.
        sky_ft = None
    vis_m = vals.get('vis')
    vis_sm = None if vis_m is None else round(vis_m / 1609.344, 1)
    prate = vals.get('prate')  # kg/m^2/s == mm/s
    prate_mmhr = None if prate is None else prate * 3600.0
    ptype = _dominant_precip(vals)
    dswrf = vals.get('dswrf')
    pres_pa = vals.get('pres')
    altim = altimeter_from_surface_pressure(pres_pa, elev_ft)
    pa_ft = da_ft = None
    if altim is not None and tmp_c is not None:
        pa_ft, da_ft = pa_da(elev_ft, altim, tmp_c)

    hi_c = heat_index_c(tmp_c, dpt_c) if (tmp_c is not None and dpt_c is not None) else None
    wc_c = wind_chill_c(tmp_c, wspd_kt) if (tmp_c is not None and wspd_kt is not None) else None
    wbgt_c = (wbgt_liljegren(tmp_c, dpt_c, dswrf, wspd_ms)
              if (tmp_c is not None and dpt_c is not None and dswrf is not None) else None)

    heat_c = cwx.heat_stress_color(hi_c, tmp_c) if tmp_c is not None else 'UNKNOWN'
    cold_c = cwx.cold_stress_color(wc_c, tmp_c) if tmp_c is not None else 'UNKNOWN'
    wind_c = cwx.surface_wind_color(wspd_kt, wgst_kt) if wspd_kt is not None else 'UNKNOWN'
    precip_c = cwx.precip_color(prate_mmhr, ptype)

    return {
        'tmp_c': tmp_c, 'dpt_c': dpt_c, 'wc_c': wc_c, 'hi_c': hi_c,
        'wbgt_c': wbgt_c, 'wbgt_flag': cwx.wbgt_flag(wbgt_c),
        'wdir': wdir, 'wspd_kt': wspd_kt, 'wgst_kt': wgst_kt,
        'sky_ft': sky_ft, 'vis_sm': vis_sm, 'ptype': ptype, 'prate_mmhr': prate_mmhr,
        'pa_ft': pa_ft, 'da_ft': da_ft,
        'heat_c': heat_c, 'cold_c': cold_c, 'wind_c': wind_c, 'precip_c': precip_c,
        'has_data': bool(vals),
    }


def build_ground_team_report(sites, now=None, days=3, step_hours=6, tz_offset_hours=-7, tz_label='MST',
                              start_time=None):
    """sites: ordered list of dicts {name, icao(optional), lat, lon,
    elev_ft, role}. Returns a report dict ready for render_html/render_pptx.
    Raises RuntimeError if no RRFS cycle currently covers the window (same
    "no silent fallback" convention as mission_taf_extract.generate_tafs_for,
    just raised instead of returned as a per-field error string, since this
    product has no per-field granularity to degrade to).

    tz_offset_hours/tz_label are display-only (grouping blocks into local
    calendar days, formatting local time labels) -- all fetching/target-time
    math above stays in UTC regardless.

    start_time: naive local datetime (same civil time tz_offset_hours/tz_label
    describe) the team is estimated to depart the first site; None defaults to
    right now. Used only to chain estimated departure/arrival times across the
    transit legs (including an automatic return-to-first-site leg) -- it does
    NOT shift which RRFS target_times get fetched/displayed above."""
    now = (now or datetime.now(timezone.utc)).replace(tzinfo=None, minute=0, second=0, microsecond=0)
    until = now + timedelta(hours=days * 24)
    target_times = mef_target_times(now, until, step_hours=step_hours, max_points=days * 24 // step_hours + 2)

    date, cyc = find_cycle_covering(target_times)
    if not date:
        raise RuntimeError('No RRFS cycle currently covers this window (out to %dh) -- try a shorter window '
                            'or check RRFS availability.' % int((until - now).total_seconds() / 3600))
    cycle_dt = datetime.strptime(f'{date}{cyc}', '%Y%m%d%H')

    all_bands = []
    for t in target_times:
        fhour = int(round((t - cycle_dt).total_seconds() / 3600))
        grib_path = fetch_fhour(date, cyc, fhour) if fhour >= 0 else None
        bands = load_rrfs_bands(grib_path) if grib_path else {}
        all_bands.append((t, bands or None))

    conn = cwx._open_db()
    cur = cwx._cursor(conn)
    try:
        out_sites = []
        for site in sites:
            lat, lon, elev_ft = site['lat'], site['lon'], site['elev_ft']
            pm25_info = cwx.get_nearest_airnow_pm25(cur, lat, lon)
            pm25 = pm25_info['pm25_ugm3'] if pm25_info else None
            pm25_station = pm25_info['station_name'] if pm25_info else None
            n5, n10, nearest_nm, last_flash, flash_count = cwx.get_glm_lightning(cur, lat, lon)
            light_c = cwx.lightning_color(n5, n10)
            aq_c = cwx.air_quality_color(pm25)

            blocks = []
            for t, bands in all_bands:
                vals = extract_point(bands, lat, lon) if bands else {}
                blk = block_from_rrfs(vals, elev_ft)
                wwa_list = cwx.get_wwa_for_point_at(cur, lat, lon, t)
                wwa_c = cwx.wwa_color(wwa_list)
                ground_ops_c = cwx.composite_color([blk['wind_c'], blk['precip_c'], wwa_c])
                personnel_c = cwx.composite_color([blk['heat_c'], blk['cold_c'], light_c, aq_c])
                go_drivers = []
                if blk['wind_c'] != 'GREEN':
                    go_drivers.append('W')
                if blk['precip_c'] != 'GREEN':
                    go_drivers.append('P')
                if wwa_c != 'GREEN':
                    go_drivers.append('WWA')
                p_drivers = []
                if blk['heat_c'] not in ('GREEN', 'UNKNOWN'):
                    p_drivers.append('H')
                if blk['cold_c'] not in ('GREEN', 'UNKNOWN'):
                    p_drivers.append('CS')
                if light_c != 'GREEN':
                    p_drivers.append('TS')
                if aq_c != 'GREEN':
                    p_drivers.append('AQ')
                blocks.append({
                    'time': t, **blk,
                    'wwa_list': wwa_list, 'ground_ops': ground_ops_c, 'go_drivers': go_drivers,
                    'personnel': personnel_c, 'p_drivers': p_drivers,
                })

            out_sites.append({
                **site,
                'blocks': blocks,
                'pm25': pm25, 'pm25_station': pm25_station,
                'lightning_n5': n5, 'lightning_n10': n10, 'lightning_nearest_nm': nearest_nm,
            })
    finally:
        cur.close()
        conn.close()

    start_utc = ((start_time - timedelta(hours=tz_offset_hours)) if start_time is not None
                 else datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0))

    # Forward chain (the deployment order as entered), then an automatic
    # return-to-first-site leg per hop in reverse (same real-road distances,
    # not a new great-circle guess) -- Gerry asked for a round-trip/total
    # sortie estimate, and a ground team driving a site chain comes back the
    # way it went out, not as the crow flies.
    cursor = start_utc
    transits = []
    for i in range(len(sites) - 1):
        a, b = sites[i], sites[i + 1]
        nm = gc_distance_nm(a['lat'], a['lon'], b['lat'], b['lon'])
        road_mi = nm * 1.15078 * 1.25
        drive_hr = road_mi / 45.0
        etd, eta = cursor, cursor + timedelta(hours=drive_hr)
        transits.append({'from': a['name'], 'to': b['name'], 'nm': nm,
                          'road_mi_est': road_mi, 'drive_hr_est': drive_hr,
                          'etd': etd, 'eta': eta, 'is_return': False})
        cursor = eta

    return_transits = []
    for leg in reversed(transits):
        etd, eta = cursor, cursor + timedelta(hours=leg['drive_hr_est'])
        return_transits.append({'from': leg['to'], 'to': leg['from'], 'nm': leg['nm'],
                                 'road_mi_est': leg['road_mi_est'], 'drive_hr_est': leg['drive_hr_est'],
                                 'etd': etd, 'eta': eta, 'is_return': True})
        cursor = eta

    # "Transit only" -- deliberately excludes time on station at each site,
    # since nothing in this report models that (no dwell-time input exists
    # yet); the returned/rendered duration says so explicitly rather than
    # silently implying a true door-to-door sortie time.
    total_transit_hr = sum(t['drive_hr_est'] for t in transits) + sum(t['drive_hr_est'] for t in return_transits)
    sortie_return_eta = cursor

    return {
        'sites': out_sites, 'transits': transits, 'return_transits': return_transits,
        'cycle': (date, cyc), 'cycle_dt': cycle_dt,
        'target_times': target_times, 'generated_at': datetime.now(timezone.utc), 'step_hours': step_hours,
        'tz_offset_hours': tz_offset_hours, 'tz_label': tz_label,
        'start_time': start_utc, 'total_transit_hr': total_transit_hr, 'sortie_return_eta': sortie_return_eta,
    }


# ---------------------------------------------------------------------------
# Rendering -- light/high-contrast theme (Gerry's 2026-12-03 feedback on the
# concept mockup: dark background hard to read, fonts too small for
# projection; color reserved for the GROUND OPS/PERSONNEL stoplight cells).
# Same visual language for both the HTML page element and the PPTX export.
# ---------------------------------------------------------------------------
CHIP = {"GREEN": "#43a047", "YELLOW": "#fdd835", "RED": "#e53935", "UNKNOWN": "#666"}
TEXT_ON = {"GREEN": "#fff", "YELLOW": "#1a1a2e", "RED": "#fff", "UNKNOWN": "#ddd"}
WBGT_COLOR = {"WHITE": "#1a7a3a", "GREEN": "#1a7a3a", "YELLOW": "#8a6a00", "RED": "#b3401c", "BLACK": "#a3241a"}


def _local(dt, tz_offset_hours):
    return dt + timedelta(hours=tz_offset_hours)


def fmt_clock(dt, tz_offset_hours, tz_label):
    """Local wall-clock plus a standard DDHHMMZ aviation/ops date-time group,
    e.g. '12/0730 MST (121430Z)' -- unambiguous across a multi-day window
    without repeating the full date twice."""
    local = _local(dt, tz_offset_hours)
    return '%s %s (%sZ)' % (local.strftime('%d/%H%M'), tz_label, dt.strftime('%d%H%M'))


def fmt_hr(hr):
    h = int(hr)
    m = round((hr - h) * 60)
    if m == 60:
        h, m = h + 1, 0
    return '%dh%02dm' % (h, m)


def group_by_day(blocks, tz_offset_hours):
    """Buckets a flat block list into (day_label, [blocks]) groups by LOCAL
    calendar date -- target_times are UTC and start at *now* (not
    necessarily 00Z), so the first/last day groups may be partial."""
    days = []
    cur_label = None
    for b in blocks:
        local = _local(b['time'], tz_offset_hours)
        label = local.strftime('%a %d %b')
        if label != cur_label:
            days.append((label, []))
            cur_label = label
        days[-1][1].append(b)
    return days


def fmt_wind(wdir, wspd, wgst):
    if wdir is None or wspd is None:
        return "N/A"
    gs = (" G%d" % round(wgst)) if wgst else ""
    return "%03d&deg;/%d%s kt" % (round(wdir), round(wspd), gs)


def fmt_sky(sky_ft):
    return "No CIG" if sky_ft is None else "%d ft" % round(sky_ft)


def fmt_temp(tmp_c):
    return "N/A" if tmp_c is None else "%d&deg;F" % round(tmp_c * 9 / 5 + 32)


def fmt_feels(blk):
    if blk['wc_c'] is not None:
        return "%d&deg;F <span class=\"muted\">WC</span>" % round(blk['wc_c'] * 9 / 5 + 32)
    if blk['hi_c'] is not None:
        return "%d&deg;F <span class=\"muted\">HI</span>" % round(blk['hi_c'] * 9 / 5 + 32)
    return fmt_temp(blk['tmp_c'])


def render_html(report):
    """Renders the same visual grammar as the approved concept mockup, fed
    by this report's real per-site/per-block data instead of hand-picked
    sample values."""
    tz_off, tz_label = report['tz_offset_hours'], report['tz_label']
    cycle_str = '%s %sZ' % (report['cycle'][0], report['cycle'][1])

    site_accents = ["#4aa3e0", "#b490e0", "#e08a4a", "#5ab07a", "#c4507a"]
    panels = []
    for idx, site in enumerate(report['sites']):
        accent = site_accents[idx % len(site_accents)]
        day_groups = group_by_day(site['blocks'], tz_off)

        head_days = "".join('<th colspan="%d" class="daymark" style="border-left:4px solid %s">%s</th>'
                             % (len(blks), accent, label) for label, blks in day_groups)
        head_local, head_zulu = [], []
        rows = {k: [] for k in ["cond", "temp", "feels", "wbgt", "wind", "sky", "dapa", "go", "pers"]}
        legend_used = set()
        for di, (label, blks) in enumerate(day_groups):
            for bi, b in enumerate(blks):
                is_end = (bi == len(blks) - 1)
                local_t = _local(b['time'], tz_off)
                head_local.append('<th class="blk%s">%s</th>' % (' dayend' if is_end else '', local_t.strftime('%H:%M')))
                head_zulu.append('<th class="blk zulu%s">%02dZ</th>' % (' dayend' if is_end else '', b['time'].hour))

                def plain(content):
                    cls = "d%d" % (di % 2)
                    return '<td class="%s%s">%s</td>' % (cls, ' dayend' if is_end else '', content)

                rows["cond"].append(plain(cond_label(b['ptype'], b['sky_ft']) if b['has_data'] else 'N/A'))
                rows["temp"].append(plain(fmt_temp(b['tmp_c'])))
                rows["feels"].append(plain(fmt_feels(b)))
                wf = b['wbgt_flag']
                wbgt_txt = ('%d&deg;F <span class="muted">%s</span>' % (round(b['wbgt_c'] * 9 / 5 + 32), wf)
                            if b['wbgt_c'] is not None else 'N/A')
                rows["wbgt"].append(plain('<span style="color:%s">%s</span>' % (WBGT_COLOR.get(wf, '#444'), wbgt_txt)))
                rows["wind"].append(plain(fmt_wind(b['wdir'], b['wspd_kt'], b['wgst_kt'])))
                vis_txt = ("%.1f SM" % b['vis_sm']) if b['vis_sm'] is not None else "N/A"
                rows["sky"].append(plain("%s / %s" % (fmt_sky(b['sky_ft']), vis_txt)))
                dapa_txt = ("DA %+d<br>PA %+d" % (b['da_ft'], b['pa_ft'])) if b['da_ft'] is not None else 'N/A'
                rows["dapa"].append(plain(dapa_txt))

                def chip(color, drivers):
                    codes = "".join('<span class="drv">%s</span>' % d for d in drivers)
                    border = "border-right:4px solid var(--accent);" if is_end else ""
                    return ('<td class="stoplight" style="background:%s;color:%s;%s">%s<br>%s</td>' %
                            (CHIP.get(color, "#666"), TEXT_ON.get(color, "#ddd"), border, color, codes))
                rows["go"].append(chip(b['ground_ops'], b['go_drivers']))
                rows["pers"].append(chip(b['personnel'], b['p_drivers']))
                legend_used.update(b['go_drivers'])
                legend_used.update(b['p_drivers'])

        legend_items = "".join('<span class="legend-item"><b>%s</b> %s</span>' % (c, DRIVER_NAMES[c])
                                for c in ["W", "P", "WWA", "CS", "H", "TS", "AQ"] if c in legend_used)
        icao_line = site.get('icao') or "No airfield"
        pm25_txt = ("%.1f &micro;g/m&sup3; (%s, current obs)" % (site['pm25'], site.get('pm25_station') or 'nearest station')
                    if site['pm25'] is not None else "No AirNow station nearby")
        light_txt = ("within 10 NM" if site['lightning_n10'] else
                     ("within 5 NM" if site['lightning_n5'] else "none nearby")) + " (current obs)"

        panels.append("""
<section class="sitepanel" style="border-left:6px solid {accent}">
  <div class="sitehead">
    <h2>{name}</h2>
    <div class="siterole">{role}</div>
    <div class="sitemeta">{icao_line} &bull; Elev {elev} ft MSL &bull; {lat:.4f}, {lon:.4f} &bull; Local {tzl} &bull;
      Current PM2.5: {pm25} &bull; Lightning: {light}</div>
  </div>
  <div class="tablewrap">
  <table>
  <tr><th class="rowlabel">&nbsp;</th>{head_days}</tr>
  <tr><th class="rowlabel">Block (local)</th>{head_local}</tr>
  <tr><th class="rowlabel">Block (Zulu)</th>{head_zulu}</tr>
  <tr><th class="rowlabel">Conditions</th>{cond}</tr>
  <tr><th class="rowlabel">Temp</th>{temp}</tr>
  <tr><th class="rowlabel">Feels like</th>{feels}</tr>
  <tr><th class="rowlabel">WBGT / Flag</th>{wbgt}</tr>
  <tr><th class="rowlabel">Wind</th>{wind}</tr>
  <tr><th class="rowlabel">Sky / Vis</th>{sky}</tr>
  <tr><th class="rowlabel">Max DA / PA</th>{dapa}</tr>
  <tr><th class="rowlabel">GROUND OPS</th>{go}</tr>
  <tr><th class="rowlabel">PERSONNEL</th>{pers}</tr>
  </table>
  </div>
  <div class="legend">{legend}</div>
</section>""".format(
            accent=accent, name=site['name'], role=site.get('role', ''), icao_line=icao_line,
            elev=site['elev_ft'], lat=site['lat'], lon=site['lon'], tzl=tz_label,
            pm25=pm25_txt, light=light_txt,
            head_days=head_days, head_local="".join(head_local), head_zulu="".join(head_zulu),
            cond="".join(rows["cond"]), temp="".join(rows["temp"]), feels="".join(rows["feels"]),
            wbgt="".join(rows["wbgt"]), wind="".join(rows["wind"]), sky="".join(rows["sky"]),
            dapa="".join(rows["dapa"]), go="".join(rows["go"]), pers="".join(rows["pers"]),
            legend=legend_items,
        ))

    def transit_strip(t):
        label = 'RETURN &bull; ' if t.get('is_return') else ''
        return """<div class="transit{cls}">
  <div class="transit-arrow">&#8681;</div>
  <div class="transit-body"><b>{label}{frm} &rarr; {to}</b> &bull; {nm:.0f} nm direct &bull; ~{mi:.0f} road mi &bull;
    ~{hrtxt} drive (est.) &bull; Depart {etd} &bull; Arrive {eta}</div>
</div>""".format(cls=' transit-return' if t.get('is_return') else '', label=label, frm=t['from'], to=t['to'],
                   nm=t['nm'], mi=t['road_mi_est'], hrtxt=fmt_hr(t['drive_hr_est']),
                   etd=fmt_clock(t['etd'], tz_off, tz_label), eta=fmt_clock(t['eta'], tz_off, tz_label))

    transit_pieces = [transit_strip(t) for t in report['transits']]

    # Interleave forward transit strips between site panels, then append
    # the return-leg strips (if any) after the last panel.
    body = ""
    for i, p in enumerate(panels):
        body += p
        if i < len(transit_pieces):
            body += transit_pieces[i]
    body += "".join(transit_strip(t) for t in report.get('return_transits') or [])

    sortie_html = ""
    if report.get('transits') or report.get('return_transits'):
        sortie_html = """
<div class="gtm-sortie">Estimated start {start} &bull; total transit (out + return, {hrtxt}) --
  excludes time on station at each site, which isn't modeled here &bull; estimated return to {first} by {ret}.</div>
""".format(start=fmt_clock(report['start_time'], tz_off, tz_label), hrtxt=fmt_hr(report['total_transit_hr']),
            first=report['sites'][0]['name'], ret=fmt_clock(report['sortie_return_eta'], tz_off, tz_label))

    return """
<div class="gtm-banner">Real RRFS cycle {cycle} &bull; generated {gen}Z &bull; PM2.5 and lightning proximity are
  CURRENT observations held flat across the window (no forecast source for either exists in WxCOP today) --
  every other value (temp/wind/sky/precip/WBGT/DA-PA, and any active Watch/Warning/Advisory) is the real
  RRFS-driven forecast for that block's actual time.</div>{sortie}
<div class="gtm-root">
{body}
</div>
<div class="gtm-footnote">
GREEN = no constraint active &bull; YELLOW = caution, monitor &bull; RED = stand-down / shelter trigger for that category.
GROUND OPS = worst of Wind / Precip / active Watch-Warning-Advisory (mobility &amp; operational safety).
PERSONNEL = worst of Cold or Heat stress (CAPR 60-2 &sect;2.6.13/14) / Lightning proximity (DAFMAN 91-203 &sect;3.2-3.3, within 10 NM, current obs) / Air quality (EPA PM2.5 AQI, current obs).
</div>""".format(cycle=cycle_str, gen=report['generated_at'].strftime('%Y-%m-%d %H:%M'), body=body, sortie=sortie_html)


# ---------------------------------------------------------------------------
# PPTX export -- AF-Weather SWO-briefing visual grammar, Tufte-informed
# light palette per Gerry's 2026-12-03 review of the concept mockup.
# ---------------------------------------------------------------------------
NO_GRID_STYLE_ID = "{5940675A-B579-460E-94D1-54222C63F5DA}"
PPTX_BG = "faf9f6"
PPTX_PANEL = "e9e6df"
PPTX_ACCENT = "2c5f41"  # harmonized with the real MEF page's CAP-green branding
PPTX_TEXT = "1a1a2e"
PPTX_MUTED = "5a5648"
CHIP_TEXT = {"GREEN": "ffffff", "YELLOW": "1a1a2e", "RED": "ffffff", "UNKNOWN": "444444"}
RANK = {"GREEN": 0, "YELLOW": 1, "RED": 2, "UNKNOWN": 0}


def day_summary(site, tz_offset_hours):
    """Aggregate a site's blocks to one worst-case row per LOCAL day, for
    the PPTX detail slide (per-day, not per-6hr-block, to fit a slide)."""
    out = []
    for label, blks in group_by_day(site['blocks'], tz_offset_hours):
        temps = [b['tmp_c'] for b in blks if b['tmp_c'] is not None]
        feels = [(b['wc_c'] if b['wc_c'] is not None else b['hi_c']) for b in blks
                 if (b['wc_c'] is not None or b['hi_c'] is not None)]
        winds = [(b['wspd_kt'], b['wgst_kt']) for b in blks if b['wspd_kt'] is not None]
        skies = [b['sky_ft'] for b in blks if b['sky_ft'] is not None]
        viss = [b['vis_sm'] for b in blks if b['vis_sm'] is not None]
        conds = {cond_label(b['ptype'], b['sky_ft']) for b in blks if b['has_data']}
        go_worst = max(blks, key=lambda b: RANK[b['ground_ops']])
        pers_worst = max(blks, key=lambda b: RANK[b['personnel']])
        out.append({
            'label': label,
            'tmin': min(temps) if temps else None, 'tmax': max(temps) if temps else None,
            'feel_min': min(feels) if feels else None, 'feel_max': max(feels) if feels else None,
            'wind_max': max(winds, key=lambda w: (w[1] or w[0])) if winds else None,
            'sky_min': min(skies) if skies else None, 'vis_min': min(viss) if viss else None,
            'cond': ' / '.join(sorted(conds)) if conds else 'N/A',
            'go_color': go_worst['ground_ops'], 'go_drivers': sorted(set(go_worst['go_drivers'])),
            'pers_color': pers_worst['personnel'], 'pers_drivers': sorted(set(pers_worst['p_drivers'])),
        })
    return out


def render_pptx(report, path, title='CAP GROUND TEAM ACTIVITIES MEF', subtitle=''):
    """Writes a .pptx briefing package to `path` -- title slide, mission-flow
    slide, one detail slide per site. Matches the AF Weather SWO-briefing
    grammar Gerry referenced, for group briefings and for the ground
    leader to carry."""
    from pptx import Presentation
    from pptx.util import Inches, Pt, Emu
    from pptx.dml.color import RGBColor
    from pptx.enum.text import PP_ALIGN, MSO_ANCHOR
    from pptx.enum.shapes import MSO_SHAPE

    def hx(h):
        return RGBColor.from_string(h)

    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank = prs.slide_layouts[6]
    tz_off, tz_label = report['tz_offset_hours'], report['tz_label']

    def add_rect(slide, l, t, w, h, fill_hex, line_hex=None):
        box = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, l, t, w, h)
        box.fill.solid()
        box.fill.fore_color.rgb = hx(fill_hex)
        if line_hex:
            box.line.color.rgb = hx(line_hex)
            box.line.width = Pt(0.75)
        else:
            box.line.fill.background()
        box.shadow.inherit = False
        return box

    def add_text(slide, l, t, w, h, text, size=18, bold=False, color=PPTX_TEXT, align=PP_ALIGN.LEFT, font='Arial'):
        tb = slide.shapes.add_textbox(l, t, w, h)
        tf = tb.text_frame
        tf.word_wrap = True
        p = tf.paragraphs[0]
        p.alignment = align
        run = p.add_run()
        run.text = text
        run.font.size = Pt(size)
        run.font.bold = bold
        run.font.color.rgb = hx(color)
        run.font.name = font
        return tb

    def set_cell(cell, lines, size=16, bold=False, color=PPTX_TEXT, fill=None, align=PP_ALIGN.CENTER):
        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
        if fill:
            cell.fill.solid()
            cell.fill.fore_color.rgb = hx(fill)
        else:
            cell.fill.solid()
            cell.fill.fore_color.rgb = hx(PPTX_BG)
        tf = cell.text_frame
        tf.clear()
        tf.word_wrap = True
        for i, line in enumerate(lines if isinstance(lines, (list, tuple)) else [lines]):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.alignment = align
            run = p.add_run()
            run.text = line
            run.font.size = Pt(size)
            run.font.bold = bold
            run.font.color.rgb = hx(color)
            run.font.name = 'Arial'

    # -- Title slide --
    s = prs.slides.add_slide(blank)
    add_rect(s, 0, 0, prs.slide_width, prs.slide_height, PPTX_BG)
    add_rect(s, 0, Inches(2.6), prs.slide_width, Inches(1.5), PPTX_ACCENT)
    add_text(s, Inches(0.7), Inches(2.75), Inches(12), Inches(1.1), title, size=44, bold=True,
              color='ffffff', align=PP_ALIGN.CENTER)
    if subtitle:
        add_text(s, Inches(0.7), Inches(4.3), Inches(12), Inches(0.6), subtitle, size=22,
                  color=PPTX_MUTED, align=PP_ALIGN.CENTER)
    add_text(s, Inches(0.7), Inches(4.9), Inches(12), Inches(0.5),
              'RRFS cycle %s %sZ  |  Generated %s  |  Times %s' % (
                  report['cycle'][0], report['cycle'][1],
                  report['generated_at'].strftime('%Y-%m-%d %H:%M UTC'), tz_label),
              size=16, color=PPTX_MUTED, align=PP_ALIGN.CENTER)
    add_text(s, Inches(0.7), Inches(6.6), Inches(12), Inches(0.6),
              'PM2.5 and lightning proximity are current observations held flat across the window '
              '(no forecast source for either exists today). All other values are the real RRFS forecast.',
              size=12, color=PPTX_MUTED, align=PP_ALIGN.CENTER)
    if report.get('transits') or report.get('return_transits'):
        add_text(s, Inches(0.7), Inches(5.35), Inches(12), Inches(0.5),
                  'Est. start %s  |  Total transit (out + return): %s  |  Est. return by %s' % (
                      fmt_clock(report['start_time'], tz_off, tz_label), fmt_hr(report['total_transit_hr']),
                      fmt_clock(report['sortie_return_eta'], tz_off, tz_label)),
                  size=14, color=PPTX_MUTED, align=PP_ALIGN.CENTER)

    # -- Mission flow slide --
    s = prs.slides.add_slide(blank)
    add_rect(s, 0, 0, prs.slide_width, prs.slide_height, PPTX_BG)
    add_text(s, Inches(0.5), Inches(0.3), Inches(12), Inches(0.6), 'DEPLOYMENT CHAIN', size=26, bold=True,
              color=PPTX_TEXT)
    n = len(report['sites'])
    box_w = Inches(3.3)
    gap = (prs.slide_width - box_w * n - Inches(1.0)) / max(n - 1, 1) if n > 1 else Inches(0)
    x = Inches(0.5)
    y = Inches(2.6)
    site_accents = ["4aa3e0", "b490e0", "e08a4a", "5ab07a", "c4507a"]
    for i, site in enumerate(report['sites']):
        box = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, box_w, Inches(2.0))
        box.fill.solid()
        box.fill.fore_color.rgb = hx(PPTX_PANEL)
        box.line.color.rgb = hx(site_accents[i % len(site_accents)])
        box.line.width = Pt(3)
        box.shadow.inherit = False
        tf = box.text_frame
        tf.word_wrap = True
        tf.margin_left = tf.margin_right = Inches(0.15)
        p0 = tf.paragraphs[0]
        p0.alignment = PP_ALIGN.CENTER
        r0 = p0.add_run()
        r0.text = site['name']
        r0.font.size = Pt(18)
        r0.font.bold = True
        r0.font.color.rgb = hx(PPTX_TEXT)
        p1 = tf.add_paragraph()
        p1.alignment = PP_ALIGN.CENTER
        r1 = p1.add_run()
        r1.text = site.get('role', '')
        r1.font.size = Pt(14)
        r1.font.color.rgb = hx(PPTX_MUTED)
        if i < n - 1:
            arrow = s.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, x + box_w, y + Inches(0.7), gap, Inches(0.6))
            arrow.fill.solid()
            arrow.fill.fore_color.rgb = hx(PPTX_ACCENT)
            arrow.line.fill.background()
            arrow.shadow.inherit = False
            t = report['transits'][i]
            add_text(s, x + box_w, y + Inches(1.4), gap, Inches(1.0),
                      '%.0f nm, ~%s drive\nDepart %s / Arrive %s' % (
                          t['nm'], fmt_hr(t['drive_hr_est']),
                          fmt_clock(t['etd'], tz_off, tz_label), fmt_clock(t['eta'], tz_off, tz_label)),
                      size=11, color=PPTX_MUTED, align=PP_ALIGN.CENTER)
        x = x + box_w + gap

    if report.get('return_transits'):
        total_return_hr = sum(t['drive_hr_est'] for t in report['return_transits'])
        add_text(s, Inches(0.5), Inches(5.0), prs.slide_width - Inches(1.0), Inches(0.5),
                  'Return to %s (retrace route): ~%s drive, est. arrival %s' % (
                      report['sites'][0]['name'], fmt_hr(total_return_hr),
                      fmt_clock(report['sortie_return_eta'], tz_off, tz_label)),
                  size=16, bold=True, color=PPTX_ACCENT, align=PP_ALIGN.CENTER)

    # -- Per-site detail slides --
    ROW_LABELS = ["", "Conditions", "Temp / Feels (F)", "Wind (kt)", "Sky / Vis", "PM2.5 (ug/m3)",
                  "GROUND OPS", "PERSONNEL"]
    for site in report['sites']:
        days = day_summary(site, tz_off)
        s = prs.slides.add_slide(blank)
        add_rect(s, 0, 0, prs.slide_width, prs.slide_height, PPTX_BG)
        title_base, _, paren = site['name'].partition(' (')
        add_text(s, Inches(0.5), Inches(0.25), Inches(12.3), Inches(0.7), title_base.upper(),
                  size=28, bold=True, color=PPTX_TEXT)
        sub = site.get('role', '')
        if paren:
            sub += '  (' + paren
        sub += '  |  Elev %d ft  |  %.4f, %.4f' % (site['elev_ft'], site['lat'], site['lon'])
        add_text(s, Inches(0.5), Inches(0.85), Inches(12.3), Inches(0.5), sub, size=15, color=PPTX_MUTED)

        n_days = len(days)
        n_cols = n_days + 1
        tbl_left, tbl_top = Inches(0.4), Inches(1.55)
        tbl_w, tbl_h = Inches(12.5), Inches(4.7)
        gframe = s.shapes.add_table(len(ROW_LABELS), n_cols, tbl_left, tbl_top, tbl_w, tbl_h)
        table = gframe.table
        table._tbl.tblPr.set("tableStyleId", NO_GRID_STYLE_ID)
        table.columns[0].width = Inches(1.9)
        other_w = int((tbl_w - Inches(1.9)) / n_days)
        for c in range(1, n_cols):
            table.columns[c].width = Emu(other_w)

        for r, label in enumerate(ROW_LABELS):
            set_cell(table.cell(r, 0), label, size=14, bold=True, color=PPTX_TEXT, fill=PPTX_PANEL,
                     align=PP_ALIGN.LEFT)
        for c, d in enumerate(days, start=1):
            set_cell(table.cell(0, c), d['label'], size=15, bold=True, color='ffffff', fill=PPTX_ACCENT)
            set_cell(table.cell(1, c), d['cond'], size=13)
            tmin_f = round(d['tmin'] * 9 / 5 + 32) if d['tmin'] is not None else None
            tmax_f = round(d['tmax'] * 9 / 5 + 32) if d['tmax'] is not None else None
            fmin_f = round(d['feel_min'] * 9 / 5 + 32) if d['feel_min'] is not None else None
            fmax_f = round(d['feel_max'] * 9 / 5 + 32) if d['feel_max'] is not None else None
            temp_lines = [("%d-%d" % (tmin_f, tmax_f)) if tmin_f is not None else "N/A",
                          ("Feels %d-%d" % (fmin_f, fmax_f)) if fmin_f is not None else ""]
            set_cell(table.cell(2, c), temp_lines, size=13)
            if d['wind_max']:
                wmax, gmax = d['wind_max']
                wind_txt = "%d kt" % round(wmax) + (" G%d" % round(gmax) if gmax else "")
            else:
                wind_txt = "N/A"
            set_cell(table.cell(3, c), wind_txt, size=13)
            sky_txt = (("%d ft" % round(d['sky_min'])) if d['sky_min'] is not None else "No CIG")
            vis_txt = (("%.1f SM" % d['vis_min']) if d['vis_min'] is not None else "N/A")
            set_cell(table.cell(4, c), "%s / %s" % (sky_txt, vis_txt), size=12)
            pm25_txt = ("%.1f" % site['pm25']) if site['pm25'] is not None else "N/A"
            set_cell(table.cell(5, c), pm25_txt, size=13)
            go_lines = [d['go_color']] + ([" ".join(d['go_drivers'])] if d['go_drivers'] else [])
            set_cell(table.cell(6, c), go_lines, size=15, bold=True,
                     color=CHIP_TEXT.get(d['go_color'], '444444'), fill=CHIP.get(d['go_color'], '#666').lstrip('#'))
            pers_lines = [d['pers_color']] + ([" ".join(d['pers_drivers'])] if d['pers_drivers'] else [])
            set_cell(table.cell(7, c), pers_lines, size=15, bold=True,
                     color=CHIP_TEXT.get(d['pers_color'], '444444'), fill=CHIP.get(d['pers_color'], '#666').lstrip('#'))

        used = set()
        for d in days:
            used.update(d['go_drivers'])
            used.update(d['pers_drivers'])
        legend = '   '.join('%s = %s' % (c, DRIVER_NAMES[c]) for c in
                             ["W", "P", "WWA", "CS", "H", "TS", "AQ"] if c in used)
        foot = "PM2.5/lightning = current obs, held flat across window.  " + legend
        add_text(s, Inches(0.4), Inches(6.5), Inches(12.5), Inches(0.7), foot, size=13, color=PPTX_MUTED)

    prs.save(path)
