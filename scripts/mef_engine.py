"""
mef_engine.py -- Mission Execution Forecast (MEF) generation engine for WxCOP.

Ported 2026-12-02 from Gerry's laptop prototype rpp_mef.py (dated
2026-11-28, found in ~gerry/CAP/Weather/WxCOP/MEF/Laptop_Code/): deterministic,
TAF/METAR-text-driven CAPR 70-10 release-level evaluation. No LLM, no model
grids feed the release logic directly -- every GO/CAUTION/NO-GO value is
computed from parsed TAF/METAR text against a criteria profile. Nothing in
the status logic is generated prose.

Adapted for WxCOP, not the laptop's flat-file/TOML approach:
  - TAF/METAR text comes from the live DB (observations.taf /
    observations.metar) when a real official TAF exists for a field.
    Checked and confirmed empty for every RPP/KDTO cluster field as of
    2026-12-02 -- NWS doesn't issue TAFs for small GA fields, and the
    AF-TAF tables (kq_associations/kq_stations) are empty too. So in
    practice almost every field falls through to:
  - the RRFS-model synthetic TAF text generator
    (scripts/mission_taf_extract.py), which was built 2026-09-21
    *specifically* to be scraped by this kind of engine (see its own
    docstring) -- it already emits real ICAO-TAF-grammar text
    (FM-group sequencing, WIND/VIS/WX/SKY groups), so no adapter layer
    is needed between the two.
  - Runway/crosswind geometry comes from observations.runways (real
    OurAirports-sourced TRUE headings: le_heading_degt/he_heading_degt)
    -- no magnetic-variation guess needed, unlike the laptop prototype's
    TOML "VERIFY" placeholders. METAR/TAF wind direction is already
    true-referenced, so the comparison is direct.
  - Missions are plain dicts built from named presets (mef_clusters.py)
    or an ad hoc MISSION form -- no TOML mission-profile files to manage.

Everything in the TAF/METAR grammar parser, the hour-by-hour evaluation
(FM/BECMG/TEMPO/PROB30/40 handling), PA/DA, sun times and the report/
renderer structure is carried over unchanged from the laptop prototype --
that logic is self-contained, already regulation-cited and already
tested; only data access and mission representation changed.
"""
import html as _html
import json
import math
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

UTC = timezone.utc
HERE = Path(__file__).resolve().parent
ARCHIVE_DIR = Path(os.environ.get("MEF_ARCHIVE", "/var/www/cap_winds_app/data/mef_archive"))
CRITERIA_FILE = HERE / "mef_criteria.toml"

sys.path.insert(0, str(HERE.parent))
from db_config import get_connection  # noqa: E402
from scripts import terrain_elevation  # noqa: E402

VERSION = "0.1-wxcop"
RANK = {"GREEN": 0, "YELLOW": 1, "RED": 2}
AUTH = {"GREEN": "FRO", "YELLOW": "SFRO", "RED": "Wing CC/CD/DO or CAP/DO"}
ICAO_RE = re.compile(r"^[A-Z0-9]{3,4}$")

# ----------------------------------------------------------------------------
# Token parsing (shared by TAF and METAR) -- unchanged from rpp_mef.py
# ----------------------------------------------------------------------------
WX_CODES = {"MI", "PR", "BC", "DR", "BL", "SH", "TS", "FZ", "DZ", "RA", "SN", "SG",
            "IC", "PL", "GR", "GS", "UP", "BR", "FG", "FU", "VA", "DU", "SA", "HZ",
            "PY", "PO", "SQ", "FC", "SS", "DS"}
WIND_RE = re.compile(r"^(VRB|\d{3})(\d{2,3})(?:G(\d{2,3}))?KT$")
CLD_RE = re.compile(r"^(FEW|SCT|BKN|OVC)(\d{3})(?:CB|TCU)?$")
VV_RE = re.compile(r"^VV(\d{3})$")
VIS_SM_RE = re.compile(r"^(M|P)?(\d{1,2})SM$")
VIS_FR_RE = re.compile(r"^(M)?(\d)/(\d)SM$")
WS_RE = re.compile(r"^WS(\d{3})/(\d{3})(\d{2,3})KT$")
QNH_RE = re.compile(r"^QNH(\d{4})INS$")
ALT_RE = re.compile(r"^A(\d{4})$")
HPA_RE = re.compile(r"^Q(\d{4})$")
TEMP_RE = re.compile(r"^(M?\d{2})/(M?\d{2})?$")


def parse_wx(tok):
    m = re.match(r"^(\+|-|VC)?([A-Z]{2,12})$", tok)
    if not m or len(m.group(2)) % 2:
        return None
    body = m.group(2)
    codes = [body[i:i + 2] for i in range(0, len(body), 2)]
    return codes if all(c in WX_CODES for c in codes) else None


def _t(s):
    return -int(s[1:]) if s.startswith("M") else int(s)


def parse_elements(toks):
    """Parse weather elements out of a token list. Only elements present are returned."""
    el = {}
    clouds, wx = [], []
    have_cld = have_wx = False
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "WND":
            i += 4
            continue
        m = WIND_RE.match(t)
        if m:
            el["wdir"] = None if m.group(1) == "VRB" else int(m.group(1))
            el["wspd"] = int(m.group(2))
            el["wgst"] = int(m.group(3)) if m.group(3) else None
            i += 1
            continue
        m = VIS_SM_RE.match(t)
        if m:
            el["vis"] = float(m.group(2))
            i += 1
            continue
        m = VIS_FR_RE.match(t)
        if m:
            el["vis"] = int(m.group(2)) / int(m.group(3))
            i += 1
            continue
        if re.match(r"^\d$", t) and i + 1 < len(toks) and VIS_FR_RE.match(toks[i + 1]):
            f = VIS_FR_RE.match(toks[i + 1])
            el["vis"] = int(t) + int(f.group(2)) / int(f.group(3))
            i += 2
            continue
        if re.match(r"^\d{4}$", t):
            el["vis"] = round(int(t) / 1609.34, 2)
            i += 1
            continue
        if t == "CAVOK":
            el["vis"] = 10.0
            have_cld = True
            have_wx = True
            i += 1
            continue
        m = CLD_RE.match(t)
        if m:
            clouds.append((m.group(1), int(m.group(2)) * 100))
            have_cld = True
            i += 1
            continue
        m = VV_RE.match(t)
        if m:
            clouds.append(("VV", int(m.group(1)) * 100))
            have_cld = True
            i += 1
            continue
        if t in ("SKC", "CLR", "NSC"):
            have_cld = True
            i += 1
            continue
        if t == "NSW":
            have_wx = True
            i += 1
            continue
        m = WS_RE.match(t)
        if m:
            el["ws"] = {"hgt_ft": int(m.group(1)) * 100, "txt": t}
            i += 1
            continue
        m = QNH_RE.match(t)
        if m:
            el["alt"] = int(m.group(1)) / 100.0
            i += 1
            continue
        m = ALT_RE.match(t)
        if m:
            el["alt"] = int(m.group(1)) / 100.0
            i += 1
            continue
        m = HPA_RE.match(t)
        if m:
            el["alt"] = round(int(m.group(1)) * 0.02953, 2)
            i += 1
            continue
        m = TEMP_RE.match(t)
        if m:
            el["temp_c"] = _t(m.group(1))
            i += 1
            continue
        codes = parse_wx(t)
        if codes:
            wx.extend(codes)
            have_wx = True
        i += 1
    if have_cld:
        el["clouds"] = clouds
    if have_wx:
        el["wx"] = wx
    return el


# ----------------------------------------------------------------------------
# Time helpers -- unchanged from rpp_mef.py
# ----------------------------------------------------------------------------
def _month_shift(y, m, off):
    m += off
    if m == 0:
        return y - 1, 12
    if m == 13:
        return y + 1, 1
    return y, m


def resolve_near(ref, day, hour, minute):
    best = None
    for off in (0, -1, 1):
        y, m = _month_shift(ref.year, ref.month, off)
        try:
            d = datetime(y, m, day, hour, minute, tzinfo=UTC)
        except ValueError:
            continue
        if best is None or abs(d - ref) < abs(best - ref):
            best = d
    if best is None:
        raise ValueError("bad day")
    return best


def resolve_after(base, day, hour, minute=0):
    add = 0
    if hour == 24:
        hour, add = 0, 1
    for off in (0, 1, -1):
        y, m = _month_shift(base.year, base.month, off)
        try:
            d = datetime(y, m, day, hour, minute, tzinfo=UTC) + timedelta(days=add)
        except ValueError:
            continue
        if base - timedelta(hours=6) <= d <= base + timedelta(days=35):
            return d
    raise ValueError("cannot resolve %s %s" % (day, hour))


def zfmt(dt):
    return dt.strftime("%d%H%MZ")


# ----------------------------------------------------------------------------
# TAF parsing and timeline -- unchanged from rpp_mef.py
# ----------------------------------------------------------------------------
MARK_RE = re.compile(r"^(FM\d{6}|BECMG|TEMPO|PROB30|PROB40)$")
PERIOD_RE = re.compile(r"^(\d{2})(\d{2})/(\d{2})(\d{2})$")


def parse_taf(text, ref):
    toks = text.replace("=", " ").split()
    while toks and toks[0] in ("TAF", "AMD", "COR", "RTD"):
        toks.pop(0)
    if not toks or not ICAO_RE.match(toks[0]):
        raise ValueError("TAF: no station")
    station = toks.pop(0)
    while toks and toks[0] in ("AMD", "COR", "RTD"):
        toks.pop(0)
    m = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", toks[0]) if toks else None
    if not m:
        raise ValueError("TAF: no issue time")
    toks.pop(0)
    issued = resolve_near(ref, int(m.group(1)), int(m.group(2)), int(m.group(3)))
    m = PERIOD_RE.match(toks[0]) if toks else None
    if not m:
        raise ValueError("TAF: no valid period")
    toks.pop(0)
    vfrom = resolve_after(issued, int(m.group(1)), int(m.group(2)))
    vto = resolve_after(vfrom, int(m.group(3)), int(m.group(4)))

    groups = []
    cur = {"kind": "BASE", "start": vfrom, "end": vto, "toks": [], "label": "BASE"}
    groups.append(cur)
    txtn = []
    i = 0
    while i < len(toks):
        t = toks[i]
        if t == "RMK":
            break
        mk = MARK_RE.match(t)
        if mk:
            if t.startswith("FM"):
                st = resolve_after(vfrom, int(t[2:4]), int(t[4:6]), int(t[6:8]))
                cur = {"kind": "FM", "start": st, "end": vto, "toks": [], "label": t}
                i += 1
            else:
                kind = t
                label = t
                i += 1
                if kind.startswith("PROB") and i < len(toks) and toks[i] == "TEMPO":
                    label = t + " TEMPO"
                    i += 1
                pm = PERIOD_RE.match(toks[i]) if i < len(toks) else None
                if not pm:
                    raise ValueError("TAF: group %s without period" % t)
                s = resolve_after(vfrom, int(pm.group(1)), int(pm.group(2)))
                e = resolve_after(s, int(pm.group(3)), int(pm.group(4)))
                i += 1
                cur = {"kind": "BECMG" if kind == "BECMG" else "TEMPO", "start": s, "end": e,
                       "toks": [], "label": label + " " + toks[i - 1]}
                if kind.startswith("PROB"):
                    cur["prob"] = int(kind[4:])
            groups.append(cur)
            continue
        tx = re.match(r"^T([XN])(M?\d{2})/(\d{2})(\d{2})Z$", t)
        if tx:
            when = resolve_after(vfrom, int(tx.group(3)), int(tx.group(4)))
            txtn.append((when, _t(tx.group(2)), tx.group(1)))
        else:
            cur["toks"].append(t)
        i += 1
    for g in groups:
        g["el"] = parse_elements(g.pop("toks"))
    txtn.sort()
    return {"station": station, "issued": issued, "valid_from": vfrom, "valid_to": vto,
            "groups": groups, "txtn": txtn}


