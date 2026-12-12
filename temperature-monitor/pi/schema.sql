CREATE TABLE IF NOT EXISTS temperature_readings (
    location text NOT NULL CHECK (location IN ('outside', 'room', 'downstairs')),
    boot_id bigint NOT NULL CHECK (boot_id BETWEEN 0 AND 4294967295),
    sequence integer NOT NULL CHECK (sequence BETWEEN 0 AND 65535),
    temperature_raw smallint NOT NULL CHECK (temperature_raw BETWEEN -880 AND 2000),
    temperature_c numeric(7, 4) GENERATED ALWAYS AS (temperature_raw / 16.0) STORED,
    received_at timestamptz NOT NULL,
    rssi_dbm smallint NOT NULL,
    PRIMARY KEY (location, boot_id, sequence)
);

CREATE INDEX IF NOT EXISTS temperature_readings_location_time_idx
    ON temperature_readings (location, received_at DESC);

CREATE OR REPLACE VIEW latest_temperatures AS
SELECT locations.location,
       r.received_at,
       r.temperature_c,
       round(r.temperature_c * 9 / 5 + 32, 2) AS temperature_f,
       now() - r.received_at AS age,
       r.rssi_dbm
FROM (VALUES ('outside'), ('room'), ('downstairs')) AS locations(location)
LEFT JOIN LATERAL (
    SELECT received_at, temperature_c, rssi_dbm
    FROM temperature_readings
    WHERE location = locations.location
    ORDER BY received_at DESC
    LIMIT 1
) AS r ON true;
