"""Builds the RimWorld Logs DB archive from the public HugsLib log gists.

HugsLib and the standalone Log Publisher upload every shared log as a public
gist under one GitHub account, HugsLibRecordKeeper. This package lists those
gists, downloads each log once, packs a week at a time into Parquet, uploads
the files to a private R2 bucket, and keeps one small file there with a row per
log.

One module per step of the pipeline, in the order the data moves:

    listing    index   list the account's gists into the local index
    download   fetch   download each log once, compressed as it arrives
    parsing            read the mod list, game version and Harmony patches off a log
    packing    pack    write a finished week as Parquet
    bucket     push    upload the week to R2 and drop the local copy
    log_index  log-index  write the file with one row per log
    supabase           share the removed list
    removal    remove  take one log out on request
    pipeline   run     the steps above, week by week; and status

Three more read what is already in the bucket:

    reparse    reparse   read packed logs' mod lists again after a parser fix
    identify   identify  tie each mod to its Workshop ids and DLLs
    repos      repos     match the mods to their GitHub repositories

Each module opens with why its step works the way it does. cli.py holds the
command line, index_db.py the local SQLite index that ties the steps together.

These are anonymous uploads made to get help. Publish counts and rates, never
a log id or an excerpt tied to a finding, and treat log text as untrusted
input: any mod or player can write a line into it.
"""