def merge(state, el, full):
    new = {} if full else dict(state)
    if full and "alt" in state:
        new["alt"] = state["alt"]
    new.update(el)
    return new


def state_at(taf, t):
    events = []
    for g in taf["groups"]:
        if g["kind"] in ("BASE", "FM"):
            events.append((g["start"], 0, g))
        elif g["kind"] == "BECMG":
            events.append((g["end"], 1, g))
    events.sort(key=lambda e: (e[0], e[1]))
    state = {}
    for ts, _, g in events:
        if ts <= t:
            state = merge(state, g["el"], g["kind"] in ("BASE", "FM"))
    trans = [g for g in taf["groups"] if g["kind"] == "BECMG" and g["start"] <= t < g["end"]]
    return state, trans


def parse_metar(text, ref):
    toks = text.replace("=", " ").split()
    while toks and toks[0] in ("METAR", "SPECI"):
        toks.pop(0)
    if not toks:
        raise ValueError("empty METAR")
    station = toks.pop(0)
    obs = None
    body = []
    for t in toks:
        if t == "RMK":
            break
        m = re.match(r"^(\d{2})(\d{2})(\d{2})Z$", t)
        if m and obs is None:
            obs = resolve_near(ref, int(m.group(1)), int(m.group(2)), int(m.group(3)))
            continue
        body.append(t)
    el = parse_elements([b for b in body if b not in ("AUTO", "COR")])
    return {"station": station, "obs": obs, "state": el}


# ----------------------------------------------------------------------------
# Evaluation -- unchanged from rpp_mef.py except crosswind() (see below)
# ----------------------------------------------------------------------------
def ceiling_of(clouds):
    best = None
    for cov, base in clouds or []:
        if cov in ("BKN", "OVC", "VV") and (best is None or base < best[1]):
            best = (cov, base)
    return best


def flight_cat(vis, ceil_ft):
    v = 99 if vis is None else vis
    c = 99999 if ceil_ft is None else ceil_ft
    if v < 1 or c < 500:
        return "LIFR"
    if v < 3 or c < 1000:
        return "IFR"
    if v <= 5 or c <= 3000:
        return "MVFR"
    return "VFR"


def crosswind(wdir, spd, site):
    """Return (xw_kt, runway_end_text). Best (lowest-crosswind) runway.
    site['runways'] entries carry TRUE headings straight from
    observations.runways (le_heading_degt/he_heading_degt) -- METAR/TAF
    wind direction is also true-referenced, so no magnetic-variation
    conversion is needed here (unlike the laptop prototype, which worked
    from magnetic runway numbers and a per-field guessed mag_var_deg)."""
    rwys = site.get("runways") or []
    if not rwys or spd is None:
        return None, None
    if spd == 0:
        return 0.0, None
    if wdir is None:
        return float(spd), None
    best = None
    for rw in rwys:
        ang = math.radians(wdir - rw["true_hdg"])
        xw = abs(spd * math.sin(ang))
        if best is None or xw < best[0]:
            best = (xw, rw["id"])
    return best[0], "RWY " + best[1]


