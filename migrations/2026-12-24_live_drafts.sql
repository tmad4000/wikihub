-- Private live editor recovery. Only acknowledged, unpublished drafts use this table.
CREATE TABLE IF NOT EXISTS public.live_drafts (
    page_id integer PRIMARY KEY REFERENCES public.pages(id) ON DELETE CASCADE,
    base_hash varchar(64) NOT NULL,
    scope varchar(64) NOT NULL,
    payload json NOT NULL
);
DO $$
DECLARE
    app_owner name;
BEGIN
    SELECT tableowner INTO STRICT app_owner FROM pg_tables
      WHERE schemaname = 'public' AND tablename = 'pages';
    EXECUTE format('ALTER TABLE public.live_drafts OWNER TO %I', app_owner);
END
$$;
