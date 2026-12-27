# GALWEM ingest — scoping notes

Status: **scoped, not started**. Gerry's direction (2026-12-27): prototype
after the Azure migration, not on current infrastructure -- build the
feed/network-path piece once, against the real target environment. This
doc exists so the reasoning doesn't have to be reconstructed later.

Gerry will see 2nd Weather Squadron colleagues at the AMS conference in
early-to-mid January 2027 (~2 weeks out from 2026-12-27) and plans to raise
both open questions below there -- that conversation is the real next
step for both of them, ahead of anything we'd do in code.

## Why

MISSIONWATCH and the MEF builder both generate synthetic ("Auto-TAF
(unofficial)") TAF text on the fly for airfields that have no real TAF, by
pulling a forecast grid and running it through a decoder
(`scripts/mission_taf_extract.py`, currently RRFS 2dfld). That's civilian
model guidance with no official standing.

GALWEM (Global Air-Land Weather Exploitation Model) is the USAF's own
operational global model, run 4x/day (00/06/12/18Z), and is itself the
basis for Bifrost's existing official auto-TAF product at a select set of
sites. Two distinct things follow from that, and this scoping is about the
second one:

1. **Bifrost's own GALWEM-based auto-TAFs** are already an official
   product at the sites they cover. If we can get *that output* (not the
   raw model), it's a strictly better source than anything we'd build --
   same tier as the existing AF Weather KQ-placeholder TAF path in
   `mef_engine._db_taf()` (15th OWS/26th OWS TAFs for KBAK/KDTO
   activations). Worth checking whether this is obtainable before building
   anything else -- it would make most of the rest of this doc unnecessary
   for Bifrost-covered fields.
2. **For fields Bifrost doesn't cover** -- which is the actual gap
   MISSIONWATCH/MEF's synthetic-TAF logic exists to fill -- the fallback
   today is RRFS. Replacing that fallback's model source with GALWEM would
   give every non-TAF airfield a forecast built on the USAF's own model
   instead of a civilian one, without waiting on Bifrost's site list to
   grow.

This doc scopes #2: a GALWEM-driven version of
`mission_taf_extract.py`'s synthetic-TAF generator, as a new tier in
`mef_engine.get_taf()`'s fallback chain (real TAF -> GALWEM synthetic ->
RRFS synthetic), not a replacement for checking #1 first.

## Open question #1 (biggest blocker): where does the feed actually come from

RRFS/HRRR/GFS are all pulled from NOMADS over plain HTTPS -- ordinary
internet access, no special network path, confirmed working during the
wxcop610 Azure-sizing sandbox work. GALWEM is **not** on NOMADS.

**Resolved/named (2026-12-27):** AF Weather has a formal mechanism for
this -- "Machine to Machine" (M2M), which AF Weather initiates on their
end for a given dataset once a request is made. This is a named,
confirmed process, not a guess -- the open part is *when* to actually ask
for it. Gerry's call: request the M2M feed once, timed to the Azure
migration (no point standing one up against today's network path if
Azure's egress/ingress posture, or a GovCloud requirement, changes what's
reachable) -- but he can go ahead and raise the possibility of a
prototype with 2nd Weather Squadron contacts now, ahead of the formal
request, including at the upcoming AMS conference.

Still worth confirming once the M2M request is actually made:

- What GALWEM is delivered as over M2M -- full global grid, or already
  subset to a domain -- and whether that domain covers CAP's full
  operating area (CONUS+AK+HI+PR+Guam, per
  [[feedback_cap_operating_area_not_conus_only]], MISSIONWATCH/MEF's
  existing area constraint) or needs subsetting on our end.
- Whether Bifrost's own GALWEM-based auto-TAF output (see "Why" above) is
  itself obtainable via the same M2M mechanism, or a separate one -- if
  so, that may be worth requesting instead of/alongside the raw model for
  Bifrost-covered sites.
- Expected latency/file size over M2M, to size the Azure-side fetch
  cadence and cache TTL (see "Where this plugs into the existing code").

## Open question #2: decoding it

GALWEM is GRIB2, but downstream of the UK Met Office Unified Model, not
NCEP. That matters for decoding. Gerry plans to raise the GRIB2 data
dictionary question directly with 2nd Weather Squadron colleagues at the
AMS conference (~early-to-mid January 2027) -- getting the real answer
from the people who actually package GALWEM into GRIB2 beats guessing
from the UM's own public documentation, so treat everything below as the
starting hypothesis to bring to that conversation, not a conclusion:

