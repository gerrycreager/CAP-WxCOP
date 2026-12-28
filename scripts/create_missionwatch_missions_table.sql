-- Ad hoc / real-world MISSIONWATCH missions, indexed by the real CAP
-- mission number (e.g. 27-A-0001) rather than an internal serial id, so a
-- URL carrying ?mission_id=27-A-0001 is both the shareable link and the
-- real-world identifier aircrew/staff already use -- no separate lookup.
-- criteria names a profile in scripts/mef_criteria.toml (capr7010_afam or
-- capr7010_corporate) -- which CAPR 70-10 weather gate missionwatch_engine's
-- checks (e.g. the ceiling check) should apply to this mission. Defaults to
-- the VFR-only AFAM gate, the common case (e.g. cadet Flight Academy
-- missions can't legally continue under IFR at all).
CREATE TABLE IF NOT EXISTS observations.missionwatch_missions (
    mission_id    VARCHAR(16) PRIMARY KEY,
    mission_name  TEXT,
    primary_icao  VARCHAR(8) NOT NULL,
    satellites    TEXT[] NOT NULL DEFAULT '{}',
    criteria      VARCHAR(32) NOT NULL DEFAULT 'capr7010_afam',
    created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMP NOT NULL DEFAULT NOW()
);
