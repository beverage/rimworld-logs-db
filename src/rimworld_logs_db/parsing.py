"""Read the mod list, game version and Harmony patches off a HugsLib log.

A shared log opens with two blocks HugsLib writes itself, before the game's
own log:

    Loaded mods:
    Harmony(brrainz.harmony)[mv:2.3.1.0]: 0Harmony(2.3.3), HarmonyMod(2.3.1)
    Core(Ludeon.RimWorld): (no assemblies)

    Active Harmony patches:
    Pawn.Tick: PRE: [800]Some.Mod.Patch.Prefix, Other.Mod.Patch.Prefix post: Third.Mod.Patch.Postfix

Each block ends at the first blank line. These functions are pure: text in,
facts out.
"""

from __future__ import annotations

import hashlib
import re

# Raise this when `parse_log` reads a mod list differently: `reparse` then reads the packed logs again.
# 1 allowed one version mark after a packageId, with no brackets in it.
PARSER = 2

# "Name(packageId)[v:1.2][mv:1.2]: assemblies". The name may hold parentheses of its
# own, so the packageId is the last parenthesised token before the colon. Any number
# of version marks follows it, and a mark may hold brackets: "[mv:[1.2.3]1.2.3]".
# They are matched as one run from the first "[" to a "]: ": a group repeated once
# per mark takes exponential time on a line of many marks that ends without a colon.
# The bound keeps a long line of "(a)[b](a)[b]" cheap too; real runs are under 100 characters.
MOD_LINE = re.compile(r"^(?P<name>.*)\((?P<package>[^()\s]+)\)(?:\[[^\n]{0,500}?\])?: ")
BLOCK_END = re.compile(r"\r?\n[ \t]*\r?\n")
GAME_VERSION = re.compile(r"RimWorld (\d+\.\d+\.\d+) rev(\d+)")
DLC_PREFIX = "ludeon.rimworld."
TRIM_MARK = "(log trimmed to"

# Any word before a ": " opens a section, so a label we do not know never ends up inside a patch's name.
PATCH_SECTION = re.compile(r"(?:^| )([A-Za-z][A-Za-z-]*): ")
PATCH_PRIORITY = re.compile(r"^\[(-?\d+)\]")
# HugsLib prints the first three. The other four are the labels proposed to Log Publisher for the rest of
# Harmony's kinds; no log carries them until a release does.
PATCH_KINDS = {
    "PRE": "prefix",
    "post": "postfix",
    "TRANS": "transpiler",
    "FIN": "finalizer",
    "PRE-inner": "inner prefix",
    "post-inner": "inner postfix",
    "FIN-inner": "inner finalizer",
}

# A patch is identified by these four printed parts, in this order.
Patch = tuple[str, str, int | None, str]  # target, kind, priority, method


def decode(raw: bytes) -> tuple[str, bool]:
    """A log's text, and whether it was valid UTF-8. Invalid bytes are replaced."""
    try:
        return raw.decode("utf-8"), True
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace"), False


def block_after(text: str, heading: str) -> list[str]:
    """The lines under a heading, up to the first blank line. Empty if the heading is absent."""
    start = text.find(heading)
    if start == -1:
        return []
    return BLOCK_END.split(text[start:], maxsplit=1)[0].splitlines()[1:]


def loaded_mods(text: str) -> tuple[list[str], list[str]]:
    """The packageIds in the "Loaded mods:" block, in load order, and the name printed before each."""
    found = [match for line in block_after(text, "Loaded mods:") if (match := MOD_LINE.match(line))]
    return [match["package"] for match in found], [match["name"].strip() for match in found]


def dlcs_of(mods: list[str]) -> list[str]:
    """The DLC in a mod list, by the last part of their packageIds."""
    return sorted(m[len(DLC_PREFIX) :] for m in mods if m.lower().startswith(DLC_PREFIX))


def parse_log(text: str) -> dict:
    """Facts read off a HugsLib log: its mod list and the mods' names, DLC, game version and size."""
    mods, names = loaded_mods(text)
    version = GAME_VERSION.search(text)
    return {
        "mods": mods,
        "mod_names": names,
        "mod_count": len(mods),
        "dlcs": dlcs_of(mods),
        "game_version": version[1] if version else None,
        "game_rev": int(version[2]) if version else None,
        "trimmed": TRIM_MARK in text,
        "line_count": text.count("\n") + 1,
    }


def parse_patches(text: str) -> list[Patch]:
    """The distinct patches in the Harmony patch block.

    HugsLib prints one line per patched method, "Type.Method: PRE: a, b post: c
    TRANS: d", naming each patch by its full method name with "[priority]" in
    front when the priority is not the default. It prints no finalizers and no
    infixes: a method with only those reads "(no patches)". A target carries
    neither namespace nor signature, so overloads share a name.

    A label missing from PATCH_KINDS becomes the kind as it is printed.
    """
    found = set()
    for line in block_after(text, "Active Harmony patches:"):
        target, separator, rest = line.partition(": ")
        if not separator or target == "Harmony versions present":
            continue
        pieces = PATCH_SECTION.split(rest)
        for label, names in zip(pieces[1::2], pieces[2::2], strict=True):
            kind = PATCH_KINDS.get(label, label)
            for name in names.split(", "):
                name = name.strip()
                priority = PATCH_PRIORITY.match(name)
                if priority:
                    name = name[priority.end() :]
                if name:
                    found.add((target, kind, int(priority[1]) if priority else None, name))
    return list(found)


def patch_key(patch: Patch) -> int:
    """A patch's dictionary key: 64 bits of a hash over its four printed parts."""
    target, kind, priority, method = patch
    digest = hashlib.blake2b(f"{target}\x1f{kind}\x1f{priority}\x1f{method}".encode(), digest_size=8)
    return int.from_bytes(digest.digest(), "big", signed=True)


def namespace_of(method: str) -> str:
    """Namespace of a patch method printed as Namespace.Class.Method, '' when it has none."""
    parts = method.rsplit(".", 2)
    return parts[0] if len(parts) == 3 else ""
