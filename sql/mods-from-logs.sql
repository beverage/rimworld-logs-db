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

create index if not exists log_items_creator on mods.log_items (creator);

-- As the rest of the schema: row-level security with no policy, so the API keys read nothing and
-- the secret key (service_role) and organization members do. Readers are granted separately.
alter table mods.log_workshop_ids enable row level security;
alter table mods.log_items enable row level security;

grant all on mods.log_workshop_ids, mods.log_items to service_role;

-- The views a reader starts from: each merges rim-sentinel's tables and these, and says which one a
-- row came from. They read with the reader's own rights (security_invoker), so a reader needs
-- SELECT, and a row-level policy, on each table under them; granting readers is a separate step.

-- known_packages: one row per packageId and Workshop id that anything ties together.
-- declared: an About.xml rim-sentinel read from a version of that item names the packageId: the
-- mod's own word. declared_at is the upload time of the newest such version. listed_logs and
-- dll_logs: logs that tie the two by each kind of evidence (see log_workshop_ids), with the first
-- and last upload day among them. A pair can be declared and seen in no log, or the reverse.
create or replace view mods.known_packages with (security_invoker = on) as
with declared as (
  select package_id, workshop_id, max(uploaded_at) as declared_at
  from mods.versions
  where package_id is not null
  group by package_id, workshop_id
), logged as (
  select package_id, workshop_id,
         sum(logs) filter (where evidence = 'listed') as listed_logs,
         sum(logs) filter (where evidence = 'dll') as dll_logs,
         min(first_seen) as first_seen, max(last_seen) as last_seen
  from mods.log_workshop_ids
  group by package_id, workshop_id
)
select coalesce(d.package_id, l.package_id) as package_id,
       coalesce(d.workshop_id, l.workshop_id) as workshop_id,
       d.workshop_id is not null as declared,
       d.declared_at,
       coalesce(l.listed_logs, 0) as listed_logs,
       coalesce(l.dll_logs, 0) as dll_logs,
       l.first_seen,
       l.last_seen
from declared d
full join logged l on l.package_id = d.package_id and l.workshop_id = d.workshop_id;

-- known_items: one row per Workshop item either source knows. source says where the row's Steam
-- facts come from: rim-sentinel (mods.items, current to the hour) when it has the item, else logs
-- (mods.log_items, refreshed about weekly). checked_at is when that source last read Steam.
-- on_steam: Steam served the item when last asked. logs and last_seen: logs whose mod list puts a
-- mod in the item's folder, and the newest upload day among them; 0 and null for an item no log
-- shows. tags: the item's Workshop tags, from rim-sentinel (mods.items.tags, compared with Steam
-- daily) when it has read them, else from log_items; empty when neither has. game_versions: the
-- versions the mod says it supports, from the About.xml rim-sentinel read of the version Steam
-- serves when there is one, else the version tags.
-- creator_name: from mods.creators when rim-sentinel has read the account's name, else from log_items.
-- translation: the item holds only translations. rim-sentinel's verdict from that version's files
-- when it has one (it catches a translation tagged Mod), else whether Steam's tags include
-- Translation; null when neither has said.
-- description, preview_url, subscriptions: from log_items whatever the source, so they are up to about a
-- week old where checked_at is rim-sentinel's; null until the item is asked about. An item no longer on
-- Steam keeps the last it had: show them only when on_steam and not banned.
-- content_descriptors: Steam's marks for mature content, by Steam's numbers: 1 some nudity or sexual
-- content, 2 frequent violence or gore, 3 adults-only sexual content, 4 frequent nudity or sexual
-- content, 5 mature content of any kind (on every marked item seen, so alone it does not say sexual).
-- Empty: Steam marks nothing. Null: not known, which is not the same as clean. From rim-sentinel
-- (mods.items), so null for an item it does not have.
-- Items another game's (a log's path can name one) are left out.
create or replace view mods.known_items with (security_invoker = on) as
with reach as (
  select workshop_id,
         sum(logs) filter (where evidence = 'listed') as logs,
         max(last_seen) filter (where evidence = 'listed') as last_seen
  from mods.log_workshop_ids
  group by workshop_id
), steam as (
  select i.workshop_id, 'rim-sentinel'::text as source, i.title, i.creator, i.created_at, i.updated_at,
         i.latest_hcontent as hcontent, v.file_size, i.unavailable_since is null as on_steam, i.banned,
         i.source_links, i.channel_links, i.checked_at, v.supported_versions as about_versions,
         v.translation as files_translation, i.tags as item_tags, i.content_descriptors as item_marks
  from mods.items i
  left join mods.versions v on v.workshop_id = i.workshop_id and v.hcontent = i.latest_hcontent
  union all
  select l.workshop_id, 'logs'::text, l.title, l.creator, l.created_at, l.updated_at,
         l.hcontent, l.file_size, l.result = 1, coalesce(l.banned, false),
         l.source_links, l.channel_links, l.checked_at, null::text[], null::boolean, null::text[], null::integer[]
  from mods.log_items l
  where not exists (select 1 from mods.items i where i.workshop_id = l.workshop_id)
    and (l.app_id = 294100 or l.app_id is null)
)
select s.workshop_id, s.source, s.title, s.creator,
       coalesce(c.name, case when t.creator = s.creator then t.creator_name end) as creator_name,
       s.created_at, s.updated_at, s.hcontent, s.file_size, s.on_steam, s.banned, s.source_links, s.channel_links, s.checked_at,
       coalesce(r.logs, 0) as logs, r.last_seen,
       g.tags,
       coalesce(nullif(s.about_versions, '{}'),
                array(select tag from unnest(g.tags) as tag where tag ~ '^[0-9]+\.[0-9]+$')) as game_versions,
       coalesce(s.files_translation,
                case when cardinality(g.tags) > 0 then 'Translation' = any(g.tags) end) as translation,
       t.description, t.preview_url, t.subscriptions,
       s.item_marks as content_descriptors
from steam s
left join mods.creators c on c.steamid = s.creator
left join reach r on r.workshop_id = s.workshop_id
left join mods.log_items t on t.workshop_id = s.workshop_id
cross join lateral (select coalesce(s.item_tags, t.tags, '{}') as tags) g;

grant select on mods.known_packages, mods.known_items to service_role;

notify pgrst, 'reload schema';
