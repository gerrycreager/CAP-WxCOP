"""
mef_clusters.py -- Named airfield-cluster presets for the MEF builder page.

Generalizes the per-cluster AIRPORTS dict pattern duplicated in
mission_taf_extract.py and mef_cluster_outlook.py (both KBAK's 9-field set)
into shared, named presets that mef_api.py selects by key. Field lists are
station_id only here -- lat/lon/elevation/name all come from
observations.airports via the existing join pattern in weather_impacts_api.py,
no need to duplicate that data a third time.

KBAK cluster matches mission_taf_extract.py's AIRPORTS dict exactly (built
2026-09-21, corrected KMJQ/I34 typos with Gerry). NESA/MAS reuses the same
fields per Gerry (2026-12-02) -- same training area, different mission
label only.

KUWL added back 2026-12-02: the real RPP MEF sample PDF and Gerry's own
laptop MEF prototype both used KUWL (New Castle-Henry County, has real
METAR reporting); the 2026-09-21 "correction" replaced it with KI34
(Greensburg, no reporting) -- both are real, distinct airports near KBAK.
Gerry confirmed 2026-12-02: use both, not either/or.

KDTO cluster derived 2026-12-02 from frequency analysis of
~gerry/CAP/Weather/WxCOP/MEF/AirSorties_25-T-4656.xlsx (DepartureLocation/
Destination columns across ~300 real sorties): KXBP(78), KGLE(63), KF00(62),
KLUD(53), KMWL(50), KGYI(40), KTKI(26), KSWI(25), K7F3(4). K7F3 is a clear
usage outlier but Gerry asked to include it anyway for parity with KBAK's
9-field count. All 9 confirmed as real station_ids in observations.airports.
"""

RPP_SYLLABUS = ("Planned sorties: two 1.5-hour local familiarization flights per instructor/Airman team; "
                "straight-and-level flight, airspeed changes, normal turns, climbs and descents. "
                "Ground reference not required. VFR-on-top not required.")
RPP_PROGRAM_CONSTRAINT = ("Aircraft remain at or above 1,000 ft AGL or minimum safe altitude, whichever is higher, "
                          "except during takeoff and landing. Instructor pilots retain final authority for aircraft "
                          "operation; safety supersedes the training objective.")

PRESETS = {
    'rpp_kbak': {
        'label': 'RPP -- KBAK',
        'mission_type': 'RPP',
        'header': 'Civil Air Patrol - RPP',
        'criteria': 'capr7010_afam',
        'window_start': '1015',
        'window_end': '2200',
        'primary': 'KBAK',
        'satellites': ['KOVO', 'KMQJ', 'KSER', 'KBFR', 'KGEZ', 'KUWL', 'KI34', 'KHLB', 'KCEV'],
        'syllabus': RPP_SYLLABUS,
        'program_constraint': RPP_PROGRAM_CONSTRAINT,
    },
    'rpp_kdto': {
        'label': 'RPP -- KDTO',
        'mission_type': 'RPP',
        'header': 'Civil Air Patrol - RPP',
        'criteria': 'capr7010_afam',
        'window_start': '1300',
        'window_end': '2200',
        'primary': 'KDTO',
        'satellites': ['KXBP', 'KGLE', 'KF00', 'KLUD', 'KMWL', 'KGYI', 'KTKI', 'KSWI', 'K7F3'],
        'syllabus': RPP_SYLLABUS,
        'program_constraint': RPP_PROGRAM_CONSTRAINT,
    },
    'nesa_mas': {
        'label': 'NESA -- MAS',
        'mission_type': 'NESA',
        'header': 'Civil Air Patrol - NESA',
        'criteria': 'capr7010_afam',
        'window_start': '1015',
        'window_end': '2200',
        # Same training area/field set as RPP/KBAK -- Gerry confirmed
        # 2026-12-02 NESA uses the same airfields generally.
        'primary': 'KBAK',
        'satellites': ['KOVO', 'KMQJ', 'KSER', 'KBFR', 'KGEZ', 'KUWL', 'KI34', 'KHLB', 'KCEV'],
        'syllabus': "NESA mission profile -- TODO: Gerry to provide syllabus text (currently reusing RPP's).",
        'program_constraint': RPP_PROGRAM_CONSTRAINT,
    },
}


def get_preset(key):
    return PRESETS.get(key)


def preset_list():
    """[(key, label, mission_type), ...] for populating a picker UI."""
    return [(k, v['label'], v['mission_type']) for k, v in PRESETS.items()]
