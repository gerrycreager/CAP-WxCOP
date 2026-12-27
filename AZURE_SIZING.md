# wxcop610 Azure-sizing sandbox

Working notes for the effort to size WxCOP's eventual Azure footprint using
a local KVM sandbox (`wxcop610`, a Dell R610) before committing real Azure
spend. This branch exists to document that work separately from
`distributed_arch`'s current r815/data1/data2 production topology, which
this sandbox doesn't change.

## Why a sandbox instead of guessing

Current production host specs are nameplate, not real usage — r815/data1/
data2 combined use only ~9.5GB RAM today despite being provisioned for far
more. Rather than translate nameplate specs into Azure SKUs (expensive and
almost certainly wrong), `wxcop610` hosts VMs that mirror each production
role, run the real stack, and get sized off *observed* resource use under
real load.

## Topology

Originally planned as a 3-VM mirror (one VM per production host). Pivoted
to **2 VMs** after recognizing the 3-VM split was replicating artifacts of
which physical box happens to own which disk/NIC in production (r815 being
the only externally-routed host; an NFS hop from data1 to r815 that exists
only because of that), not real logical requirements. Neither constraint
exists on Azure.

- **`data1-sandbox`** (192.168.0.237): ingest + MRMS render + satellite +
  NEXRAD3 + the full web app, consolidated onto one VM. Currently vCPU/RAM
  under active test (see Findings).
- **`data2-sandbox`** (192.168.0.238): Postgres 18 + PostGIS 3.7, real
  `avwx_data` schema restored from production.
- `r815-sandbox` (192.168.0.236): built during the original 3-VM pass, kept
  running unused as a reference data point for "web role alone" resource
  cost, not torn down.

## Findings

### vCPU count and the renderer's own concurrency cap are two separate levers

`mrms_tile_renderer.py` has a global `N_SLOTS` concurrency cap (not
per-product) across all MRMS render keys. Production's value (4, on data1's
8 real cores) is deliberately conservative — it reserves headroom for
NEXRAD2/other feeds real data1 also runs, *and* accounts for a known
hardware fault on that specific box under sustained full-core load (see
`CLAUDE.md` / data1 hardware-degradation notes) — it is not a clean
Azure-relevant number.

Bumping the sandbox VM from 4→8 vCPU alone did **not** fix a diverging
render backlog — `N_SLOTS` has to be raised to match available cores, or
the extra vCPUs sit idle while the renderer still throttles itself. Both
levers must be sized together.

### AzShear is structurally unable to meet its own posting cadence

Isolated, zero-contention timing on a real archived frame: a single AzShear
render takes **196s at full resolution (z10)**, against its own **120s**
MRMS posting cadence — a problem no amount of vCPU fixes, since each new
frame already takes longer to render than the next one takes to arrive.
This independently reproduces (and explains) production's own
`ac960fb` finding from 2026-11-20 (~253s avg measured there), which already
disabled AzShear's PIPE render rule on real data1 (raw FILE archival kept
live).

A z8 zoom cap (mirroring composite's own existing z8 fix, commit
`50dd1924`) brought AzShear down to 83s/frame — comfortably under cadence.
However, **AzShear has been eliminated from WxCOP's product set entirely**
(not just capped) as a scope decision: it's a specialized rotation/
mesocyclone-detection product whose primary audience is NWS-forecaster-level
tornado-warning diagnosis, not CAP's operational mission needs (CAP members
already get the actionable version of that signal — a tornado warning —
via the VTEC/WWA feed WxCOP already ingests). Raw AzShear archival stays
live on real production in case a possible future standalone
radar-diagnostics tool (see "formal AWIPS-like tool" idea, not yet scoped)
wants it later.

Real data1 was already in the post-elimination state before this session
started (rendering off since Nov 20); the sandbox had been testing a
heavier-than-real synthetic workload (6 MRMS products including AzShear)
until this was caught and corrected.

### Full operational stack (MRMS + satellite + NEXRAD3 + web)

Wired real satellite (GOES-18/19 ABI L1b `PIPE`-based archival — never
`FILE`, per the documented 2026-07-10 HDF5-corruption finding — plus GLM
lightning `FILE` archival + DB ingest) and NEXRAD3 (NIDS archival + PNG
rendering, matching production's own "essential products only" scope:
PNG generation enabled only for N0Q/N0B, matching data1's 2026-02-08
88%-load-reduction optimization) onto the sandbox, to measure the true
"going operational" resource number rather than MRMS alone.

Two EXEC-path bugs found and fixed (sandbox-only, both simple
environment-setup gaps, not logic bugs):
- `nids2geopng` needed `/home/ldm/etc/radar_sites.csv` (radar site →
  lat/lon lookup for georeferencing), copied verbatim from production.
- `ingest_glm_file.py` needed its log directory
  (`/home/ldm/var/logs/cap_wxcop/`) created — it didn't exist on the
  sandbox.

Adding satellite+NEXRAD3 on top of MRMS measurably degraded MRMS render
latency at 6 vCPU (composite lag grew from ~1min to 3-5min) — the extra
EXEC load competes for the same cores. 8 vCPU restored composite/lightning
to ~2min lag (essentially one posting cycle behind, near the practical
ceiling given the 2-minute cadence itself).

### Current status (end of 2026-12-27 session)

AzShear eliminated from the sandbox's product set to match the corrected
(real, current) production workload. Re-running the 6 vCPU test against
this lighter, accurate workload — load and memory both look materially
healthier than the AzShear-inclusive 6 vCPU test earlier in the session, so
6 vCPU may turn out sufficient after all for the true current production
load; final confirmation pending a full soak.

## Phase 4 — Azure SKU / cost estimate (preliminary, MRMS-only basis)

Derived from Microsoft Learn docs + CloudPrice.net (Linux, East US, PAYG,
×730h/month) before the satellite/NEXRAD3/AzShear corrections above — needs
a refresh once the corrected full-stack numbers are final:

- Compute (ingest+render+web): **F8s_v2** (8 vCPU/16GB) ≈ $0.338/hr ≈
  $247/mo. No 6-vCPU SKU exists in Fsv2 or Dsv5 — both jump 4→8.
- Database: **D4s_v5** (4 vCPU/16GB) ≈ $0.192/hr ≈ $140/mo, sized off
  production data2's own light real usage (not a sandbox load test).
- Storage: Premium SSD v2 (fsync/WAL-durability-appropriate, per the
  original plan's own flagged concern) ≈ $12-35/mo depending on
  provisioned IOPS/throughput above the free baseline.
- **Combined estimate: ~$400-420/month PAYG**, explicitly excluding
  satellite/NEXRAD3 (not yet wired in when this estimate was produced) and
  without RI/Savings-Plan discounts (rough planning rule of thumb: ~30%
  off at 1yr commit, ~50% at 3yr, not a quoted Microsoft figure for this
  SKU family).

This will be revised once the corrected (no-AzShear, full-stack) vCPU
requirement is confirmed.

## Open / not yet done

- Confirm whether 6 vCPU or 8 vCPU is the real final answer for the
  corrected full-stack workload.
- `r815-sandbox` (web-only) and `data2-sandbox` (DB) have never been
  independently load-tested — current Phase 4 DB sizing leans on real
  production data2's light actual usage, not a sandbox test.
- Revised Phase 4 cost estimate once vCPU sizing is final.
