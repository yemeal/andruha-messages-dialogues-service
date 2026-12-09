ALTER TABLE message_history ADD IF NOT EXISTS sender_id uuid;

-- @down
ALTER TABLE message_history DROP IF EXISTS sender_id;
