# WxCOP — Architecture

This is the conceptual map for a contributor: how data gets in, where it
lives, and how it becomes the pages at `/CAP_WxCOP/*`. For "how do I deploy
a change" see `README.md`; this doc is "how is the system put together."

## Three-host layout

WxCOP runs across three hosts, split by role. `DISTRIBUTED_ARCH.md` is the
precise source of truth for exact IPs/storage layout/load numbers — this
section is just the summary; don't let the two drift apart.

- **r815** — the public-facing relay. Apache + mod_wsgi (this app), plus the
  MapServer/MapCache stack that serves radar, satellite, and the self-hosted
  FAA sectional charts as map tiles. Does no heavy data processing itself.
- **data1** — ingest and rendering. Unidata LDM receives MRMS radar and other
  NOAAPort feeds continuously; `pqact` rules pipe matching products into
  renderer scripts (e.g. `mrms_tile_renderer.py`) that turn GRIB2 into
  Leaflet-ready PNG tile pyramids. MESH rendering is currently paused here
  to relieve CPU load (composite and raw MESH archival stay live; the MESH
  button is hidden on the frontend rather than left as a dead end).
- **data2** — PostgreSQL/PostGIS. All structured observation and model data
  (METAR/TAF, soundings, WPC fronts, NHC tropical tracks, NASR aviation
  features, MADIS surface obs) lives here, queried live by the Flask app.
  Has no external network interface at all — r815 is the only externally-
  routed host.

The Flask app itself (`app.py` and its blueprints) runs on r815 and talks to
data2's Postgres for anything structured, and to r815's own MapServer/
MapCache for anything raster-tiled.

## Data flow, by source

```
NOAAPort/MRMS  --LDM-->  data1 (pqact + renderer scripts)  --tiles-->  r815 MapCache
FAA chart API  --cron -->  self-hosted raster pipeline (crop/warp/mosaic)  -->  r815 MapCache
NOAA REST APIs (WPC fronts, NHC tropical, NASR) --cron poll-->  data2 Postgres
HRRR/RRFS model output  --cron fetch-->  data2 / local cache  -->  Flask API  -->  frontend
```

## Subsystems

**MRMS radar.** LDM → `pqact` PIPE rules → `mrms_tile_renderer.py` → PNG tile
pyramid on disk, served by MapCache. Composite reflectivity, MESH hail size,
lightning probability, azimuthal shear. 2-minute render cycle, 30-frame
retention for animation. Composite rendering has its own `max_zoom_conus`
cap (z8) separate from the other products' zoom range, after it was found
drifting to z10 and blowing well past the 2-minute posting cadence; MapCache
is tuned with 4x4 metatiles plus a `mapcache_seed` prewarm pass specifically
to keep cold-tile first-load latency down.

**Self-hosted FAA VFR sectional charts.** 55 current-edition charts (CONUS +
AK + HI + Caribbean/PR-VI) fetched directly from `external-api.faa.gov`
(mechanism documented in `data/sectionals/README.md`, credited there to
Charlie Jackson/capgrids.com), cropped to the FAA-defined neatline on all
four edges (only the area inside a chart's printed neatline is accurately
georeferenced — FAA's own documentation), reprojected to EPSG:3857, mosaicked
with GDAL into one VRT, and served through MapServer + MapCache as a WMTS
tileset. Daily cron re-checks each chart's edition date and only re-fetches
on an actual update. Same tile source is reused by AvTrack (a separate app,
same host) and Flight Ops Impacts — one tile source, multiple consumers.

**NASR aviation-detail layer.** Navaids, fixes, airports, heliports, and
runways from FAA's NASR data, plus Class Airspace (B/C/D/E, simplified from
Esri's own raw export) and Obstructions (656,884 records from the FAA
Digital Obstacle File), served as real vector geometry with no zoom ceiling
via `/api/nasr/*`. NavAids reveal by altitude class as zoom increases
(HIGH VORTAC first, down to Terminal/TACAN and everything else last) and
render as FAA-shape-coded SVG icons, not plain circles. The combined
"Aviation Chart" basemap shows this vector layer below zoom 12 and
auto-crosses to the self-hosted sectional raster above it, where the
vector data's own practical detail tops out.

**WPC fronts + NHC tropical overlays.** Poll NOAA's public ArcGIS REST
services directly over HTTPS (not LDM) for WPC surface fronts/pressure
centers and NHC tropical cyclone points/tracks/cones. Rendered with real NWS
front symbology (cold/warm/stationary/occluded pips), not plain colored
lines.

**HRRR/RRFS forecast tools.** Wind constraint maps, smoke forecast overlay,
on-demand forecast soundings (async job + polling, F00–F48, with a
persisted/primed cfgrib message index so the first real request is fast
rather than paying a cold-decode cost), and TAF generation — the latter two
feed mission-specific tooling (a mission's Mission Essential Forecast tool,
and an automated fetch→timeline→PDF→email pipeline for missions that want
one generated on schedule). RRFS fetches read NOMADS's `/rrfs/prod/` tree —
the old `/rrfs/para/` tree was retired 2026-10-14 when RRFS went fully
operational; don't reintroduce a `para` path in new fetch code.

**Observed soundings.** A live BUFR decoder (run as `ldm` via a `pqact`
PIPE) decodes real radiosonde launches as they arrive on NOAAPort, with a
`/observed/stations` map picker for any currently-reporting station rather
than one hardcoded site.

**MEF (Mission Essential Forecast) builder.** `mef_engine.py`/
`mef_clusters.py`/`mef_criteria.toml`/`mef_api.py` drive the MEF page
(`/CAP_WxCOP/mef`), including a Ground Team Activities element: a
multi-site deployment-chain forecast (ICP → marshalling area → search area)
off live RRFS data, with HTML and PPTX briefing-package export
(`scripts/ground_team_mef.py`). A separate email-ingest path
(`ingest_mef_taf_email.py`) picks up forwarded TAF text for the TAF-driven
MEF tooling.

**CWOP registration.** A weekly MADIS CWOP/APRSWXNET Station Table dump is
fetched automatically via Gmail IMAP (`fetch_cwop_registration_email.py`)
and ingested (`ingest_cwop_registration.py`) to enrich station metadata
used elsewhere (e.g. local timezone for stations not reporting in UTC).

**VFR/IFR stoplight.** Converts live METAR + forecast ceiling/visibility
into a go/no-go indicator against CAP's actual release-authority tiers
(FRO/SFRO/CAP-DO) from CAPR 70-10, with per-Wing threshold overrides.

## Pages

| Page | Audience | What it shows |
|---|---|---|
| Enhanced Weather Map (EWMC) | Full operational picture | Everything above, all togglable layers |
| Flight Ops Impacts | Mission planning | Stoplight, wind/smoke forecast, sectional/NASR, TFRs |
| Cadet Weather Impacts | Cadet-facing | A deliberately reduced subset of the above |
| Wind map | Wind-specific | HRRR/RRFS wind constraint analysis only |
| MRMS radar | Radar-specific | Standalone radar animation |

## Why Flask + LDM + PostGIS, not something more "standard"

LDM is the existing, already-trusted mechanism CAP/NOAA partners use for
real-time NOAAPort data — there was no reason to reinvent that ingest path.
PostGIS gives spatial queries (nearest station, feature-in-polygon, etc.)
for free on data that's inherently geographic. Flask blueprints keep each
subsystem (radar, weather, wind, NASR, fronts/tropical) as an independently
testable/deployable unit behind one WSGI app, which is what let this grow
from "a radar page" to the current feature set without a rewrite.
