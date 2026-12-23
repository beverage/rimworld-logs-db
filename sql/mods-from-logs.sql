-- Two tables in the mods schema that this project writes from the logs, beside rim-sentinel's, and
-- two views a reader starts from, which merge the two projects' tables.
-- Apply in the project's SQL editor, after rim-sentinel's sql/mods-schema.sql made the schema and
-- its migrations added mods.versions.translation and mods.items.tags.
-- Running it again changes nothing but the views, which it makes afresh.
--
-- They stay out of mods.items and mods.versions on purpose. rim-sentinel reads mods.items back:
-- its daily reconcile queues a scan of every item there whose stored version differs from
-- Steam's, and its look for items it missed skips any id already there. A row it did not write
-- would start a scan or stop one. So the logs' items live here, and a reader joins the two.

-- log_workshop_ids: each packageId and Workshop id that player logs tie together, with how many
-- logs did and between which days (UTC). Read off the HugsLib log archive by `identify`, loaded
-- by `workshop`, replaced whole on each load: a pair no log shows any more is deleted.
--
-- evidence: listed, the log's own list of mod folders puts that packageId in that item's folder;
-- dll, a DLL loaded from that item's folder belongs to that packageId alone. A log is evidence,
-- not a mod's own word: continuations and re-uploads share packageIds, and a player can copy a
-- mod into another item's folder. About.xml, which rim-sentinel reads into mods.versions, is
-- the mod's own word.
create table if not exists mods.log_workshop_ids (
  package_id  text not null,             -- lower case, as the logs print it lowered
  workshop_id bigint not null,
  evidence    text not null check (evidence in ('listed', 'dll')),
  logs        integer not null,          -- logs that show the pair
  first_seen  date not null,             -- upload day of the first of them
  last_seen   date not null,             -- and of the last
  loaded_at   timestamptz not null,      -- the load that last wrote the row
  primary key (package_id, workshop_id, evidence)
);

create index if not exists log_workshop_ids_workshop_id on mods.log_workshop_ids (workshop_id);

-- log_items: Steam's public record of each Workshop id in log_workshop_ids and of each item in
-- mods.items, from Steam's keyless GetPublishedFileDetails. The same facts mods.items holds for
-- rim-sentinel's items, read the same way, for items rim-sentinel may never have seen, and for all of
-- them the description, preview picture and subscriber count, which only this table keeps.
--
-- result is Steam's answer when checked_at: 1 the item is public; 9 Steam returns no record anyone
-- may see (deleted, private and friends-only items all answer so). Any other answer writes nothing.
-- A row Steam stops answering for keeps the title and dates it had, with the new result.
-- app_id is the game the item is for: a log's path can name another game's item, so readers keep
-- app_id = 294100 (RimWorld).
create table if not exists mods.log_items (
  workshop_id   bigint primary key,
  result        integer not null,
  app_id        integer,
  title         text,
  creator       text,                    -- the creator's Steam id, as mods.items.creator holds it
  created_at    timestamptz,             -- first published
  updated_at    timestamptz,             -- upload time of the version Steam serves
  hcontent      text,                    -- that version, as mods.versions.hcontent names one
  file_size     bigint,                  -- its size in bytes
  banned        boolean,
  source_links  text[] not null default '{}',  -- from the Steam description, by rim-sentinel's rules
  channel_links text[] not null default '{}',
  checked_at    timestamptz not null
);

-- tags: the item's Workshop tags as Steam lists them ('Mod', 'Translation', '1.7'). Authors tag the
-- game versions a mod supports there, so they stand in for About.xml's supportedVersions on items
-- rim-sentinel has not read. Rows written before this column fill in as each item is asked again.
alter table mods.log_items add column if not exists tags text[] not null default '{}';

-- creator_name: what Steam calls the creator's account, as of name_checked_at (null: never asked).
-- Steam's record of an item gives only the id; `workshop` asks for the names, each about weekly. An
-- account Steam no longer returns keeps the name it had. rim-sentinel names its own items' creators
-- in mods.creators, which this project does not write.
alter table mods.log_items add column if not exists creator_name text;
alter table mods.log_items add column if not exists name_checked_at timestamptz;

