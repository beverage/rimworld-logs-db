-- The Supabase table of RimWorld Logs DB. Apply this file once, in the
-- project's SQL editor.
--
-- The logs themselves, with their facts, are in the bucket. This holds only
-- what must outlast the bucket and the puller's own file.

-- removed_logs: logs taken out of the archive. This is the list's home: it is
-- copied into the local index before anything is listed, so an index rebuilt from
-- nothing, or one on another machine, still refuses these logs. The hash
-- catches the same log uploaded again under a new id.
create table if not exists public.removed_logs (
  id          text primary key,       -- gist id
  sha256      text,                   -- hash of the removed log's text, when it was known
  removed_at  timestamptz not null default now()
);

-- Row-level security with no policy: the API keys read nothing. Collaborators
-- query as organization members (SQL editor, connection string, MCP), which
-- bypasses row-level security. A policy "to authenticated" would open the
-- table to anyone who signs up while sign-ups are enabled.
alter table public.removed_logs enable row level security;
