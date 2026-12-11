# Working on WxCOP (cap_winds_app)

Read `OVERVIEW.md` (what this is, for a non-developer) and `ARCHITECTURE.md`
(how it's put together, `DISTRIBUTED_ARCH.md` for exact host/IP/storage
detail) first if you haven't. This file is house rules and gotchas — things
that aren't obvious from the code alone and have already caused a real
problem once.

## LDM / data pipeline

- **Reload LDM with `systemctl restart ldm` only** — never `ldmadmin
  pqactHup`, never kill/HUP `pqact` directly. `sysctl_admin.py`'s
  LDM-control code shells to `systemctl restart|stop|start ldm` exclusively
  and is the only in-repo mechanism for this; `README.md` still documents
  `ldmadmin pqactHup` in one place, which is stale and should not be
  followed.
- **Cache pruning always goes through `~ldm/bin/scour.py` /
  `scour.conf`, never bespoke cleanup code.** `infrastructure/ldm/
  scour.conf` is explicit that **data1's** copy is the live, authoritative
  one (the host that actually owns `/LDM`'s physical storage) — r815's copy
  is a dead leftover from before the NFS migration and should not be synced
  to or trusted.
- **GOES ABI/satellite LDM rules must use `PIPE -close`, never `FILE
  -close`.** `infrastructure/ldm/pqact_satellite.conf` documents a real
  2026-07-10 finding: `FILE -close` produced ~43-67% HDF5 corruption on
  these products.
- RRFS fetches must read NOMADS's `/rrfs/prod/` tree. The old `/rrfs/para/`
  tree was retired 2026-10-14 when RRFS went fully operational — don't
  reintroduce a `para` path in new fetch code.

## WSGI / deploy

- The real WSGI entrypoint is `cap_winds.wsgi` — `touch` that to reload,
  not `app.wsgi` (a zero-byte decoy, per `README.md`). `cap_winds.wsgi`
  also explicitly sets `PROJ_DATA`/`PROJ_LIB` to `/usr/share/proj`, a
  required fix for rasterio CRS transforms that otherwise fail silently
  under mod_wsgi — don't remove those two env lines.
- **data2 has no external network interface at all** — r815 is the only
  externally-routed host (`DISTRIBUTED_ARCH.md`, corrected 2026-09-01 after
  a stale IP reference was found in docs). Don't assume data2 is reachable
  from outside the LAN when writing or debugging anything.

## Security / auth

- **Any new admin-capable route must use `@login_required_json`.** Commit
  `acf17cc` found two MEF email routes shipped with zero auth — unlike
  every other admin blueprint (`sysctl_admin.py`, `kq_admin.py`,
  `wxcop_geo_admin.py`) — plus a real `msmtp` argv-injection bug from
  under-validating an email field. Check any new external-command-invoking
  route against both of these before shipping it.

## Rendering / ingest gotchas

- MESH radar rendering (`mesh`, `mesh_max_30min`, `mesh_max_60min`) is
  currently paused on data1 to relieve CPU load — composite and raw MESH
  archival stay live. The MESH button is hidden on the frontend rather than
  left pointing at a dead end; don't re-enable it without first checking
  whether rendering capacity has actually been restored.
- MRMS composite rendering has its own `max_zoom_conus` cap (z8), separate
  from other products' zoom range — it was found drifting to z10 and
  blowing past the 2-minute posting cadence. Don't raise it without
  re-timing a real render first.
- `ingest_glmp_impacts.py`'s hourly cron calls `os._exit(0)` right after
  explicit DB/lock cleanup, skipping Python's normal interpreter teardown.
  This is deliberate, not a bug to "fix" — normal teardown was segfaulting
  on cfgrib/eccodes native cleanup after every single successful run.