-- What a page about the mod shows, as Steam gave it when checked_at. Null: not asked since these columns
-- came. An item Steam stops answering for keeps the last it had, so a reader checks result first.
-- description: the Steam page's text, whole, in Steam's own markup ([b], [url=...]). Its author wrote it:
-- escape it and check its links before showing it. Empty when the page has none.
-- preview_url: the address of the item's main picture on Steam's servers, a PNG, JPEG or GIF; null too
-- when it has none. Steam sends a smaller copy for ?imw=268&imh=268&ima=fit&impolicy=Letterbox after it.
-- subscriptions: how many accounts subscribe to it now, not how many ever did.
alter table mods.log_items add column if not exists description text;
alter table mods.log_items add column if not exists preview_url text;
alter table mods.log_items add column if not exists subscriptions integer;

-- required_items: the Workshop ids under "Required items" on the item's Steam page, in Steam's order.
-- Its author sets them there by hand, so they can differ from dependencies below, which is what
-- About.xml declares, as packageIds; neither stands in for the other. Empty: Steam says there are
-- none. Null: not known. Only `pull` reads them, so they are as of its last run, not checked_at.
alter table mods.log_items add column if not exists required_items bigint[];

-- content_descriptors: the marks for mature content on the item's Steam page, by Steam's numbers:
--   1 some nudity or sexual content   2 frequent violence or gore   3 adults-only sexual content
--   4 frequent nudity or sexual content   5 mature content of any kind, on every marked item seen
-- So 5 alone does not say sexual. Empty: Steam marks nothing. Null: not known. Only `pull` reads them.
alter table mods.log_items add column if not exists content_descriptors integer[];

