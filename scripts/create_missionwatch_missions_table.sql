-- Ad hoc / real-world MISSIONWATCH missions, indexed by the real CAP
-- mission number (e.g. 27-A-0001) rather than an internal serial id, so a
-- URL carrying ?mission_id=27-A-0001 is both the shareable link and the
-- real-world identifier aircrew/staff already use -- no separate lookup.
CREATE TABLE IF NOT EXISTS observations.missionwatch_missions (
    mission_id    VARCHAR(16) PRIMARY KEY,
    mission_name  TEXT,
    primary_icao  VARCHAR(8) NOT NULL,
    satellites    TEXT[] NOT NULL DEFAULT '{}',
    created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMP NOT NULL DEFAULT NOW()
);
