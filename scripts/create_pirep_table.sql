-- PIREPs (Pilot Reports), decoded from raw LDM text (ingest_pirep.py) and,
-- later, CAP mission PIREPs (source='CAP_MISSION', see MISSIONWATCH work).
-- Feeds MISSIONWATCH's icing/turbulence threshold checks (DAFI 15-129
-- Attachment 2, Table A2.1, rules 2-3) -- no automated TAF/METAR source
-- carries icing/turbulence, only pilot reports do.
CREATE TABLE IF NOT EXISTS observations.pirep (
    id                    BIGSERIAL PRIMARY KEY,
    report_time           TIMESTAMP NOT NULL,
    is_urgent             BOOLEAN NOT NULL DEFAULT FALSE,
    ov_text               VARCHAR(32),
    location              geometry(Point, 4326),
    flight_level          VARCHAR(8),
    aircraft_type         VARCHAR(16),
    sky_condition         VARCHAR(64),
    temp_c                REAL,
    wind_dir_deg          SMALLINT,
    wind_speed_kt         SMALLINT,
    turbulence_intensity  VARCHAR(16),
    turbulence_type       VARCHAR(16),
    turbulence_altitude   VARCHAR(16),
    icing_intensity       VARCHAR(16),
    icing_type            VARCHAR(16),
    icing_altitude        VARCHAR(16),
    remarks               TEXT,
    raw_text              TEXT NOT NULL,
    raw_text_hash         VARCHAR(64) NOT NULL,
    source                VARCHAR(16) NOT NULL DEFAULT 'FAA_RELAY',
    mission_id            INTEGER,
    created_at            TIMESTAMP NOT NULL DEFAULT NOW()
);

CREATE UNIQUE INDEX IF NOT EXISTS uix_pirep_raw_text_hash
    ON observations.pirep (raw_text_hash);
CREATE INDEX IF NOT EXISTS idx_pirep_report_time
    ON observations.pirep (report_time DESC);
CREATE INDEX IF NOT EXISTS idx_pirep_location
    ON observations.pirep USING GIST (location);
CREATE INDEX IF NOT EXISTS idx_pirep_turbulence
    ON observations.pirep (turbulence_intensity) WHERE turbulence_intensity IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_pirep_icing
    ON observations.pirep (icing_intensity) WHERE icing_intensity IS NOT NULL;
