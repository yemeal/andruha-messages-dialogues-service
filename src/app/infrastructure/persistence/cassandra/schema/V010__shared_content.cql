CREATE TABLE IF NOT EXISTS shared_positions (
    dialog_id uuid,
    kind text,
    bucket bigint,
    position bigint,
    PRIMARY KEY ((dialog_id, kind, bucket), position)
) WITH CLUSTERING ORDER BY (position DESC);

CREATE TABLE IF NOT EXISTS shared_buckets (
    dialog_id uuid,
    kind text,
    block_id bigint,
    bucket bigint,
    PRIMARY KEY ((dialog_id, kind, block_id), bucket)
) WITH CLUSTERING ORDER BY (bucket DESC);

CREATE TABLE IF NOT EXISTS shared_coverage (
    dialog_id uuid PRIMARY KEY,
    first_position bigint
);

-- @down
DROP TABLE IF EXISTS shared_coverage;
DROP TABLE IF EXISTS shared_buckets;
DROP TABLE IF EXISTS shared_positions;