def evaluate(state, site, crit):
    """Release level from CAPR 70-10 limits (GREEN/YELLOW/RED) plus advisory watch flags."""
    vis = state.get("vis")
    cl = ceiling_of(state.get("clouds"))
    ceil_ft = cl[1] if cl else None
    ceil_txt = ("%s%03d" % (cl[0], cl[1] // 100)) if cl else "UNL"
    spd, gst = state.get("wspd"), state.get("wgst")
    wmax = None if spd is None else (max(spd, gst or 0) if crit.get("wind_uses_gust", True) else spd)
    wdir = state.get("wdir")
    xw, rwy = crosswind(wdir, wmax, site)
    wx = state.get("wx", [])
    ws = state.get("ws")
    cites = crit.get("cites", {})
    level = ["GREEN"]
    drivers, watch = [], []

    def hit(lv, text, cite=""):
        if RANK[lv] > RANK[level[0]]:
            level[0] = lv
        d = "%s: %s%s" % (lv, text, (" (%s)" % cite) if cite else "")
        if d not in drivers:
            drivers.append(d)

    for c in wx:
        if c in crit.get("wx_nogo", []):
            hit("RED", "wx %s" % "".join(wx), cites.get("ice" if c == "FZ" else "conv", ""))
            break
    if wmax is not None and wmax > crit["wind_max_kt"]:
        if crit.get("afam"):
            hit("RED", "wind %d kt > %d incl. gusts, AFAM not authorized by the draft (CAP/DO decision)" % (wmax, crit["wind_max_kt"]), cites.get("wind", ""))
        else:
            hit("RED", "wind %d kt > %d: SFRO + Wing CC/CD/DO concurrence" % (wmax, crit["wind_max_kt"]), cites.get("wind", ""))
    if xw is not None and xw > crit["xwind_max_kt"]:
        hit("RED", "xwind %.1f kt > %d (CAP/DO decision)" % (xw, crit["xwind_max_kt"]), cites.get("xwind", ""))
    if crit.get("solo_pilot") and ((xw is not None and xw > 10) or (wmax is not None and wmax > 20)):
        hit("RED", "solo limits: xwind >10 kt or wind incl. gusts >20 kt (draft gives no waiver; CAP/DO decision)", cites.get("solo", ""))
    if crit.get("ifr_release_possible"):
        def low(v, lim):
            return v is not None and v < lim
        if low(vis, crit["sfro_min_vis_sm"]) or low(ceil_ft, crit["sfro_min_ceiling_ft"]):
            hit("RED", "below %d-%g (vis %s, ceiling %s): Wing CC/CD/DO, down to FAA minimums" %
                (crit["sfro_min_ceiling_ft"], crit["sfro_min_vis_sm"], fmt_vis(vis, True), ceil_txt), cites.get("ifr_wing", ""))
        elif low(vis, crit["fro_min_vis_sm"]) or low(ceil_ft, crit["fro_min_ceiling_ft"]):
            hit("YELLOW", "below %d-%g (vis %s, ceiling %s): SFRO" %
                (crit["fro_min_ceiling_ft"], crit["fro_min_vis_sm"], fmt_vis(vis, True), ceil_txt), cites.get("ifr_sfro", ""))
    else:
        if vis is not None and vis < crit["vfr_min_vis_sm"]:
            hit("RED", "VFR gate: vis %s < %g SM" % (fmt_vis(vis, True), crit["vfr_min_vis_sm"]), cites.get("vfr_vis", ""))
        if ceil_ft is not None and ceil_ft < crit["vfr_min_ceiling_ft"]:
            hit("RED", "VFR gate: ceiling %s < %d ft" % (ceil_txt, crit["vfr_min_ceiling_ft"]), cites.get("alt_min", ""))
    if wmax is not None and wmax >= crit.get("advisory_wind_ge", 999):
        watch.append("WIND")
    if xw is not None and xw > crit.get("advisory_xwind_gt", 999):
        watch.append("XW")
    if vis is not None and vis < crit.get("advisory_vis_lt", 0):
        watch.append("VIS")
    if ceil_ft is not None and ceil_ft < crit.get("advisory_ceil_lt", 0):
        watch.append("CIG")
    if any(c in crit.get("advisory_wx", []) for c in wx):
        watch.append("WX")
    if ws and ws["hgt_ft"] <= crit.get("advisory_llws_below_ft", 1000):
        watch.append("LLWS")
    return {"vis": vis, "ceil_ft": ceil_ft, "ceil_txt": ceil_txt, "wdir": wdir, "wspd": spd,
            "wgst": gst, "xw": xw, "rwy": rwy, "wx": list(wx), "ws": ws, "wmax": wmax,
            "status": level[0], "drivers": drivers, "watch": watch,
            "cat": flight_cat(vis, ceil_ft), "alt": state.get("alt")}


def worse(a, b):
    return b if RANK[b] > RANK[a] else a


def aggregate(evs):
    out = dict(evs[0])
    out["drivers"] = list(evs[0]["drivers"])
    out["watch"] = list(evs[0]["watch"])
    for e in evs[1:]:
        out["status"] = worse(out["status"], e["status"])
        for d in e["drivers"]:
            if d not in out["drivers"]:
                out["drivers"].append(d)
        for w in e["watch"]:
            if w not in out["watch"]:
                out["watch"].append(w)
        if e["vis"] is not None and (out["vis"] is None or e["vis"] < out["vis"]):
            out["vis"] = e["vis"]
        if e["ceil_ft"] is not None and (out["ceil_ft"] is None or e["ceil_ft"] < out["ceil_ft"]):
            out["ceil_ft"], out["ceil_txt"] = e["ceil_ft"], e["ceil_txt"]
        if (e["wspd"] or 0) >= (out["wspd"] or 0) and (e["wgst"] or 0) >= (out["wgst"] or 0):
            out["wdir"], out["wspd"], out["wgst"] = e["wdir"], e["wspd"], e["wgst"]
        if (e["wmax"] or 0) > (out["wmax"] or 0):
            out["wmax"] = e["wmax"]
        if (e["xw"] or 0) > (out["xw"] or 0):
            out["xw"], out["rwy"] = e["xw"], e["rwy"]
        for c in e["wx"]:
            if c not in out["wx"]:
                out["wx"].append(c)
        if e["ws"] and not out["ws"]:
            out["ws"] = e["ws"]
    out["cat"] = flight_cat(out["vis"], out["ceil_ft"])
    return out


def eval_hour(taf, t0, site, crit):
    t1 = t0 + timedelta(hours=1)
    if t0 < taf["valid_from"] or t0 >= taf["valid_to"]:
        return None
    prev, poss_t, poss_p = [], [], []
    for mins in (0, 20, 40, 59):
        t = t0 + timedelta(minutes=mins)
        st, trans = state_at(taf, t)
        cands = [st] + [merge(st, g["el"], False) for g in trans]
        for c in cands:
            prev.append(evaluate(c, site, crit))
            for g in taf["groups"]:
                if g["kind"] == "TEMPO" and g["start"] < t1 and g["end"] > t0:
                    ev = evaluate(merge(c, g["el"], False), site, crit)
                    if g.get("prob"):
                        poss_p.append((ev, "PROB%d" % g["prob"]))
                    else:
                        poss_t.append((ev, "TEMPO"))
    pv = aggregate(prev)
    res = {"t0": t0, "prev": pv, "tempo": None, "level": pv["status"], "level_drivers": list(pv["drivers"])}
    best = None
    for lst, counts in ((poss_t, True), (poss_p, False)):
        if not lst:
            continue
        pa = aggregate([e for e, _ in lst])
        if RANK[pa["status"]] > RANK[pv["status"]] and (best is None or RANK[pa["status"]] > RANK[best["status"]]):
            best = {"status": pa["status"], "label": lst[0][1], "drivers": pa["drivers"], "counts": counts}
    if best:
        res["tempo"] = best
        if best["counts"]:
            res["level"] = best["status"]
            res["level_drivers"] = res["level_drivers"] + ["TEMPO " + d for d in best["drivers"] if d not in pv["drivers"]]
    return res


# ----------------------------------------------------------------------------
# Temperature / PA / DA / sun -- unchanged from rpp_mef.py
# ----------------------------------------------------------------------------
def temp_at(anchors, t):
    if not anchors:
        return None
    pts = sorted(anchors)
    if t <= pts[0][0]:
        return pts[0][1]
    if t >= pts[-1][0]:
        return pts[-1][1]
    for (t_a, a, _), (t_b, b, _) in zip(pts, pts[1:]):
        if t_a <= t <= t_b:
            f = (t - t_a).total_seconds() / (t_b - t_a).total_seconds()
            return a + (b - a) * (1 - math.cos(math.pi * f)) / 2
    return None


def pa_da(elev, alt, temp_c):
    if alt is None:
        return None, None
    pa = elev + (29.92 - alt) * 1000.0
    if temp_c is None:
        return round(pa), None
    isa = 15.0 - 1.98 * pa / 1000.0
    return round(pa), round(pa + 120.0 * (temp_c - isa))


def sun_times(day, lat, lon):
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    la = math.radians(lat)
    mid = datetime(day.year, day.month, day.day, tzinfo=UTC)
    out = {}
    for key, zen, sign in (("civil_dawn", 96.0, 1), ("sunrise", 90.833, 1),
                           ("sunset", 90.833, -1), ("civil_dusk", 96.0, -1)):
        c = math.cos(math.radians(zen)) / (math.cos(la) * math.cos(decl)) - math.tan(la) * math.tan(decl)
        if abs(c) > 1:
            out[key] = None
            continue
        ha = math.degrees(math.acos(c))
        out[key] = mid + timedelta(minutes=720 - 4 * (lon + sign * ha) - eqt)
    return out


# ----------------------------------------------------------------------------
# Formatting -- unchanged from rpp_mef.py
# ----------------------------------------------------------------------------
def fmt_vis(v, exact=False):
    if v is None:
        return "--"
    if not exact and v >= 6:
        return "P6SM"
    if abs(v - round(v)) < 0.01:
        return "%dSM" % round(v)
    return "%.1fSM" % v


def fmt_wind(wdir, spd, gst):
    if spd is None:
        return "--"
    d = "VRB" if wdir is None else "%03d" % wdir
    g = "G%d" % gst if gst else ""
    return "%s/%02d%s" % (d, spd, g)


def fmt_dtz(dt):
    return dt.strftime("%d %b %Y • %H%MZ")


def hour_detail(h, r, pa=None, da=None):
    """Flatten one eval_hour() result into a flat, JSON-serializable dict
    carrying every element evaluate() computes -- not just the status word
    -- for structured (non-prose) consumers. Built for the ArcGIS Enterprise
    GeoJSON layers (mef_api.py's /geojson routes), which need real per-hour
    wind/vis/ceiling/crosswind detail per site, not just a stoplight color;
    same shape is used for both the primary (which already had an hourly
    list, now enriched) and satellites (which didn't expose one at all)."""
    if r is None:
        return {"hour": h.isoformat(), "status": "UNKNOWN", "drivers": [], "watch": [],
                "cat": None, "wdir": None, "wspd": None, "wgst": None, "xw": None, "rwy": None,
                "vis": None, "ceil_ft": None, "ceil_txt": None, "wx": [], "alt": None,
                "pa": pa, "da": da}
    p = r["prev"]
    return {"hour": h.isoformat(), "status": r["level"], "drivers": r["level_drivers"], "watch": p["watch"],
            "cat": p["cat"], "wdir": p["wdir"], "wspd": p["wspd"], "wgst": p["wgst"], "xw": p["xw"], "rwy": p["rwy"],
            "vis": p["vis"], "ceil_ft": p["ceil_ft"], "ceil_txt": p["ceil_txt"], "wx": list(p["wx"]), "alt": p["alt"],
            "pa": pa, "da": da}


# ----------------------------------------------------------------------------
# Data access -- replaces rpp_mef.py's spool/AWC-only functions with
# DB-first lookups, falling back to the RRFS synthetic-TAF generator.
# ----------------------------------------------------------------------------
_MODEL_TAF_CACHE = {}
_MODEL_TAF_CACHE_S = 900  # 15 min -- the RRFS fetch+decode is expensive


def _db_taf(icao):
    """Real official TAF for this field, from observations.taf, checked in
    the same precedence weather_api.py's /station endpoint uses:
      1. The field's own station_id (ordinary NWS/AWC TAF).
      2. An active observations.kq_associations row for this field -- AF
         Weather (e.g. 15th OWS at Scott AFB for KBAK, 26th OWS at
         Barksdale for KDTO) issues TAFs during RPP/NESA activations under
         a separate KQ placeholder station id tied to the real field, not
         under the field's own ICAO.
      3. Falls through to None (RRFS synthetic TAF) if neither exists --
         confirmed empty for every RPP/KDTO cluster field as of 2026-12-02,
         which is expected outside an actual AF Weather activation; this
         isn't a bug, it's the real fallback case this product was built
         for. If Gerry adds a kq_associations row for an exercise, this
         picks it up automatically with no code change needed."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT raw_text, issue_time FROM observations.taf
                   WHERE station_id = %s ORDER BY issue_time DESC LIMIT 1""", (icao,))
    row = cur.fetchone()
    if row:
        return row[0], "NWS/AWC TAF (DB), issued %sZ" % row[1].strftime("%d%H%M")

    cur.execute("""SELECT kq_station, host_station FROM observations.kq_associations
                   WHERE (kq_station = %s OR host_station = %s)
                     AND valid_from <= NOW() AND (valid_to IS NULL OR valid_to >= NOW())
                   ORDER BY valid_from DESC LIMIT 1""", (icao, icao))
    assoc = cur.fetchone()
    if not assoc:
        return None, None
    kq_station, host_station = assoc
    other = kq_station if icao == host_station else host_station
    cur.execute("""SELECT raw_text, issue_time FROM observations.taf
                   WHERE station_id = %s ORDER BY issue_time DESC LIMIT 1""", (other,))
    row = cur.fetchone()
    if not row:
        return None, None
    return row[0], "AF Weather TAF (KQ %s via %s), issued %sZ" % (kq_station, icao, row[1].strftime("%d%H%M"))


def _model_taf_batch(icaos, now=None, until=None):
    """Synthetic TAF text for a batch of fields with no real TAF, via the
    RRFS model (mission_taf_extract.py). `until` (the mission window's end)
    is passed through so the generated TAF actually covers the mission --
    see mission_taf_extract.mef_target_times(); without it, the model's own
    sparse 3-point 06/14/22Z outlook checkpoints frequently don't overlap
    the mission window at all, which read as "no usable primary TAF" (found
    2026-12-02 testing the RPP/KBAK preset). Cached per (icao-set, until's
    hour) for 15 min -- the RRFS fetch+rasterio decode is the expensive
    part and is shared across every field in one mission/preset, so this
    matters; `until` is part of the key so a later request needing more
    coverage doesn't get served a narrower cached batch."""
    until_naive = until.replace(tzinfo=None) if until and until.tzinfo else until
    key = (tuple(sorted(icaos)), until_naive.replace(minute=0, second=0, microsecond=0) if until_naive else None)
    import time
    hit = _MODEL_TAF_CACHE.get(key)
    if hit and time.time() - hit[0] < _MODEL_TAF_CACHE_S:
        return hit[1]
    from scripts import mission_taf_extract as mte
    airports = {}
    conn = get_connection()
    cur = conn.cursor()
    for icao in icaos:
        cur.execute("""SELECT ST_Y(location::geometry), ST_X(location::geometry)
                       FROM observations.airports WHERE station_id = %s""", (icao,))
        row = cur.fetchone()
        if row and row[0] is not None:
            airports[icao] = (row[0], row[1])
    if not airports:
        return {}
    # mission_taf_extract.py works in naive UTC throughout (its own
    # datetime.now(timezone.utc).replace(tzinfo=None) convention).
    naive_now = now.replace(tzinfo=None) if now and now.tzinfo else now
    _, _, _, tafs = mte.generate_tafs_for(airports, naive_now, until_naive)
    _MODEL_TAF_CACHE[key] = (time.time(), tafs)
    if len(_MODEL_TAF_CACHE) > 20:
        _MODEL_TAF_CACHE.clear()
    return tafs


def get_taf(icao, model_batch):
    """(text, source_label) for one field: real DB TAF first, else the
    pre-fetched RRFS synthetic-TAF batch for this mission's field set."""
    raw, src = _db_taf(icao)
    if raw:
        return raw, src
    raw = model_batch.get(icao)
    if raw and "NO RRFS CYCLE AVAILABLE" not in raw and "NO DATA" not in raw:
        return raw, "RRFS Auto-TAF (unofficial)"
    return None, None


def get_metar(icao, now):
    """Latest real METAR for a field, with its age. observations.metar has
    real data for most cluster fields (confirmed 2026-12-02); a few small
    GA satellites (e.g. KI34, KCEV, KSER, KSWI, K7F3) have never reported."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT raw_text, observation_time FROM observations.metar
                   WHERE station_id = %s ORDER BY observation_time DESC LIMIT 1""", (icao,))
    row = cur.fetchone()
    if not row:
        return None, None
    obs_time = row[1].replace(tzinfo=UTC) if row[1].tzinfo is None else row[1]
    return row[0], obs_time


def get_site_runways(icao):
    """Real TRUE-heading runway ends from observations.runways. Returns
    [{'id': '05', 'true_hdg': 45.0}, ...] -- each physical runway
    contributes both of its landing-direction ends so crosswind() can
    pick whichever end is actually into the wind."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT r.le_ident, r.le_heading_degt, r.he_ident, r.he_heading_degt
                   FROM observations.runways r JOIN observations.airports a ON a.id = r.airport_id
                   WHERE a.station_id = %s AND r.closed = false""", (icao,))
    out = []
    for le_id, le_hdg, he_id, he_hdg in cur.fetchall():
        if le_id and le_hdg is not None:
            out.append({"id": le_id, "true_hdg": float(le_hdg)})
        if he_id and he_hdg is not None:
            out.append({"id": he_id, "true_hdg": float(he_hdg)})
    return out


def get_field_info(icao):
    """(name, elev_ft, lat, lon) from observations.airports."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT name, elevation_ft, ST_Y(location::geometry), ST_X(location::geometry)
                   FROM observations.airports WHERE station_id = %s""", (icao,))
    row = cur.fetchone()
    if not row:
        return None, None, None, None
    return row


# ----------------------------------------------------------------------------
# Mission representation -- plain dicts, no TOML files. Shape matches
# rpp_mef.py's TOML-derived mission dict so build_report() needed no
# structural changes.
# ----------------------------------------------------------------------------
def build_field(icao, name=None):
    db_name, elev_ft, lat, lon = get_field_info(icao)
    return {
        "icao": icao,
        "name": name or db_name or "",
        "elev_ft": elev_ft or 0,
        "lat": lat or 0,
        "lon": lon or 0,
        "runways": get_site_runways(icao),
    }


