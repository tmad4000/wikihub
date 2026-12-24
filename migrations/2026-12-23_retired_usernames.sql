-- Usernames given up by a rename or account deletion (wikihub-td1).
-- The app's create_all() also creates this table at startup.
CREATE TABLE IF NOT EXISTS retired_usernames (
    name_hash VARCHAR(64) PRIMARY KEY,
    user_id INTEGER
);
CREATE INDEX IF NOT EXISTS ix_retired_usernames_user_id ON retired_usernames (user_id);
