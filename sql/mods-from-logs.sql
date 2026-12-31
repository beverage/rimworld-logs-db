-- One table in the mods schema that this project writes from the logs, notes on one it shares with
-- rim-sentinel, and two views a reader starts from.
-- Apply in the project's SQL editor, after rim-sentinel's migrations, the one that makes
-- mods.workshop_items (20261223230000_one_mods_table.sql) included.
-- Running it again changes nothing but the views, which it makes afresh.
--
-- Being in mods.items means that rim-sentinel scanned the item and looks after it: its daily reconcile
-- queues a scan of every item there whose version differs from Steam's, and its look for items it
-- missed skips any id already there. A row it did not write would start a scan or stop one, so this
-- project never writes that table. What Steam says of any item goes to mods.workshop_items, which both write.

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

-- workshop_items: what Steam says of every Workshop item, one row each. rim-sentinel's migration made it of
-- this project's log_items, and keeps two rules whoever writes (mods.keep_newest_reading): of two readings
-- the one with the later checked_at stands, and a null never replaces a value. So send with each row when
-- Steam was asked, not when it is sent. `workshop` and `pull` write every item; rim-sentinel writes those
-- it sees listed, minutes after an upload. changed_at is when anything in the row but name_checked_at last
-- changed.
--
-- result is Steam's answer when checked_at: 1 the item is public; 9 Steam returns no record anyone
-- may see (deleted, private and friends-only items all answer so). Any other answer writes nothing.
-- A row Steam stops answering for keeps the title and dates it had, with the new result.
-- app_id is the game the item is for: a log's path can name another game's item, so readers keep
-- app_id = 294100 (RimWorld).
--
-- tags: the item's Workshop tags as Steam lists them ('Mod', 'Translation', '1.7'). Authors tag the
-- game versions a mod supports there, so they stand in for About.xml's supportedVersions on items
-- rim-sentinel has not read. Rows written before this column fill in as each item is asked again.
--
-- creator_name: what Steam calls the creator's account, as of name_checked_at (null: never asked).
-- Steam's record of an item gives only the id; `workshop` asks for the names, each about weekly. An
-- account Steam no longer returns keeps the name it had. rim-sentinel names its own items' creators
-- in mods.creators, which this project does not write.
--
-- co_creators: the other accounts Steam lists as the item's creators, as Steam ids. Steam's record of an
-- item does not say, so `co-creators` reads them off each account's own list of files, about weekly.
-- Null: none is known. Empty: there was one, and Steam no longer lists it. An account that owns no item
-- of its own is never asked, so it is missing. (rim-sentinel's 20261225200000 migration adds it.)
--
-- What a page about the mod shows, as Steam gave it when checked_at. Null: not asked since these columns
-- came. An item Steam stops answering for keeps the last it had, so a reader checks result first.
-- description: the Steam page's text, whole, in Steam's own markup ([b], [url=...]). Its author wrote it:
-- escape it and check its links before showing it. Empty when the page has none.
-- preview_url: the address of the item's main picture on Steam's servers, a PNG, JPEG or GIF; null too
-- when it has none. Steam sends a smaller copy for ?imw=268&imh=268&ima=fit&impolicy=Letterbox after it.
-- subscriptions: how many accounts subscribe to it now, not how many ever did.
--
-- required_items: the Workshop ids under "Required items" on the item's Steam page, in Steam's order.
-- Its author sets them there by hand, so they can differ from dependencies below, which is what
-- About.xml declares, as packageIds; neither stands in for the other. Empty: Steam says there are
-- none. Null: not known. Only `pull` reads them, so they are as of its last run, not checked_at.
--
-- content_descriptors: the marks for mature content on the item's Steam page, by Steam's numbers:
--   1 some nudity or sexual content   2 frequent violence or gore   3 adults-only sexual content
--   4 frequent nudity or sexual content   5 mature content of any kind, on every marked item seen
-- So 5 alone does not say sexual. Empty: Steam marks nothing. Null: not known. Only `pull` reads them.
--
-- What the item's About/About.xml says, read by `pull`, which also adds a row for every item on the
-- Workshop: a row here no longer means a log named the item (log_workshop_ids does). The fields mean
-- what they mean in mods.versions, whose parser this is a copy of. about_hcontent is the version they
-- were read from: when it is not hcontent, the item was updated since and is due again.
-- about_parse is one of mods.versions' words (ok, fallback, missing, not read, too large), or
-- unreadable (the file broke the parser), or refused (Steam does not serve that version, so the
-- other fields are an earlier version's, if any).
-- dependencies names every mod it asks for on any game version. dependencies_by_version is what it asks for
-- on each: a version's own list takes the place of the general one, as in the game. {}: dependencies holds
-- for every version. Null: read before this was kept (rim-sentinel's 20261225140000 migration adds it).

-- As the rest of the schema: row-level security with no policy, so the API keys read nothing and
-- the secret key (service_role) and organization members do. Readers are granted separately.
alter table mods.log_workshop_ids enable row level security;

grant all on mods.log_workshop_ids to service_role;

-- The views a reader starts from: each puts together what the two projects know, and says where a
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
  from mods.workshop_items
  union all
  select package_id, workshop_id, false, null,
         case evidence when 'listed' then logs end, case evidence when 'dll' then logs end, first_seen, last_seen
  from mods.log_workshop_ids
) as said
where package_id is not null
group by package_id, workshop_id;

-- known_items: one row per Workshop item, from workshop_items. source says what put the item before us:
-- rim-sentinel when it scans it (mods.items), else logs when a log shows it, else workshop, when only
-- Steam's list did. checked_at is when Steam was last read.
-- on_steam: Steam served the item then. logs and last_seen: logs whose mod list puts a
-- mod in the item's folder, and the newest upload day among them; 0 and null for an item no log
-- shows. tags: empty when never read. game_versions: the versions the mod says it supports, from the
-- About.xml of the version rim-sentinel last scanned or the one `pull` read of the current version; else the
-- version tags. creator_name: from mods.creators when rim-sentinel has read the account's name, else creator_name.
-- translation: the item holds only translations. rim-sentinel's verdict from that version's files
-- when it has one (it catches a translation tagged Mod), else whether Steam's tags include
-- Translation; null when neither has said.
-- An item no longer on Steam keeps the last description, picture and count it had: show them only when
-- on_steam and not banned. The other columns are workshop_items' own.
-- Items another game's (a log's path can name one) are left out.
create or replace view mods.known_items with (security_invoker = on) as
select i.workshop_id,
       case when s.workshop_id is not null then 'rim-sentinel' when r.logged then 'logs' else 'workshop' end as source,
       i.title, i.creator, coalesce(c.name, i.creator_name) as creator_name,
       i.created_at, i.updated_at, i.hcontent, i.file_size, i.result = 1 as on_steam, i.banned,
       array(select distinct unnest(i.source_links || i.about_source_links)) as source_links,
       array(select distinct unnest(i.channel_links || i.about_channel_links)) as channel_links,
       i.checked_at, coalesce(r.logs, 0) as logs, r.last_seen, coalesce(i.tags, '{}') as tags,
       coalesce(nullif(coalesce(v.supported_versions, case when i.about_hcontent = i.hcontent then i.supported_versions end), '{}'),
                array(select tag from unnest(i.tags) as tag where tag ~ '^[0-9]+\.[0-9]+$')) as game_versions,
       coalesce(v.translation, case when cardinality(i.tags) > 0 then 'Translation' = any(i.tags) end) as translation,
       i.description, i.preview_url, i.subscriptions, i.content_descriptors, i.required_items
from mods.workshop_items i
left join mods.items s on s.workshop_id = i.workshop_id
left join lateral (
  select supported_versions, translation from mods.versions v
  where v.workshop_id = s.workshop_id and v.hcontent = s.latest_hcontent offset 0
) v on true
left join mods.creators c on c.steamid = i.creator
left join lateral (
  select count(*) > 0 as logged, sum(w.logs) filter (where w.evidence = 'listed') as logs,
         max(w.last_seen) filter (where w.evidence = 'listed') as last_seen
  from mods.log_workshop_ids w where w.workshop_id = i.workshop_id
) r on true
where i.app_id = 294100 or i.app_id is null;

grant select on mods.known_packages, mods.known_items to service_role;

notify pgrst, 'reload schema';