- `mission_taf_extract.py`'s existing decode path (rasterio + GDAL's GRIB
  driver, matching on `GRIB_ELEMENT`/`GRIB_SHORT_NAME` tags) works because
  NCEP products use WMO-standard parameter tables GDAL already knows how to
  label. UM-heritage GRIB2 often carries center-specific/local table
  parameters (historically exposed as STASH codes in UM's native format);
  depending on how AFWA repackages GALWEM into GRIB2, GDAL may or may not
  resolve those to friendly element names the same way. This needs
  verifying against a real sample file before assuming the existing
  decode pattern just works.
- The UK Met Office publishes the Unified Model's own parameter/STASH
  dictionary -- Gerry's point that it's "a good start" for the data
  dictionary is the right starting reference, but the actual GRIB2
  parameter numbers GALWEM ships under (discipline/category/parameter,
  or a local table override) need to be confirmed against a real file,
  not assumed from the UM STASH list alone, since AFWA's repackaging step
  is the actual authority on what ends up in the GRIB2 headers we'd
  receive.
- Fields actually needed for a synthetic TAF (matching what
  `mission_taf_extract.py` extracts from RRFS today): 2m temp/dewpoint,
  10m wind (dir/speed/gust if available), ceiling (cloud-base height or a
  usable proxy), visibility or a proxy (precip type/rate, cloud cover),
  total cloud cover. Need to confirm GALWEM's native output actually
  carries all of these at a usable resolution/levels -- global models
  don't always carry the same surface-diagnostic field set NCEP's
  CONUS-focused models do.

## Where this plugs into the existing code

Mirrors the existing RRFS pattern closely, so the integration shape is
already known even though the ingest/decode internals are new:

- New `scripts/galwem_wind_fetch.py` (fetch+cache, parallel to
  `rrfs_wind_fetch.py`) and `scripts/galwem_taf_extract.py`
  (`generate_tafs_for()`-equivalent, parallel to `mission_taf_extract.py`).
- New `_galwem_taf_batch(icaos, now, until)` in `mef_engine.py`, parallel
  to the existing `_model_taf_batch()` (RRFS), with its own cache dict
  (`_GALWEM_TAF_CACHE`) -- cadence is 4x/day instead of RRFS's hourly, so
  the cache TTL should be much longer (hours, not 15 min) and the
  "which cycle is actually available yet" probe (`mef_target_times()`'s
  RRFS equivalent) needs its own publication-lag assumption, likely closer
  to GFS's lag pattern than RRFS's near-real-time one given GALWEM's
  4x/day synoptic-only cadence.
- `get_taf(icao, model_batch)` gains a GALWEM batch parameter and checks
  it between `_db_taf()` (real TAF) and the RRFS batch -- real TAF >
  GALWEM synthetic > RRFS synthetic. MISSIONWATCH's `missionwatch_engine.py`
  and MEF's `mef_api.py` both already call `get_taf()` through the same
  signature, so neither needs its own changes once `mef_engine.py` grows
  the new tier -- confirmed by reading both call sites, this was a
  deliberate shared chokepoint, not an accident.
- Source label should follow the terse convention just adopted for RRFS
  ("RRFS Auto-TAF (unofficial)") -- something like "GALWEM Auto-TAF
  (unofficial)", still clearly marked as not an official forecast product
  unless/until it's confirmed to be Bifrost's own official output (open
  question #1 above) rather than our own model-grid synthesis.

## Next steps (in order)

1. **~Jan 2027, AMS conference**: Gerry raises both open questions with
   2nd Weather Squadron colleagues in person -- GRIB2 data dictionary
   (open question #2), and the possibility of a prototype M2M feed (open
   question #1), including whether Bifrost's own GALWEM-based auto-TAF
   output is obtainable the same way for non-covered-site expansion.
2. Once Azure migration work actually starts: formally request the M2M
   feed, timed to the new environment so the network-path question gets
   answered once against the real target, not twice.
3. Get a real GALWEM GRIB2 sample file (via the M2M feed or whatever 2nd
   WS provides at AMS) and confirm field coverage + how GDAL/rasterio
   labels its parameters, before writing any fetch code -- this
   determines whether the existing `GRIB_ELEMENT`-tag decode pattern is
   reusable or needs a different approach (e.g. cfgrib with an explicit
   UM parameter table, matching the grib-table complexity already known
   from `ingest_glmp_impacts.py`'s cfgrib/eccodes usage).
4. Only then: build `galwem_wind_fetch.py` + `galwem_taf_extract.py` +
   the `mef_engine.py` fallback-chain change, reusing the RRFS pattern's
   shape throughout.
