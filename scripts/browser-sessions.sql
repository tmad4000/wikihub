CREATE TABLE IF NOT EXISTS wikihub.wiki_browser_sessions(key_hash text PRIMARY KEY,user_id integer NOT NULL,binding text NOT NULL,expires_at timestamptz NOT NULL);
