ALTER TABLE message_sends ADD IF NOT EXISTS command_origin text;

-- @down
ALTER TABLE message_sends DROP IF EXISTS command_origin;