-- What the item's About/About.xml says, read by `pull`, which also adds a row for every item on the
-- Workshop: a row here no longer means a log named the item (log_workshop_ids does). The fields mean
-- what they mean in mods.versions, whose parser this is a copy of. about_hcontent is the version they
-- were read from: when it is not hcontent, the item was updated since and is due again.
-- about_parse is one of mods.versions' words (ok, fallback, missing, not read, too large), or
-- unreadable (the file broke the parser), or refused (Steam does not serve that version, so the
-- other fields are an earlier version's, if any).
alter table mods.log_items add column if not exists package_id text;
alter table mods.log_items add column if not exists package_id_raw text;
alter table mods.log_items add column if not exists about_name text;
alter table mods.log_items add column if not exists about_author text;
alter table mods.log_items add column if not exists supported_versions text[];
alter table mods.log_items add column if not exists dependencies text[];
alter table mods.log_items add column if not exists load_after text[];
alter table mods.log_items add column if not exists load_before text[];
alter table mods.log_items add column if not exists about_url text;
alter table mods.log_items add column if not exists about_source_links text[];
alter table mods.log_items add column if not exists about_channel_links text[];
alter table mods.log_items add column if not exists about_parse text;     -- see below
alter table mods.log_items add column if not exists about_hcontent text;
alter table mods.log_items add column if not exists about_read_at timestamptz;
alter table mods.log_items add column if not exists file_count integer;   -- every file in that version

create index if not exists log_items_creator on mods.log_items (creator);
-- All that known_packages reads of this table, so it need not open the table itself.
create index if not exists log_items_declared on mods.log_items (package_id, workshop_id)
  include (hcontent, about_hcontent, updated_at) where package_id is not null;
drop index if exists mods.log_items_package;  -- the one above does its work
-- RimWorld's items, by the same test known_items makes, so counting them need not open the table.
create index if not exists log_items_rimworld on mods.log_items (workshop_id) where app_id = 294100 or app_id is null;

-- As the rest of the schema: row-level security with no policy, so the API keys read nothing and
-- the secret key (service_role) and organization members do. Readers are granted separately.
alter table mods.log_workshop_ids enable row level security;
alter table mods.log_items enable row level security;

grant all on mods.log_workshop_ids, mods.log_items to service_role;

-- The views a reader starts from: each merges rim-sentinel's tables and these, and says which one a
-- row came from. They read with the reader's own rights (security_invoker), so a reader needs
-- SELECT, and a row-level policy, on each table under them; granting readers is a separate step.
--
-- The server has little memory and stops a statement after about 8 seconds, so both are written for a
-- reader's filter, order and limit to reach the tables' own indexes. Each of these stopped that, and a
-- lookup of one mod then read whole tables: WITH, which plans the view apart from the query around it;
-- WHERE inside a branch of UNION ALL, which does the same to the branch; one column listed twice in a
-- branch, which loses its order; and a join the server may run by reading a whole table for a few rows,
-- which "offset 0" prevents. After a change, look at EXPLAIN for one id and for one page.
-- Read a whole view a page at a time from the last row read, not by offset, which reads every earlier row
-- again. known_items: workshop_id=gt.<id>&order=workshop_id. known_packages can have several rows for one
-- item, and a page can end between them, so it takes both columns, with <id> and <package> the last read:
-- workshop_id=gte.<id>&or=(workshop_id.gt.<id>,package_id.gt.<package>)&order=workshop_id,package_id

-- known_packages: one row per packageId and Workshop id that anything ties together.
-- declared: an About.xml rim-sentinel or `pull` read from a version of that item names the
-- packageId: the mod's own word. declared_at is the upload time of the newest such version. listed_logs and
-- dll_logs: logs that tie the two by each kind of evidence (see log_workshop_ids), with the first
-- and last upload day among them. A pair can be declared and seen in no log, or the reverse.
create or replace view mods.known_packages with (security_invoker = on) as
select package_id, workshop_id,
       bool_or(declared) as declared,
       max(declared_at) as declared_at,
       coalesce(sum(listed), 0) as listed_logs,
       coalesce(sum(dll), 0) as dll_logs,
       min(first_seen) as first_seen, max(last_seen) as last_seen
from (
  select package_id, workshop_id, true as declared, uploaded_at as declared_at,
         null::integer as listed, null::integer as dll, null::date as first_seen, null::date as last_seen
  from mods.versions
  union all
  select package_id, workshop_id, true, case when about_hcontent = hcontent then updated_at end,
         null, null, null, null
  from mods.log_items
  union all
  select package_id, workshop_id, false, null,
         case evidence when 'listed' then logs end, case evidence when 'dll' then logs end, first_seen, last_seen
  from mods.log_workshop_ids
) as said
where package_id is not null
group by package_id, workshop_id;

-- known_items: one row per Workshop item either source knows. source says where the row's Steam
-- facts come from: rim-sentinel (mods.items, current to the hour) when it has the item, else
-- mods.log_items, as logs when a log shows the item (refreshed about weekly) and as workshop when
-- only `pull` found it. checked_at is when that source last read Steam.
-- on_steam: Steam served the item when last asked. logs and last_seen: logs whose mod list puts a
-- mod in the item's folder, and the newest upload day among them; 0 and null for an item no log
-- shows. tags: the item's Workshop tags, from rim-sentinel (mods.items.tags, compared with Steam
-- daily) when it has read them, else from log_items; empty when neither has. game_versions: the
-- versions the mod says it supports, from the About.xml rim-sentinel read of the version Steam
-- serves or, for an item it does not have, the one `pull` read of that version; else the version tags.
-- creator_name: from mods.creators when rim-sentinel has read the account's name, else from log_items.
-- translation: the item holds only translations. rim-sentinel's verdict from that version's files
-- when it has one (it catches a translation tagged Mod), else whether Steam's tags include
-- Translation; null when neither has said.
-- description, preview_url, subscriptions: from log_items whatever the source, so they are up to about a
-- week old where checked_at is rim-sentinel's; null until the item is asked about. An item no longer on
-- Steam keeps the last it had: show them only when on_steam and not banned.
-- required_items: the Workshop ids its Steam page lists as required, from log_items whatever the source,
-- as of the last `pull`; empty when Steam says there are none, null when `pull` has not listed the item.
-- content_descriptors: Steam's marks for mature content, by Steam's numbers: 1 some nudity or sexual
-- content, 2 frequent violence or gore, 3 adults-only sexual content, 4 frequent nudity or sexual
-- content, 5 mature content of any kind (on every marked item seen, so alone it does not say sexual).
-- Empty: Steam marks nothing. Null: not known, which is not the same as clean. From rim-sentinel
-- (mods.items) when it has read them, else from log_items as of the last `pull`.
-- Items another game's (a log's path can name one) are left out.
create or replace view mods.known_items with (security_invoker = on) as
select s.workshop_id,
       case when s.sentinel then 'rim-sentinel' when r.logged then 'logs' else 'workshop' end as source,
       s.title, s.creator,
       coalesce(c.name, s.creator_name, case when t.creator = s.creator then t.creator_name end) as creator_name,
       s.created_at, s.updated_at, s.hcontent,
       coalesce(s.file_size, v.file_size) as file_size,
       s.on_steam, s.banned,
       case when s.sentinel then s.source_links
            else array(select distinct unnest(s.source_links || s.about_source_links)) end as source_links,
       case when s.sentinel then s.channel_links
            else array(select distinct unnest(s.channel_links || s.about_channel_links)) end as channel_links,
       s.checked_at,
       coalesce(r.logs, 0) as logs, r.last_seen,
       coalesce(s.tags, t.tags, '{}') as tags,
       coalesce(nullif(coalesce(s.about_versions, v.supported_versions), '{}'),
                array(select tag from unnest(coalesce(s.tags, t.tags)) as tag where tag ~ '^[0-9]+\.[0-9]+$')) as game_versions,
       coalesce(v.translation,
                case when cardinality(coalesce(s.tags, t.tags)) > 0
                     then 'Translation' = any(coalesce(s.tags, t.tags)) end) as translation,
       coalesce(s.description, t.description) as description,
       coalesce(s.preview_url, t.preview_url) as preview_url,
       coalesce(s.subscriptions, t.subscriptions) as subscriptions,
       coalesce(s.content_descriptors, t.content_descriptors) as content_descriptors,
       coalesce(s.required_items, t.required_items) as required_items