def resolve_waypoint(ident):
    """A route-leg identifier may be an airport (observations.airports, has
    weather), a NAVAID (nasr.navaids, VOR/NDB/etc -- has a published ground
    elevation but no weather), or a fix/intersection (nasr.fixes -- lat/lon
    only, no published elevation, so its ground elevation comes from an
    SRTM1 point lookup instead -- see terrain_elevation.py). Checked in
    that order, which also matches which ones can carry a real TAF.
    Returns None if the identifier isn't found in any of the three."""
    conn = get_connection()
    cur = conn.cursor()
    cur.execute("""SELECT name, elevation_ft, ST_Y(location::geometry), ST_X(location::geometry)
                   FROM observations.airports WHERE station_id = %s""", (ident,))
    row = cur.fetchone()
    if row:
        name, elev_ft, lat, lon = row
        return {"type": "airport", "id": ident, "name": name or "", "elev_ft": elev_ft, "lat": lat, "lon": lon}
    cur.execute("""SELECT name, nav_type, elevation_ft, ST_Y(geom), ST_X(geom)
                   FROM nasr.navaids WHERE nav_id = %s ORDER BY nav_type LIMIT 1""", (ident,))
    row = cur.fetchone()
    if row:
        name, nav_type, elev_ft, lat, lon = row
        return {"type": "navaid", "id": ident, "name": name or nav_type or "", "nav_type": nav_type,
                "elev_ft": elev_ft, "lat": lat, "lon": lon}
    cur.execute("""SELECT fix_use_code, ST_Y(geom), ST_X(geom)
                   FROM nasr.fixes WHERE fix_id = %s LIMIT 1""", (ident,))
    row = cur.fetchone()
    if row:
        use_code, lat, lon = row
        elev_ft = terrain_elevation.elevation_ft(lat, lon)
        return {"type": "fix", "id": ident, "name": use_code or "intersection", "elev_ft": elev_ft, "lat": lat, "lon": lon}
    return None


_MGRS_CONV = None


def _mgrs():
    global _MGRS_CONV
    if _MGRS_CONV is None:
        import mgrs as mgrs_mod
        _MGRS_CONV = mgrs_mod.MGRS()
    return _MGRS_CONV


def to_mgrs(lat, lon):
    try:
        return _mgrs().toMGRS(lat, lon, MGRSPrecision=5)
    except Exception:
        return None


_GZD_RE = re.compile(r"^(\d{1,2}[A-Za-z])([A-Za-z]{2})(\d+)$")


def to_usng(lat, lon):
    """USNG -- same grid as MGRS (NAD83), spaced per the USNG convention
    'ZONE+BAND SQUARE EASTING NORTHING' instead of MGRS's unbroken string."""
    s = to_mgrs(lat, lon)
    if not s:
        return None
    m = _GZD_RE.match(s)
    if not m:
        return s
    gzd, square, digits = m.groups()
    half = len(digits) // 2
    return "%s %s %s %s" % (gzd, square, digits[:half], digits[half:])


def gc_distance_nm(lat1, lon1, lat2, lon2):
    """Great-circle distance in nautical miles (haversine)."""
    r_nm = 3440.065
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlmb = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlmb / 2) ** 2
    return 2 * r_nm * math.asin(min(1, math.sqrt(a)))


def build_mission(primary_icao, satellite_icaos, mission_id="", mission_name="",
                   header="Civil Air Patrol", product_title="MISSION EXECUTION FORECAST",
                   criteria_name="capr7010_afam", window_start="1300", window_end="2200",
                   syllabus="", program_constraint="", sorties=None, route=None):
    """route, when given, is {"legs": [{"icao","ete_min","onstation_min",
    "altitude_ft","altitude_ref","airspeed_kt"}, ...], "return_ete_min": N,
    "return_airspeed_kt": N} -- an ordered route of flight out of
    primary_icao (home), with a final leg back to primary auto-appended by
    build_report(). "icao" may be an airport, a NAVAID, or a fix/
    intersection identifier (resolve_waypoint() checks all three); only
    airport waypoints carry weather, so the satellite/outlying-fields list
    (and thus TAF/METAR lookups) is derived from the route's own airport
    waypoints, not NAVAIDs/fixes -- those are nav references only."""
    primary = build_field(primary_icao)
    if route and route.get("legs"):
        legs_resolved, route_icaos, seen = [], [], set()
        for leg in route["legs"]:
            wp = resolve_waypoint(leg["icao"]) if leg["icao"] != primary_icao else None
            leg = dict(leg, wp=wp)
            legs_resolved.append(leg)
            if leg["icao"] != primary_icao and leg["icao"] not in seen and wp and wp["type"] == "airport":
                route_icaos.append(leg["icao"])
                seen.add(leg["icao"])
        route = dict(route, legs=legs_resolved)
        satellite_icaos = route_icaos
    sats = [build_field(icao) for icao in satellite_icaos if icao != primary_icao]
    m = {
        "id": mission_id, "name": mission_name, "header": header,
        "product_title": product_title, "_crit_name": criteria_name,
        "teach": False,
        "window": {"start_z": window_start, "end_z": window_end},
        "primary": primary,
        "satellites": sats,
    }
    if syllabus or program_constraint:
        m["narrative"] = {"syllabus": syllabus, "program_constraint": program_constraint}
    if sorties:
        m["sorties"] = sorties
    if route and route.get("legs"):
        m["route"] = route
    return m


def load_criteria(name):
    import tomllib
    with open(CRITERIA_FILE, "rb") as f:
        allc = tomllib.load(f)
    if name not in allc:
        raise ValueError("unknown criteria set %r" % name)
    return allc[name]


# ----------------------------------------------------------------------------
# Report assembly -- adapted from rpp_mef.py's build_report(); DB/model
# data access replaces spool/AWC, mission is a plain dict (not TOML-loaded).
# ----------------------------------------------------------------------------
def worst_of(rows):
    s = "GREEN"
    for r in rows:
        if r:
            s = worse(s, r["level"])
    return s


def periods(rows):
    out, cur = [], None
    for r in rows:
        if r is None or r["level"] == "GREEN":
            cur = None
            continue
        key = (r["level"], tuple(r["level_drivers"]))
        if cur and cur["key"] == key and cur["end"] == r["t0"]:
            cur["end"] = r["t0"] + timedelta(hours=1)
        else:
            cur = {"key": key, "start": r["t0"], "end": r["t0"] + timedelta(hours=1)}
            out.append(cur)
    return out


def product_type(now, ws_, we_, cites):
    h = (ws_ - now).total_seconds() / 3600.0
    upd = ws_ - timedelta(hours=2)
    if h > 24:
        return "EARLY OUTLOOK", ("Issued %.0f h before launch: planning use only. A flight release and RAW cannot be obtained this early "
                                 "(24 h limits, %s / %s). Re-issue at T-18 to T-12 h and again at or after %sZ (T-2 h)." %
                                 (h, cites.get("release24", "10.11.4.1"), cites.get("raw", "10.11.3.1.1"), upd.strftime("%d/%H%M")))
    if h > 2:
        return "OUTLOOK", ("Planning outlook issued %.1f h before launch. Update at or after %sZ (T-2 h) to support briefing, the RAW update "
                           "and flight release (%s, %s)." % (h, upd.strftime("%d/%H%M"), cites.get("raw", "10.11.3.1.1"), cites.get("wxdet", "10.11.12.4.1")))
    if h >= 0:
        return "RELEASE UPDATE", ("Issued %.1f h before launch (within 2 h): supports briefing, the RAW update and flight release (%s, %s)." %
                                  (h, cites.get("raw", "10.11.3.1.1"), cites.get("wxdet", "10.11.12.4.1")))
    if now < we_:
        return "IN-WINDOW UPDATE", ("Window already open. Situational awareness only: if conditions raise risk above the released level, "
                                    "the PIC needs an amended release or must terminate (%s, %s)." % ("10.11.3.2.1", cites.get("amend", "10.11.3.1.2")))
    return "POST-WINDOW REVIEW", "Window has ended; product retained for review only."


def archive_dir_for(mid, ws_):
    return ARCHIVE_DIR / (mid or "adhoc") / ws_.strftime("%Y%m%d_%H%M")


def save_issue(rep):
    k = rep["key"]
    d = archive_dir_for(k["mission"], datetime.fromisoformat(k["window_start"]))
    d.mkdir(parents=True, exist_ok=True)
    now = datetime.fromisoformat(k["issued"])
    payload = {"issued": k["issued"], "mission": k["mission"], "window_start": k["window_start"],
               "window_end": k["window_end"], "product_type": rep["meta"]["product_type"],
               "overall": rep["overall"], "hourly": rep["hourly"]}
    p = d / ("ISSUED_%s.json" % now.strftime("%Y%m%dT%H%MZ"))
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=1))
    os.replace(tmp, p)
    return p


def load_prior(mid, ws_, now):
    d = archive_dir_for(mid, ws_)
    if not d.is_dir():
        return None
    best = None
    for p in sorted(d.glob("ISSUED_*.json")):
        try:
            j = json.loads(p.read_text())
            t = datetime.fromisoformat(j["issued"])
        except Exception:
            continue
        if t < now - timedelta(minutes=1) and (best is None or t > best[0]):
            best = (t, j)
    return best[1] if best else None


def overall_of(hourly):
    s = None
    for h in hourly:
        if h["status"] in RANK:
            s = h["status"] if s is None else worse(s, h["status"])
    return s


def delta_section(prior, hourly, cites):
    pm = {h["hour"]: h for h in prior["hourly"]}
    rows, worsened, improved = [], 0, 0
    for h in hourly:
        p = pm.get(h["hour"])
        if not p or p["status"] == h["status"]:
            continue
        if p["status"] in RANK and h["status"] in RANK:
            if RANK[h["status"]] > RANK[p["status"]]:
                worsened += 1
            else:
                improved += 1
        rows.append([datetime.fromisoformat(h["hour"]).strftime("%d/%H"), p["status"], h["status"], "; ".join(h["drivers"]) or "--"])
    po, no = overall_of(prior["hourly"]), overall_of(hourly)
    pt = datetime.fromisoformat(prior["issued"]).strftime("%d/%H%MZ")
    sec = {"title": "CHANGES SINCE PRIOR ISSUE (%s, %s)" % (pt, prior.get("product_type", "")), "paras": [], "bullets": [], "table": None}
    sec["paras"].append("Overall weather release level: **%s → %s**; %d hour(s) worsened, %d improved." % (po or "?", no or "?", worsened, improved))
    if po and no and RANK[no] > RANK[po] or worsened:
        sec["paras"].append("**Weather release level is HIGHER than the prior issue in at least one hour.** The PIC should revisit the RAW (%s) and, "
                            "if already released, obtain an amended release before departure (%s)." % (cites.get("raw", "10.11.3.1.1"), cites.get("amend", "10.11.3.1.2")))
    if rows:
        sec["table"] = {"headers": ["Hour Z", "Prior", "Now", "Now: limiting element(s)"], "rows": rows}
    else:
        sec["paras"].append("No hour changed release level.")
    return sec


def criteria_rows(c):
    ci = c.get("cites", {})
    rows = []
    if c.get("ifr_release_possible"):
        rows.append(["Ceiling / visibility (forecast incl. TEMPO)",
                     "≥%d-%g: any FRO; below that but ≥%d-%g: SFRO; below %d-%g: down to FAA minimums" %
                     (c["fro_min_ceiling_ft"], c["fro_min_vis_sm"], c["sfro_min_ceiling_ft"], c["sfro_min_vis_sm"], c["sfro_min_ceiling_ft"], c["sfro_min_vis_sm"]),
                     "GREEN / YELLOW / RED", "%s, %s, %s" % (ci.get("ifr_fro", ""), ci.get("ifr_sfro", ""), ci.get("ifr_wing", ""))])
    else:
        rows.append(["VFR gate (VFR-only sortie)", "vis ≥%g SM AND ceiling ≥%d ft (ceiling value is the RPP convention, not a 70-10 minimum)" %
                     (c["vfr_min_vis_sm"], c["vfr_min_ceiling_ft"]), "else RED", "%s, %s" % (ci.get("vfr_vis", ""), ci.get("alt_min", ""))])
    if c.get("afam"):
        rows.append(["Wind incl. gusts", ">%d kt: AFAM not authorized by the draft (CAP/DO decision)" % c["wind_max_kt"], "RED", ci.get("wind", "")])
        rows.append(["Crosswind", ">%d kt: flat AFAM cap regardless of aircraft limit" % c["xwind_max_kt"], "RED", ci.get("xwind", "")])
    else:
        rows.append(["Wind incl. gusts", ">%d kt: SFRO + Wing CC/CD/DO concurrence" % c["wind_max_kt"], "RED", ci.get("wind", "")])
        rows.append(["Crosswind", ">%d kt (use AFM/POH max demonstrated if published)" % c["xwind_max_kt"], "RED", ci.get("xwind", "")])
    rows.append(["Thunderstorm / convective", ", ".join(x for x in c.get("wx_nogo", []) if x != "FZ") + " in TAF (conservative reading)", "RED", ci.get("conv", "")])
    rows.append(["Icing", "FZ precipitation in TAF; forecast icing from G-AIRMET/PIREPs is a manual check", "RED", ci.get("ice", "")])
    if c.get("solo_pilot"):
        rows.append(["Solo pilot", "xwind >10 kt or wind incl. gusts >20 kt, no waiver in the draft", "RED", ci.get("solo", "")])
    rows.append(["Local advisories (watch only)", "wind ≥%s kt; crosswind >%s kt; vis <%s SM; ceiling <%s ft; precip/obscuration; LLWS" %
                 (c.get("advisory_wind_ge", "-"), c.get("advisory_xwind_gt", "-"), c.get("advisory_vis_lt", "-"), c.get("advisory_ceil_lt", "-")),
                 "none (never changes level)", "local"])
    return rows


