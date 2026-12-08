CREATE TABLE IF NOT EXISTS git_repositories (
 owner_name text NOT NULL, repository text NOT NULL, head_ref text NOT NULL, refs jsonb NOT NULL,
 PRIMARY KEY(owner_name,repository)
);
CREATE TABLE IF NOT EXISTS git_objects (
 owner_name text NOT NULL,repository text NOT NULL,oid text NOT NULL CHECK(oid ~ '^[0-9a-f]{40}$'),
 kind text NOT NULL CHECK(kind IN ('tree','commit','blob','tag')),bytes bytea NOT NULL,
 PRIMARY KEY(owner_name,repository,oid),FOREIGN KEY(owner_name,repository) REFERENCES git_repositories ON DELETE CASCADE
);
CREATE TABLE IF NOT EXISTS staging_members (
 issuer text NOT NULL,subject text NOT NULL,user_id integer NOT NULL UNIQUE REFERENCES users,PRIMARY KEY(issuer,subject)
);