from (
  select workshop_id, true as sentinel, null::integer as app_id,
         title, creator, null::text as creator_name, created_at, updated_at, latest_hcontent as hcontent,
         latest_hcontent as scanned,  -- null for log_items' rows, whose versions are not in mods.versions
         null::bigint as file_size, unavailable_since is null as on_steam, banned,
         source_links, null::text[] as about_source_links, channel_links, null::text[] as about_channel_links,
         checked_at, tags, null::text[] as about_versions, null::text as description, null::text as preview_url,
         null::integer as subscriptions, content_descriptors, null::bigint[] as required_items
  from mods.items
  union all
  select workshop_id, false, app_id,
         title, creator, creator_name, created_at, updated_at, hcontent, null,
         file_size, result = 1, coalesce(banned, false),
         source_links, about_source_links, channel_links, about_channel_links,
         checked_at, tags, case when about_hcontent = hcontent then supported_versions end, description, preview_url,
         subscriptions, content_descriptors, required_items
  from mods.log_items
) s
left join lateral (
  select file_size, supported_versions, translation from mods.versions v
  where s.sentinel and v.workshop_id = s.workshop_id and v.hcontent = s.scanned offset 0
) v on true
left join lateral (
  select creator, creator_name, tags, description, preview_url, subscriptions, content_descriptors, required_items
  from mods.log_items t where s.sentinel and t.workshop_id = s.workshop_id offset 0
) t on true
left join mods.creators c on c.steamid = s.creator
left join lateral (
  select count(*) > 0 as logged,
         sum(w.logs) filter (where w.evidence = 'listed') as logs,
         max(w.last_seen) filter (where w.evidence = 'listed') as last_seen
  from mods.log_workshop_ids w where w.workshop_id = s.workshop_id
) r on true
where not exists (select 1 from mods.items i where i.workshop_id = s.workshop_id and not s.sentinel)
  and (s.app_id = 294100 or s.app_id is null);

grant select on mods.known_packages, mods.known_items to service_role;

notify pgrst, 'reload schema';