def build_report(mission, opts):
    now = opts["now"]
    crit = opts["crit"]
    cites = crit.get("cites", {})
    site = mission["primary"]
    notes = []
    day = opts["day"]
    ws_ = datetime(day.year, day.month, day.day, int(opts["start"][:2]), int(opts["start"][2:]), tzinfo=UTC)
    we_ = datetime(day.year, day.month, day.day, int(opts["end"][:2]), int(opts["end"][2:]), tzinfo=UTC)
    if we_ <= ws_:
        we_ += timedelta(days=1)

    sats = mission.get("satellites", [])
    sat_ids = [s["icao"] for s in sats]
    all_ids = [site["icao"]] + [s for s in sat_ids if s != site["icao"]]

    # Route of flight: home (primary) -> ordered legs -> back to home. Pure
    # arithmetic from ETE/on-station minutes, no weather lookups yet -- but
    # it determines the real recovery time, so the window is extended to
    # cover it (the whole point: see the home field's weather at landing).
    route = mission.get("route")
    leg_sched = None
    if route and route.get("legs"):
        def _alt_msl_agl(alt_ft, alt_ref, elev_ft):
            if alt_ft is None:
                return None, None
            if elev_ft is not None:
                return (alt_ft + elev_ft, alt_ft) if alt_ref == "AGL" else (alt_ft, alt_ft - elev_ft)
            return (alt_ft if alt_ref == "MSL" else None), (alt_ft if alt_ref == "AGL" else None)

        t, frm, frm_lat, frm_lon = ws_, site["icao"], site["lat"], site["lon"]
        leg_sched = []
        for leg in route["legs"]:
            wp = leg.get("wp")
            to_lat, to_lon = (wp["lat"], wp["lon"]) if wp else (None, None)
            dist_nm = gc_distance_nm(frm_lat, frm_lon, to_lat, to_lon) if to_lat is not None else None
            airspeed = leg.get("airspeed_kt")
            ete_min = leg.get("ete_min") or (round(dist_nm / airspeed * 60) if (dist_nm and airspeed) else 0)
            eta = t + timedelta(minutes=ete_min)
            onst_min = leg.get("onstation_min") or 0
            etd = eta + timedelta(minutes=onst_min)
            alt_msl, alt_agl = _alt_msl_agl(leg.get("altitude_ft"), (leg.get("altitude_ref") or "MSL").upper(),
                                             wp["elev_ft"] if wp else None)
            leg_sched.append({"from": frm, "to": leg["icao"], "wp": wp, "etd_out": t, "ete_min": ete_min,
                               "dist_nm": dist_nm, "airspeed_kt": airspeed, "alt_msl": alt_msl, "alt_agl": alt_agl,
                               "eta": eta, "onstation_min": onst_min, "etd": etd, "is_return": False,
                               "mgrs": to_mgrs(to_lat, to_lon) if to_lat is not None else None,
                               "usng": to_usng(to_lat, to_lon) if to_lat is not None else None,
                               "from_lat": frm_lat, "from_lon": frm_lon, "to_lat": to_lat, "to_lon": to_lon})
            t, frm, frm_lat, frm_lon = etd, leg["icao"], to_lat, to_lon
        ret_airspeed = route.get("return_airspeed_kt") or (route["legs"][-1].get("airspeed_kt") if route["legs"] else None)
        dist_home = gc_distance_nm(frm_lat, frm_lon, site["lat"], site["lon"]) if frm_lat is not None else None
        ret_ete = route.get("return_ete_min") or (round(dist_home / ret_airspeed * 60) if (dist_home and ret_airspeed) else 0)
        eta_home = t + timedelta(minutes=ret_ete)
        leg_sched.append({"from": frm, "to": site["icao"], "wp": None, "etd_out": t, "ete_min": ret_ete,
                           "dist_nm": dist_home, "airspeed_kt": ret_airspeed, "alt_msl": None, "alt_agl": None,
                           "eta": eta_home, "onstation_min": 0, "etd": None, "is_return": True,
                           "mgrs": to_mgrs(site["lat"], site["lon"]), "usng": to_usng(site["lat"], site["lon"]),
                           "from_lat": frm_lat, "from_lon": frm_lon, "to_lat": site["lat"], "to_lon": site["lon"]})
        we_ = max(we_, eta_home.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1))

    need_model = [icao for icao in all_ids if not _db_taf(icao)[0]]
    model_batch = _model_taf_batch(need_model, now, we_) if need_model else {}

    raw, src = get_taf(site["icao"], model_batch)
    taf = None
    if raw:
        try:
            taf = parse_taf(raw, now)
            if taf["station"] != site["icao"]:
                notes.append("TAF station %s does not match primary %s -- ignored" % (taf["station"], site["icao"]))
                taf = None
        except ValueError as e:
            notes.append("Primary TAF could not be parsed: %s" % e)
    else:
        notes.append("No TAF available for %s (no official TAF, RRFS synthetic TAF unavailable this cycle)." % site["icao"])

    hours, rows = [], []
    t0 = ws_.replace(minute=0)
    while t0 < we_:
        hours.append(t0)
        rows.append(eval_hour(taf, t0, site, crit) if taf else None)
        t0 += timedelta(hours=1)
    covered = [r for r in rows if r]
    if taf and len(covered) < len(rows):
        notes.append("TAF valid %s-%s does NOT cover the full window; uncovered hours are UNKNOWN." % (zfmt(taf["valid_from"]), zfmt(taf["valid_to"])))
    if taf and (now - taf["issued"]) > timedelta(hours=crit.get("taf_stale_h", 8)):
        notes.append("TAF issued %s is more than %d h old; check for a newer/amended TAF." % (zfmt(taf["issued"]), crit.get("taf_stale_h", 8)))

    pm_raw, pm_obs_time = get_metar(site["icao"], now)
    pmet = None
    if pm_raw:
        try:
            pmet = parse_metar(pm_raw, now)
        except ValueError:
            notes.append("Primary METAR could not be parsed.")

    anchors = taf["txtn"] if taf else []
    grid, max_da = [], None
    for h, r in zip(hours, rows):
        tc = temp_at(anchors, h + timedelta(minutes=30))
        if tc is None and pmet and pmet["state"].get("temp_c") is not None:
            tc = pmet["state"]["temp_c"]
        alt = r["prev"]["alt"] if r else None
        if alt is None and pmet:
            alt = pmet["state"].get("alt")
        pa, da = pa_da(site["elev_ft"], alt, tc)
        if da is not None and (max_da is None or da > max_da[0]):
            max_da = (da, h)
        grid.append((h, r, tc, alt, pa, da))

    overall = worst_of(rows) if covered else None
    tempo_worst = "GREEN"
    for r in covered:
        if r["tempo"] and not r["tempo"]["counts"]:
            tempo_worst = worse(tempo_worst, r["tempo"]["status"])
    had_tempo = bool(taf and any(g["kind"] == "TEMPO" for g in taf["groups"]))

    sat_rows = []
    for s in sats:
        icao = s["icao"]
        if not ICAO_RE.match(icao):
            continue
        mr, mtime = get_metar(icao, now)
        obs = None
        if mr:
            try:
                pm = parse_metar(mr, now)
                age = int((now - mtime).total_seconds() / 60)
                obs = {"ev": evaluate(pm["state"], s, crit), "age": age, "time": mtime}
            except ValueError:
                pass
        tr, _ = get_taf(icao, model_batch)
        tstat, shourly = None, []
        if tr:
            try:
                tf = parse_taf(tr, now)
                trs, thrs, tt = [], [], ws_.replace(minute=0)
                while tt < we_:
                    thrs.append(tt)
                    trs.append(eval_hour(tf, tt, s, crit))
                    tt += timedelta(hours=1)
                if any(trs):
                    tstat = worst_of(trs)
                # Per-hour detail for this satellite, same shape as the
                # primary's own `hourly` -- so the mapping layer gets real
                # wind/vis/ceiling detail per hour here too, not just the
                # worst-of-window `tstat` word kept above for the existing
                # HTML renderer.
                shourly = [hour_detail(h2, r2) for h2, r2 in zip(thrs, trs)]
            except ValueError:
                pass
        sat_rows.append({"icao": icao, "name": s.get("name", ""), "obs": obs, "taf": tstat, "has_rwy": bool(s["runways"]),
                          "hourly": shourly})

    if leg_sched:
        sats_by_icao = {s["icao"]: s for s in sats}

        def _status_at(icao, hour):
            field = sats_by_icao.get(icao) or (site if icao == site["icao"] else None)
            if field is None:
                return "UNKNOWN", []
            raw2, _ = get_taf(icao, model_batch)
            if not raw2:
                return "UNKNOWN", []
            try:
                taf2 = parse_taf(raw2, now)
            except ValueError:
                return "UNKNOWN", []
            r2 = eval_hour(taf2, hour.replace(minute=0, second=0, microsecond=0), field, crit)
            if not r2:
                return "UNKNOWN", []
            return r2["level"], r2["level_drivers"]

        for leg in leg_sched:
            wp = leg.get("wp")
            no_wx = wp is not None and wp["type"] != "airport"
            if no_wx:
                leg["arr_status"], leg["arr_drivers"] = "N/A", []
                leg["onstation_status"], leg["onstation_drivers"] = (None if not leg["onstation_min"] else "N/A"), []
                continue
            arr_status, arr_drivers = _status_at(leg["to"], leg["eta"])
            leg["arr_status"], leg["arr_drivers"] = arr_status, arr_drivers
            if leg["onstation_min"]:
                known = [] if arr_status == "UNKNOWN" else [arr_status]
                drv = list(arr_drivers)
                t2 = leg["eta"].replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
                while t2 < leg["etd"]:
                    st, dr = _status_at(leg["to"], t2)
                    if st != "UNKNOWN":
                        known.append(st)
                    for d in dr:
                        if d not in drv:
                            drv.append(d)
                    t2 += timedelta(hours=1)
                lvl = "GREEN"
                for k in known:
                    lvl = worse(lvl, k)
                leg["onstation_status"] = lvl if known else "UNKNOWN"
                leg["onstation_drivers"] = drv
            else:
                leg["onstation_status"], leg["onstation_drivers"] = None, []

    sun = sun_times(ws_, site["lat"], site["lon"])
    ptype, ptext = product_type(now, ws_, we_, cites)

    hourly = [hour_detail(h, r, pa, da) for h, r, tc, alt, pa, da in grid]

    meta = {
        "header": opts.get("header") or mission.get("header", "Civil Air Patrol"),
        "title": mission.get("product_title", "MISSION EXECUTION FORECAST"),
        "product_type": ptype,
        "site": "%s / %s" % (site["icao"], site.get("name", "")),
        "issued": fmt_dtz(now),
        "valid": "%s–%sZ" % (ws_.strftime("%H%M"), we_.strftime("%H%M")) + (" (+1d)" if we_.day != ws_.day else ""),
        "date": ws_.strftime("%d %b %Y"),
        "taf": ("%s %s (%s)" % (taf["station"], zfmt(taf["issued"]), src)) if taf else "NONE",
        "criteria": "%s — %s" % (opts["crit_name"], crit.get("description", "")),
        "mission_id": mission.get("id", ""),
    }
    secs = []

    disc = {"title": "DISCLAIMER", "paras": [
        "This forecast is produced using NWS/NOAA tools and has not been verified by a human "
        "forecaster. It is a planning and situational awareness tool only and does not "
        "constitute a regular and legal preflight briefing under 14 CFR § 91.103."],
        "bullets": [], "table": None}
    secs.append(disc)

    ex = {"title": "EXECUTIVE WEATHER DECISION", "paras": [], "bullets": [], "table": None}
    if overall is None:
        ex["paras"].append("**UNKNOWN — no usable primary TAF.** Do not treat this product as a GO. Obtain an observation, "
                           "an alternate forecast or a TAF and regenerate.")
    else:
        auth = AUTH[overall]
        post = {"GREEN": "Weather does not raise the release level: any qualified FRO may release on weather grounds. The first wave still validates wind/gust character, ride quality and actual cloud base.",
                "YELLOW": "Weather requires an SFRO release. Identify the affected period/sortie below and brief the limiting element.",
                "RED": "Weather is RED: normally NO-GO. Launch only on Wing CC/CD/DO or CAP/DO authorization for an operational requirement (CAP/DO may authorize RED in any state). Otherwise hold, resequence, or transition to ATD, academics, mentoring or makeup flying. Identify the affected period/sortie below; see %s." % cites.get("ifr_wing", "10.11.4.7.5"),
                }[overall]
        ex["paras"].append("**WEATHER RELEASE LEVEL: %s — %s** (worst case over the window, forecast).  %s" % (overall, auth, post))
        if RANK[tempo_worst] > RANK[overall]:
            ex["paras"].append("PROB30/40 groups (not counted in the level) could raise it to **%s (%s)** during parts of the window — see the TEMPO/PROB column." % (tempo_worst, AUTH[tempo_worst]))
        ex["paras"].append("Final release authority is the HIGHER of this weather level and the RAW/ORM score band (%s: FRO 0–14; SFRO 15–29; "
                           "SFRO with Wing CC/CD/DO concurrence 30–59; CAP/DO or designee via the NOC >60 — the draft leaves a score of exactly 60 unassigned). "
                           "This product does not compute a RAW score." % cites.get("orm", "10.11.4.2"))
        seen = []
        for r in covered:
            for d in r["level_drivers"]:
                if d not in seen:
                    seen.append(d)
        ex["bullets"] = seen[:6]
        ex["paras"].append("Forecast-based only. Final decision rests with the PIC/IC, FRO, CAP, FAA, Air Force and local SOP authority, subject to actual wind, "
                           "runway condition, visibility, ceiling, turbulence and advisories.")
    secs.append(ex)

    nar = mission.get("narrative", {})
    if nar:
        s2 = {"title": "MISSION / SYLLABUS", "paras": [nar[k] for k in ("syllabus", "program_constraint") if nar.get(k)], "bullets": [], "table": None}
        secs.append(s2)

    if leg_sched:
        def _dur(mins):
            h, m = divmod(int(mins), 60)
            return ("%dh%02dm" % (h, m)) if h else ("%dm" % m)

        def _wptype(leg):
            if leg["is_return"]:
                return "airport"
            wp = leg.get("wp")
            return wp["type"] if wp else "airport"

        def _alt_txt(leg):
            msl, agl = leg.get("alt_msl"), leg.get("alt_agl")
            if msl is None and agl is None:
                return "--"
            msl_s = "%s ft MSL" % format(int(msl), ",") if msl is not None else "MSL n/a"
            if agl is not None:
                agl_s = "%s ft AGL" % format(int(agl), ",")
            else:
                agl_s = "AGL n/a (no SRTM coverage here)" if _wptype(leg) == "fix" else "AGL n/a"
            return "%s / %s" % (msl_s, agl_s)

        def _coord_txt(leg):
            if not leg.get("mgrs"):
                return "--"
            return "MGRS %s / USNG %s" % (leg["mgrs"], leg["usng"])

        rf = {"title": "ROUTE OF FLIGHT", "paras": [
            "Home field: **%s**. Times below are planning estimates from the entered ETE/on-station "
            "minutes (or computed from great-circle distance / planned airspeed when ETE wasn't given directly), "
            "not wind-corrected navigation times -- re-brief METWATCH if actual times slip. Waypoints may be "
            "airports, NAVAIDs, or fixes/intersections; only airports carry a weather station. AGL uses the "
            "waypoint's published ground elevation for airports/NAVAIDs, or an SRTM1 (30m) terrain lookup for "
            "fixes/intersections -- SRTM1 doesn't cover roughly north of 60N (most of Alaska) or open ocean, "
            "so AGL shows n/a there." % site["icao"]],
            "bullets": [], "table": {
                "headers": ["Leg", "From", "To", "ETD (Z)", "ETE", "ETA (Z)", "On-station", "Alt (MSL / AGL)",
                            "TAS (kt)", "Coordinates", "Status @ arrival", "Status thru on-station", "Drivers"],
                "rows": []}}
        for i, leg in enumerate(leg_sched, 1):
            label = "RTB" if leg["is_return"] else str(i)
            has_onstation = (not leg["is_return"]) and leg["onstation_min"]
            onst_txt = _dur(leg["onstation_min"]) if has_onstation else "--"
            onst_status = leg["onstation_status"] if has_onstation else "--"
            drv = leg["arr_drivers"] if leg["is_return"] else (leg["onstation_drivers"] or leg["arr_drivers"])
            to_label = leg["to"] if _wptype(leg) == "airport" else "%s (%s)" % (leg["to"], _wptype(leg).upper())
            rf["table"]["rows"].append([label, leg["from"], to_label, zfmt(leg["etd_out"]), _dur(leg["ete_min"]),
                                        zfmt(leg["eta"]), onst_txt, _alt_txt(leg), leg.get("airspeed_kt") or "--",
                                        _coord_txt(leg), leg["arr_status"], onst_status, "; ".join(drv) or "--"])
        rf["paras"].append("RTB = return to home field to complete the mission; recovery weather at %s is also reflected in the HOURLY GRID below "
                            "(the mission window was extended to cover the estimated landing time)." % site["icao"])
        secs.append(rf)

    tm = {"title": "PRODUCT TIMING / RELEASE CYCLE", "paras": ["**%s.** %s" % (ptype, ptext)], "table": None, "bullets": [
        "Flight release no more than 24 h before takeoff (%s); RAW completed or updated no more than 24 h before takeoff and updated within 2 h of takeoff if the score rises (%s)." % (cites.get("release24", "10.11.4.1"), cites.get("raw", "10.11.3.1.1")),
        "Forecast weather for departure and arrival is determined no earlier than 2 h before planned departure (%s); an IFR release more than 2 h old at takeoff is void (10.11.12.4.4)." % cites.get("wxdet", "10.11.12.4.1"),
        "If conditions raise the released RAW score after release, the PIC must obtain an amended release before departure (%s)." % cites.get("amend", "10.11.3.1.2"),
        "Recommended cycle: outlook at T-18 to T-12 h; update at T-2 h or less. Launch reference (T0) = window start %sZ." % ws_.strftime("%d/%H%M")]}
    secs.append(tm)

    if opts.get("compare", True) and mission.get("id"):
        prior = load_prior(mission["id"], ws_, now)
        if prior and overall is not None:
            secs.append(delta_section(prior, hourly, cites))

    sorties = mission.get("sorties") or [{"name": "Window", "start_z": opts["start"], "end_z": opts["end"]}]
    sr = {"title": "SORTIE RELEASE SUMMARY", "paras": [], "bullets": [],
          "table": {"headers": ["Sortie", "Z", "Level", "Release by", "Limiting element(s)", "Peak DA ft"], "rows": []}}
    for so in sorties:
        s0 = datetime(day.year, day.month, day.day, int(so["start_z"][:2]), int(so["start_z"][2:]), tzinfo=UTC)
        s1 = datetime(day.year, day.month, day.day, int(so["end_z"][:2]), int(so["end_z"][2:]), tzinfo=UTC)
        if s1 <= s0:
            s1 += timedelta(days=1)
        if s0 < ws_ - timedelta(hours=1):
            s0 += timedelta(days=1)
            s1 += timedelta(days=1)
        sel = [(r, da) for (h, r, tc, alt, pa, da) in grid if r and h < s1 and h + timedelta(hours=1) > s0]
        if not sel:
            sr["table"]["rows"].append([so.get("name", ""), "%s-%s" % (so["start_z"], so["end_z"]), "UNKNOWN", "--", "no TAF coverage", "--"])
            continue
        lv = worst_of([r for r, _ in sel])
        drv = []
        for r, _ in sel:
            for d in r["level_drivers"]:
                if d not in drv:
                    drv.append(d)
        das = [d for _, d in sel if d is not None]
        sr["table"]["rows"].append([so.get("name", ""), "%s-%sZ" % (so["start_z"], so["end_z"]), lv, AUTH[lv],
                                    "; ".join(drv) or "--", "{:,}".format(max(das)) if das else "--"])
    sr["paras"].append("Release is per sortie. Departure and arrival weather, including TEMPO, are what the FRO reviews (%s)." % cites.get("ifr_fro", "10.11.4.7.3"))
    secs.append(sr)

    lp = {"title": "LIMITING PERIODS", "paras": [], "table": None, "bullets": []}
    pl = periods(rows)
    if overall is None:
        lp["paras"].append("Not evaluated — no TAF.")
    elif not pl:
        lp["paras"].append("None. All covered hours are GREEN (any FRO) on prevailing conditions.")
    else:
        lp["table"] = {"headers": ["Period (Z)", "Level", "Limiting element(s)"],
                       "rows": [["%s–%s" % (p["start"].strftime("%d/%H%M"), p["end"].strftime("%d/%H%M")), p["key"][0], "; ".join(p["key"][1])] for p in pl]}
    secs.append(lp)

    g = {"title": "HOURLY GRID (worst case within each hour)", "paras": [], "bullets": [],
         "table": {"headers": ["Hour Z", "Level", "Release by", "Cat", "Wind", "Xwind (rwy)", "Vis", "Wx", "Ceiling", "TEMPO/PROB", "Watch", "T °C", "PA ft", "DA ft"], "rows": []}}
    for h, r, tc, alt, pa, da in grid:
        if r is None:
            g["table"]["rows"].append([h.strftime("%d/%H"), "UNKNOWN"] + ["--"] * 12)
            continue
        p = r["prev"]
        xw = "--" if p["xw"] is None else "%d%s" % (round(p["xw"]), (" (%s)" % p["rwy"].replace("RWY ", "")) if p["rwy"] else "")
        g["table"]["rows"].append([
            h.strftime("%d/%H"), r["level"], AUTH[r["level"]], p["cat"], fmt_wind(p["wdir"], p["wspd"], p["wgst"]), xw,
            fmt_vis(p["vis"]), "".join(p["wx"]) or "--", p["ceil_txt"],
            ("%s: %s%s" % (r["tempo"]["label"], r["tempo"]["status"], "" if r["tempo"]["counts"] else " (not counted)")) if r["tempo"] else "--",
            " ".join(p["watch"]) or "--",
            "--" if tc is None else "%d" % round(tc), "--" if pa is None else "{:,}".format(pa), "--" if da is None else "{:,}".format(da)])
    g["paras"].append("Temperatures are %s; PA = field elev %d ft + (29.92 − altimeter) × 1000; DA = PA + 120 × (T − ISA). "
                      "Altimeter from the TAF QNH group where present, else latest observation. Crosswind uses the %s against each runway's true heading "
                      "(observations.runways, OurAirports-sourced). "
                      "Watch = local advisory flags (wind ≥%s kt, crosswind >%s kt, vis <%s SM, ceiling <%s ft, precipitation/obscuration, LLWS); they never change the release level. TEMPO groups count toward the level (10.11.4.7.3); PROB groups are shown but not counted." %
                      ("interpolated from TAF TX/TN (estimates)" if anchors else "taken from the latest observation (no TX/TN in TAF)",
                       site["elev_ft"], "gust value" if crit.get("wind_uses_gust", True) else "sustained wind",
                       crit.get("advisory_wind_ge", "-"), crit.get("advisory_xwind_gt", "-"), crit.get("advisory_vis_lt", "-"), crit.get("advisory_ceil_lt", "-")))
    if max_da:
        g["paras"].append("**Peak forecast DA: %s ft at %sZ** (field elevation %d ft)." % ("{:,}".format(max_da[0]), max_da[1].strftime("%d/%H"), site["elev_ft"]))
    secs.append(g)

    if covered:
        lows = [(r["prev"]["ceil_ft"], h) for (h, r, tc, alt, pa, da) in grid if r and r["prev"]["ceil_ft"] is not None]
        vl = [(r["prev"]["vis"], h) for (h, r, tc, alt, pa, da) in grid if r and r["prev"]["vis"] is not None]
        wl = [(r["prev"]["wmax"] or 0, h, r["prev"]) for (h, r, tc, alt, pa, da) in grid if r]
        xl = [(r["prev"]["xw"], h, r["prev"]["rwy"]) for (h, r, tc, alt, pa, da) in grid if r and r["prev"]["xw"] is not None]
        tcs = [(tc, h) for (h, r, tc, alt, pa, da) in grid if r and tc is not None]
        wxs = []
        for (h, r, tc, alt, pa, da) in grid:
            if r:
                for c in r["prev"]["wx"]:
                    if c not in wxs:
                        wxs.append(c)
        rw = {"title": "RAW WEATHER INPUTS (worst case in window)", "bullets": [], "table": {"headers": ["Factor", "Worst case", "Hour Z"], "rows": []}, "paras": []}
        T = rw["table"]["rows"]
        if lows:
            m = min(lows)
            T.append(["Lowest ceiling", "%d ft" % m[0], m[1].strftime("%d/%H")])
        else:
            T.append(["Lowest ceiling", "none below UNL", "--"])
        if vl:
            m = min(vl)
            T.append(["Lowest visibility", fmt_vis(m[0], True) if m[0] < 6 else "P6SM", m[1].strftime("%d/%H")])
        m = max(wl, key=lambda x: x[0])
        T.append(["Peak wind incl. gusts", "%d kt" % m[0], m[1].strftime("%d/%H")])
        if xl:
            m = max(xl, key=lambda x: x[0])
            T.append(["Peak crosswind", "%d kt%s" % (round(m[0]), (" (%s)" % m[2]) if m[2] else ""), m[1].strftime("%d/%H")])
        if tcs:
            lo, hi = min(tcs), max(tcs)
            T.append(["Temperature range", "%d to %d °C" % (round(lo[0]), round(hi[0])), "%s / %s" % (lo[1].strftime("%d/%H"), hi[1].strftime("%d/%H"))])
        if max_da:
            T.append(["Peak density altitude", "{:,} ft".format(max_da[0]), max_da[1].strftime("%d/%H")])
        T.append(["Weather / obscuration in window", " ".join(wxs) or "none forecast", "--"])
        T.append(["TEMPO/PROB groups", "present — consider in RAW" if had_tempo else "none", "--"])
        rw["paras"].append("RAWs are based on the worst forecast conditions for the day. Temperature factors feed the RAW (%s). "
                           "These are inputs only; the RAW score is the PIC's." % cites.get("temp", "10.11.12.6"))
        secs.append(rw)

    if sat_rows:
        stbl = {"title": "SATELLITE / OUTLYING FIELDS", "paras": [], "bullets": [],
                "table": {"headers": ["ICAO", "Latest obs", "Level now", "Wind", "Vis", "Ceiling", "TAF over window", "Notes"], "rows": []}}
        for s in sat_rows:
            o = s["obs"]
            nm = s["icao"] + (" " + s["name"] if s["name"] else "")
            if o:
                e = o["ev"]
                age = "" if o["age"] is None else " (%dm old)" % o["age"]
                note = "; ".join(e["drivers"]) or ""
                if o["age"] is not None and o["age"] > 90:
                    note = ("STALE obs; " + note).strip("; ")
                if not s["has_rwy"] and e["wspd"]:
                    note = (note + "; xwind not evaluated (no runway data)").strip("; ")
                stbl["table"]["rows"].append([nm, (o["time"].strftime("%d/%H%MZ") if o["time"] else "?") + age, e["status"],
                                              fmt_wind(e["wdir"], e["wspd"], e["wgst"]), fmt_vis(e["vis"], True), e["ceil_txt"], s["taf"] or "no TAF", note])
            else:
                stbl["table"]["rows"].append([nm, "NO REPORT", "UNKNOWN", "--", "--", "--", s["taf"] or "no TAF", "No observation: use neighbors / on-site report"])
        stbl["paras"].append("Same criteria as the primary field. Fields with no official TAF use the RRFS model-based synthetic TAF; "
                             "otherwise treat the area as a single local area with the primary TAF unless significant weather is approaching.")
        secs.append(stbl)

    def hz(d):
        return "--" if d is None else d.strftime("%H%MZ")
    sec = {"title": "LIGHT / SUN", "paras": ["Civil dawn %s • Sunrise %s • Sunset %s • Civil dusk %s (computed, approximate ±3 min)." %
                                             (hz(sun["civil_dawn"]), hz(sun["sunrise"]), hz(sun["sunset"]), hz(sun["civil_dusk"]))], "bullets": [], "table": None}
    if sun["sunset"] and we_ > sun["sunset"]:
        sec["paras"].append("**Window extends past sunset** — confirm day/night VFR and currency requirements.")
    if sun["sunrise"] and ws_ < sun["sunrise"]:
        sec["paras"].append("**Window begins before sunrise** — confirm day/night VFR and currency requirements.")
    secs.append(sec)

    is_training = bool(mission.get("narrative"))
    hz_bullets = ["%s %s %s–%sZ: %s" % (h.get("type", "HAZ"), h.get("severity", ""), h.get("start", ""), h.get("end", ""), h.get("note", ""))
                  for h in mission.get("manual_hazards", [])]
    # Model-implied icing/turbulence potential (current conditions, RRFS
    # F000) -- a real computed signal alongside the PIREP/AIRMET pointer
    # text above, not a replacement for it. Degrades silently (no bullets
    # added) if RRFS prslev isn't available right now; see
    # mef_icing_turb.py's module docstring for the diagnostic logic.
    site_pts = [(s["icao"], s["lat"], s["lon"]) for s in ([site] + sats) if s.get("lat") and s.get("lon")]
    if site_pts:
        try:
            from scripts import mef_icing_turb
            for icao, layers in mef_icing_turb.icing_turbulence_for_sites(site_pts, now=now).items():
                for lyr in layers:
                    hz_bullets.append("%s %s %s %s\u2013%sft: %s" % (
                        icao, lyr["severity"], lyr["rule"].upper(),
                        lyr["bottom_ft"] if lyr["bottom_ft"] is not None else "?",
                        lyr["top_ft"] if lyr["top_ft"] is not None else "?",
                        lyr["detail"]))
        except Exception:
            pass
    hz_sec = {"title": "HAZARDS NOT IN THE TAF", "paras": ["Turbulence and icing are not forecast in a TAF. Severe/extreme turbulence and known or forecast icing are prohibited (%s, %s). "
                                                          "Check G-AIRMET/SIGMET/CWA, PIREPs%s." % (cites.get("conv", "10.11.12.5.4"), cites.get("ice", "10.11.12.5.5"),
                                                                                                     " and the instructor first-wave report" if is_training else "")],
              "bullets": hz_bullets,
              "table": None}
    secs.append(hz_sec)

    cr = {"title": "CRITERIA USED", "paras": ["Profile **%s**: %s  Paragraph numbers are from the DRAFT CAPR 70-10." % (opts["crit_name"], crit.get("description", ""))],
          "bullets": [], "table": {"headers": ["Element", "Rule", "Level / authority", "Para"], "rows": criteria_rows(crit)}}
    secs.append(cr)

    mw = {"title": "METWATCH / REQUIRED FINAL CHECK", "paras": [], "table": None, "bullets": mission.get("metwatch", [
        "Before first launch and before the second-wave step: refresh primary and nearby METARs/TAFs; AWC GFA, SIGMET/G-AIRMET/CWA and PIREPs; NWS radar/satellite; NOTAM/TFR and runway status%s." %
        ("; instructor validation reports" if is_training else ""),
        "Report immediately: wind shift/gust increase, ceiling lowering, visibility restriction, precipitation, lightning, turbulence above light, runway contamination, area closure."])}
    secs.append(mw)

    metar_prov = ["%s %sZ" % (site["icao"], pm_obs_time.strftime("%d%H%M")) if pm_obs_time else "%s none" % site["icao"]]
    for s in sat_rows:
        metar_prov.append("%s %sZ" % (s["icao"], s["obs"]["time"].strftime("%d%H%M")) if s["obs"] else "%s none" % s["icao"])
    prov = {"title": "PRODUCT PROVENANCE", "paras": [], "table": None, "bullets": [
        "Generated %s by WxCOP MEF builder %s from mission '%s'; criteria '%s' (CAPR 70-10 DRAFT)." % (fmt_dtz(now), VERSION, mission.get("name") or mission.get("id", "?"), opts["crit_name"]),
        "Primary TAF: %s." % meta["taf"],
        "METARs used (site, observation time): %s." % "; ".join(metar_prov),
        "Release levels are computed from the TAF text and the criteria profile; this product contains no model- or human-written forecast prose."] +
        ["NOTE: " + n for n in notes]}
    secs.append(prov)

    # Per-site status, kept structured (not just baked into sections' HTML/md
    # text) so a mapping consumer (e.g. the ArcGIS Enterprise GeoJSON layer,
    # mef_api.py's /geojson route) can place a colored marker per airfield
    # without re-parsing rendered prose. Primary's status is `overall` (it's
    # already derived solely from the primary's own TAF); each satellite
    # prefers its own TAF-window worst-of status, falling back to its latest
    # METAR's status, then UNKNOWN if neither was available.
    sats_by_icao = {s["icao"]: s for s in sats}
    sites_out = [{"icao": site["icao"], "name": site.get("name", ""), "lat": site["lat"], "lon": site["lon"],
                  "role": "primary", "status": overall or "UNKNOWN", "hourly": hourly}]
    for s in sat_rows:
        fld = sats_by_icao.get(s["icao"], {})
        status = s["taf"] or (s["obs"]["ev"]["status"] if s["obs"] else None) or "UNKNOWN"
        sites_out.append({"icao": s["icao"], "name": s.get("name", ""), "lat": fld.get("lat", 0), "lon": fld.get("lon", 0),
                           "role": "satellite", "status": status, "hourly": s.get("hourly", [])})

    # Route-of-flight legs, kept structured for the same reason sites_out is
    # -- leg_sched already has real geometry/timing/per-leg status computed
    # (see the ROUTE OF FLIGHT section above), it just never left this
    # function before. Only present for a mission built with an explicit
    # route (mef_engine.build_mission(..., route=...)) -- RPP/NESA presets
    # have no route, so this stays None for them.
    route_legs_out = None
    if leg_sched:
        def _iso(d):
            return d.isoformat() if d else None
        route_legs_out = [{
            "from": leg["from"], "to": leg["to"],
            "wp_type": (leg["wp"]["type"] if leg.get("wp") else "airport"),
            "wp_name": (leg["wp"]["name"] if leg.get("wp") else ""),
            "from_lat": leg["from_lat"], "from_lon": leg["from_lon"],
            "to_lat": leg["to_lat"], "to_lon": leg["to_lon"],
            "etd_out": _iso(leg["etd_out"]), "ete_min": leg["ete_min"], "dist_nm": leg["dist_nm"],
            "airspeed_kt": leg["airspeed_kt"], "alt_msl": leg["alt_msl"], "alt_agl": leg["alt_agl"],
            "eta": _iso(leg["eta"]), "onstation_min": leg["onstation_min"], "etd": _iso(leg["etd"]),
            "is_return": leg["is_return"], "mgrs": leg["mgrs"], "usng": leg["usng"],
            "arr_status": leg.get("arr_status"), "arr_drivers": leg.get("arr_drivers") or [],
            "onstation_status": leg.get("onstation_status"), "onstation_drivers": leg.get("onstation_drivers") or [],
        } for leg in leg_sched]

    return {"meta": meta, "sections": secs, "overall": overall, "notes": notes, "hourly": hourly, "sites": sites_out,
            "route_legs": route_legs_out,
            "key": {"mission": mission.get("id", ""), "issued": now.isoformat(), "window_start": ws_.isoformat(), "window_end": we_.isoformat()}}


