ALTER TABLE user_projection_state ADD IF NOT EXISTS bounds_revision bigint;
ALTER TABLE user_projection_state ADD IF NOT EXISTS published_sequence bigint;
ALTER TABLE user_projection_state ADD IF NOT EXISTS published_card bigint;

CREATE TABLE IF NOT EXISTS user_dialog_bucket_links (
    user_id uuid,
    empty_bucket bigint,
    next_bucket bigint,
    PRIMARY KEY ((user_id, empty_bucket))
);

-- @down
DROP TABLE IF EXISTS user_dialog_bucket_links;
ALTER TABLE user_projection_state DROP IF EXISTS published_card;
ALTER TABLE user_projection_state DROP IF EXISTS published_sequence;
ALTER TABLE user_projection_state DROP IF EXISTS bounds_revision;
