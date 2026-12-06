CREATE TABLE IF NOT EXISTS kafka_command_rejections (
    command_id uuid PRIMARY KEY,
    result text
);

-- @down
DROP TABLE IF EXISTS kafka_command_rejections;
