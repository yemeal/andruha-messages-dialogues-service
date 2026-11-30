ALTER TABLE canonical_rows ADD IF NOT EXISTS has_archived boolean;

CREATE TABLE IF NOT EXISTS group_command_archive (
    dialog_id uuid,
    command_id uuid,
    command_kind text,
    revision bigint,
    intent text,
    result text,
    PRIMARY KEY ((dialog_id, command_id))
);

-- @down
DROP TABLE IF EXISTS group_command_archive;
ALTER TABLE canonical_rows DROP IF EXISTS has_archived;