def generate(mission, start=None, end=None, day=None, now=None, issue=False, compare=True, criteria_name=None):
    """mission: a dict built by build_mission() (or an equivalent preset dict)."""
    now = now or datetime.now(UTC)
    day = day or datetime(now.year, now.month, now.day, tzinfo=UTC)
    w = mission.get("window", {})
    start = start or w.get("start_z", "1300")
    end = end or w.get("end_z", "2200")
    for v in (start, end):
        if not re.match(r"^([01]\d|2[0-3])[0-5]\d$", v):
            raise ValueError("times must be HHMM (Z)")
    crit_name = criteria_name or mission.get("_crit_name", "capr7010_afam")
    crit = load_criteria(crit_name)
    opts = {"now": now, "day": day, "start": start, "end": end, "header": mission.get("header"),
            "teach": mission.get("teach", False), "crit": crit, "crit_name": crit_name, "compare": compare}
    rep = build_report(mission, opts)
    if issue:
        rep["issued_file"] = str(save_issue(rep))
    return rep


# ----------------------------------------------------------------------------
# Renderers -- md/html unchanged from rpp_mef.py; render_pdf is new.
# ----------------------------------------------------------------------------
def _cell(s):
    return str(s).replace("|", "/").replace("\n", " ")


def render_md(rep):
    m = rep["meta"]
    L = ["# %s — %s (%s)" % (m["header"], m["title"], m["product_type"]), "",
         "**%s**%s  " % (m["site"], ("  |  **MISSION #** %s" % m["mission_id"]) if m.get("mission_id") else ""),
         "**ISSUED** %s  |  **VALID** %s (%s)  |  **TAF USED** %s  " % (m["issued"], m["valid"], m["date"], m["taf"]),
         "**CRITERIA** %s" % m["criteria"], ""]
    for s in rep["sections"]:
        L.append("## " + s["title"])
        L.append("")
        for p in s["paras"]:
            L += [p, ""]
        if s["table"]:
            t = s["table"]
            L.append("| " + " | ".join(t["headers"]) + " |")
            L.append("|" + "|".join("---" for _ in t["headers"]) + "|")
            for r in t["rows"]:
                L.append("| " + " | ".join(_cell(x) for x in r) + " |")
            L.append("")
        for b in s["bullets"]:
            L.append("- " + b)
        if s["bullets"]:
            L.append("")
    return "\n".join(L)


# WxCOP house stoplight colors, from templates/weather_impacts.html (CAPR 70-10
# release-authority tiers) -- reused here instead of the laptop prototype's
# own st-GREEN/YELLOW/RED palette so the MEF page/PDF matches Flight Ops Impacts.
CHIP_COLORS = {"GREEN": "#43a047", "YELLOW": "#fdd835", "RED": "#e53935", "UNKNOWN": "#9e9e9e"}

CSS = """body{font:14px/1.45 system-ui,Arial,sans-serif;margin:1.2em auto;max-width:1100px;padding:0 1em;color:#111}
h1{font-size:1.4em;margin:.2em 0}h2{font-size:1.05em;margin:1.2em 0 .3em;border-bottom:2px solid #223;padding-bottom:2px}
table{border-collapse:collapse;width:100%;font-size:12.5px;margin:.4em 0}th,td{border:1px solid #889;padding:2px 5px;text-align:left}
th{background:#e6e9f2}
.chip-GREEN{background:#43a047;color:#fff}.chip-YELLOW{background:#fdd835;color:#222;font-weight:600}.chip-RED{background:#e53935;color:#fff;font-weight:600}.chip-UNKNOWN{background:#9e9e9e;color:#fff}
.meta{font-size:13px}@media print{body{max-width:none;font-size:11px}}"""


def _inline(s):
    s = _html.escape(s)
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s)


def render_body_html(rep):
    """Just the title/meta/sections markup, no <html>/<head>/<style> -- for
    embedding directly into the WxCOP page template (which supplies its own
    chrome and a shared <style> matching weather_impacts.html)."""
    m = rep["meta"]
    site_line = _html.escape(m["site"])
    if m.get("mission_id"):
        site_line += " &nbsp;|&nbsp; <b>MISSION #</b> %s" % _html.escape(m["mission_id"])
    o = ["<h1>%s — %s (%s)</h1>" % (_html.escape(m["header"]), _html.escape(m["title"]), _html.escape(m["product_type"])),
         "<div class='mef-meta'><b>%s</b><br><b>ISSUED</b> %s &nbsp;|&nbsp; <b>VALID</b> %s (%s) &nbsp;|&nbsp; <b>TAF USED</b> %s<br><b>CRITERIA</b> %s</div>" %
         ((site_line,) + tuple(_html.escape(x) for x in (m["issued"], m["valid"], m["date"], m["taf"], m["criteria"])))]
    for s in rep["sections"]:
        o.append("<h2>%s</h2>" % _html.escape(s["title"]))
        for p in s["paras"]:
            o.append("<p>%s</p>" % _inline(p))
        if s["table"]:
            t = s["table"]
            o.append("<table><tr>" + "".join("<th>%s</th>" % _html.escape(h) for h in t["headers"]) + "</tr>")
            for r in t["rows"]:
                o.append("<tr>" + "".join(
                    "<td class='chip-%s'>%s</td>" % (c, c) if c in ("GREEN", "YELLOW", "RED", "UNKNOWN") else "<td>%s</td>" % _html.escape(str(c))
                    for c in r) + "</tr>")
            o.append("</table>")
        if s["bullets"]:
            o.append("<ul>" + "".join("<li>%s</li>" % _inline(b) for b in s["bullets"]) + "</ul>")
    return "\n".join(o)


def render_html(rep):
    """Standalone document (doctype/head/style + body) -- for the share-link
    and email-attachment HTML, where there's no surrounding WxCOP page."""
    m = rep["meta"]
    return ("<!doctype html><html><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            "<title>%s</title><style>%s</style></head><body>%s</body></html>" %
            (_html.escape(m["header"] + " MEF " + m["site"]), CSS, render_body_html(rep)))


def render_pdf(rep):
    """Generic reportlab renderer: walks rep['sections'] the same way
    render_html/render_md do, so it stays in sync with the engine instead
    of needing its own hand-maintained field list."""
    from io import BytesIO
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import inch
    from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, ListFlowable, ListItem

    buf = BytesIO()
    doc = SimpleDocTemplate(buf, pagesize=landscape(letter), topMargin=0.5 * inch, bottomMargin=0.5 * inch,
                             leftMargin=0.5 * inch, rightMargin=0.5 * inch)
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("h1", parent=styles["Heading1"], fontSize=14, spaceAfter=4)
    h2 = ParagraphStyle("h2", parent=styles["Heading2"], fontSize=11, spaceBefore=10, spaceAfter=4)
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=8.5, leading=11)
    meta = ParagraphStyle("meta", parent=styles["BodyText"], fontSize=9, leading=13)

    def inline_pdf(s):
        return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", _html.escape(s))

    m = rep["meta"]
    site_line = _html.escape(m["site"])
    if m.get("mission_id"):
        site_line += " &nbsp; | &nbsp; <b>MISSION #</b> %s" % _html.escape(m["mission_id"])
    story = [
        Paragraph("%s — %s (%s)" % tuple(_html.escape(x) for x in (m["header"], m["title"], m["product_type"])), h1),
        Paragraph("<b>%s</b><br/><b>ISSUED</b> %s &nbsp; | &nbsp; <b>VALID</b> %s (%s) &nbsp; | &nbsp; <b>TAF USED</b> %s<br/><b>CRITERIA</b> %s" %
                  ((site_line,) + tuple(_html.escape(x) for x in (m["issued"], m["valid"], m["date"], m["taf"], m["criteria"]))), meta),
        Spacer(1, 6),
    ]
    for s in rep["sections"]:
        story.append(Paragraph(_html.escape(s["title"]), h2))
        for p in s["paras"]:
            story.append(Paragraph(inline_pdf(p), body))
        if s["table"]:
            t = s["table"]
            data = [t["headers"]] + [[_cell(x) for x in r] for r in t["rows"]]
            tbl = Table(data, repeatRows=1)
            style = [("GRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#889")),
                     ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e6e9f2")),
                     ("FONTSIZE", (0, 0), (-1, -1), 7),
                     ("VALIGN", (0, 0), (-1, -1), "TOP")]
            for ri, row in enumerate(t["rows"], start=1):
                for ci, val in enumerate(row):
                    if val in CHIP_COLORS:
                        style.append(("BACKGROUND", (ci, ri), (ci, ri), colors.HexColor(CHIP_COLORS[val])))
                        if val in ("GREEN", "RED"):
                            style.append(("TEXTCOLOR", (ci, ri), (ci, ri), colors.white))
            tbl.setStyle(TableStyle(style))
            story.append(tbl)
            story.append(Spacer(1, 6))
        if s["bullets"]:
            items = [ListItem(Paragraph(inline_pdf(b), body)) for b in s["bullets"]]
            story.append(ListFlowable(items, bulletType="bullet", leftIndent=14))
            story.append(Spacer(1, 4))
    doc.build(story)
    return buf.getvalue()


def render(rep, fmt):
    if fmt == "html":
        return render_html(rep)
    if fmt == "pdf":
        return render_pdf(rep)
    if fmt == "json":
        return json.dumps(rep, indent=1, default=str)
    return render_md(rep)
