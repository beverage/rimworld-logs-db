"""What a version's About/About.xml says: packageId, name, author, game versions, dependencies,
and the source and channel links its description and <url> give (links.py).

The file is the uploader's text, so it is read defensively: a size cap, a BOM stripped, and a
regular-expression fallback for files XML refuses (a bare `&` in a description is common). The
game itself is lenient the same way, so a file this falls back on still loads in RimWorld.

A copy of rim-sentinel's about.py, so an item reads the same in both projects' tables. Change both
copies together.
"""

import re
import xml.etree.ElementTree as ET

from . import links

MAX_BYTES = 1_000_000
ABOUT = "about/about.xml"


def find(files):
    """The root About/About.xml in a manifest's files, or None. The game matches it without case. One
    that no run asks for, a link or one that shares its path (fetch.apart), is not read (archives.unread):
    asking for its name could bring down the other entry's bytes."""
    for f in files:
        if f.path.lower() == ABOUT and not f.unread:
            return f
    return None


def absent(files):
    """What about_parse says when find() gives nothing: "not read" when the version ships one that
    no run asks for, else "missing"."""
    return "not read" if any(f.path.lower() == ABOUT and f.unread for f in files) else "missing"


def empty(parse="missing"):
    return {
        "package_id": None, "package_id_raw": None, "name": None, "author": None,
        "supported_versions": [], "dependencies": [], "dependencies_by_version": {}, "load_after": [],
        "load_before": [], "url": None,
        "about_parse": parse, "links": links.extract(),
    }


def _child(el, name):
    name = name.lower()
    for c in el:
        if isinstance(c.tag, str) and c.tag.lower() == name:
            return c
    return None


def _text(el):
    return (el.text or "").strip() if el is not None else ""


def _items(el):
    if el is None:
        return []
    return [_text(li) for li in el if isinstance(li.tag, str) and li.tag.lower() == "li" and _text(li)]


def _by_version(root, name):
    """Entries of <name> plus every <nameByVersion><v1.x> list, in order, without repeats."""
    out = list(_items(_child(root, name)))
    byv = _child(root, name + "ByVersion")
    if byv is not None:
        for v in byv:
            out += _items(v)
    return out


def _deps(lst):
    """The packageIds one requirements list names."""
    return [pid for li in (lst if lst is not None else ()) if (pid := _text(_child(li, "packageId")))]


# How many packageIds dependencies_by_version may hold in all. A real mod's come to a few dozen; without a limit, a
# file that names thousands of game versions and thousands of mods would hold every pair of them.
MAX_BY_VERSION = 2000


def _set_dependencies(out, plain, own):
    """dependencies: every packageId <modDependencies> (plain) or a version's own list names.
    dependencies_by_version: what the mod asks for on each game version, as the game works it out
    (ModMetaData.InitVersionedData). A version's own list, an empty one too, takes the place of
    <modDependencies> and is not added to it. Empty when no version has a list of its own:
    dependencies then holds for all of them. A game version it leaves out is one the mod does not
    say it supports; the game then goes by the newest older one that it does.

    own: (tag, packageIds) of each list in <modDependenciesByVersion>, in the file's order."""
    out["dependencies"] = _unique_lower([*plain, *(pid for _, ids in own for pid in ids)])
    lists = {}
    for tag, ids in own:
        lists.setdefault(tag.lower().removeprefix("v"), ids)  # of two for one version the game takes the first
    if not lists:
        return
    versions = {v for v in map(_game_version, [*out["supported_versions"], *lists]) if v}
    held = 0
    for v in sorted(versions, reverse=True):
        name = f"{v[0]}.{v[1]}"
        ids = _unique_lower(lists.get(name, plain))
        held += len(ids) + 1
        if held > MAX_BY_VERSION and out["dependencies_by_version"]:
            break
        out["dependencies_by_version"][name] = ids


def _game_version(text):
    """(1, 6) for "1.6" or "1.6.4871", as the game reads a version, or None."""
    m = re.match(r"\s*([0-9]{1,4})\.([0-9]{1,4})\s*(?:\.|$)", text)
    return (int(m[1]), int(m[2])) if m else None


def _unique_lower(values):
    seen, out = set(), []
    for v in values:
        k = v.strip().lower()
        if k and k not in seen:
            seen.add(k)
            out.append(k)
    return out


def parse(data):
    if data is None:
        return empty()
    if len(data) > MAX_BYTES:
        return empty("too large")
    text = data.decode("utf-8-sig", errors="replace").strip()
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return _fallback(text)
    out = empty("ok")
    pid = _text(_child(root, "packageId"))
    out["package_id_raw"] = pid or None
    out["package_id"] = pid.lower() or None
    out["name"] = _text(_child(root, "name")) or None
    author = _text(_child(root, "author"))
    if not author:
        author = ", ".join(_items(_child(root, "authors")))
    out["author"] = author or None
    out["supported_versions"] = _items(_child(root, "supportedVersions"))
    by_version = _child(root, "modDependenciesByVersion")
    _set_dependencies(out, _deps(_child(root, "modDependencies")),
                      [(lst.tag, _deps(lst)) for lst in (by_version if by_version is not None else ())
                       if isinstance(lst.tag, str)])
    out["load_after"] = _unique_lower(_by_version(root, "loadAfter"))
    out["load_before"] = _unique_lower(_by_version(root, "loadBefore"))
    out["url"] = _text(_child(root, "url")) or None
    desc = _child(root, "description")
    out["links"] = links.extract("".join(desc.itertext()) if desc is not None else "", out["url"])
    return out


def _fallback(text):
    """A file XML refuses: take the top-level fields by pattern, after cutting the lists that
    hold other mods' packageIds. Every search here is linear in the file: a lazy match from each
    opening tag to the end would be quadratic on a file of unclosed tags."""
    out = empty("fallback")
    own = _cut_lists(text)

    def first(tag, src=own):
        inner = _between(src, rf"<{tag}>", rf"</{tag}>")
        return inner.strip() if inner is not None and "<" not in inner else ""

    pid = first("packageId")
    out["package_id_raw"] = pid or None
    out["package_id"] = pid.lower() or None
    out["name"] = first("name") or None
    out["author"] = first("author") or None
    out["url"] = first("url") or None
    sv = _between(text, r"<supportedVersions>", r"</supportedVersions>")
    if sv is not None:
        out["supported_versions"] = [x.strip() for x in _all_between(sv, r"<li>", r"</li>") if x.strip()]
    deps = _between(text, r"<modDependencies>", r"</modDependencies>")
    by_version = _between(text, r"<modDependenciesByVersion>", r"</modDependenciesByVersion>")
    _set_dependencies(out, _package_ids(deps or ""), _version_lists(by_version or ""))
    out["links"] = links.extract(raw_description(text), out["url"])
    return out


def _package_ids(text):
    return [x.strip() for x in _all_between(text, r"<packageId>", r"</packageId>")]


VERSION_TAG = re.compile(r"<(/?)(v?[0-9]+\.[0-9]+)\s*(/?)>", re.IGNORECASE)


def _version_lists(text):
    """(tag, packageIds) of each version's list in the inside of a <modDependenciesByVersion>, in one
    pass over it. A list with no closing tag ends the reading."""
    out, opened = [], None
    for m in VERSION_TAG.finditer(text):
        closing, tag, empty = m[1], m[2].lower(), m[3]
        if opened is None and empty:
            out.append((tag, []))
        elif opened is None and not closing:
            opened = (tag, m.end())
        elif opened is not None and closing and tag == opened[0]:
            out.append((tag, _package_ids(text[opened[1]:m.start()])))
            opened = None
    return out


def _between(text, open_pat, close_pat, pos=0):
    """The text between the first match of open_pat at or after pos and the next match of
    close_pat, or None. Patterns match without case."""
    found = _between_at(text, open_pat, close_pat, pos)
    return found[0] if found else None


def _between_at(text, open_pat, close_pat, pos):
    a = re.compile(open_pat, re.IGNORECASE).search(text, pos)
    if not a:
        return None
    b = re.compile(close_pat, re.IGNORECASE).search(text, a.end())
    return (text[a.end():b.start()], b.end()) if b else None


def _all_between(text, open_pat, close_pat):
    """Each span between open_pat and the next close_pat, in order. Stops at the first opening
    with no closing after it, as there can be none after a later one either."""
    out, pos = [], 0
    while True:
        found = _between_at(text, open_pat, close_pat, pos)
        if not found:
            return out
        out.append(found[0])
        pos = found[1]


LIST_OPEN = re.compile(r"<(modDependencies|loadAfter|loadBefore|incompatibleWith)\w*>", re.IGNORECASE)


def _cut_lists(text):
    """The text without its dependency and load-order lists, each from its opening tag to the next
    closing tag of the same name. A list with no closing tag is left in, as is every later list of
    that name, so each name's closing tag is searched past the same text at most once."""
    out, pos, unclosed = [], 0, set()
    for m in LIST_OPEN.finditer(text):
        name = m.group(1).lower()
        if m.start() < pos or name in unclosed:
            continue
        b = re.compile(rf"</{name}\w*>", re.IGNORECASE).search(text, m.end())
        if not b:
            unclosed.add(name)
            continue
        out.append(text[pos:m.start()])
        pos = b.end()
    out.append(text[pos:])
    return "".join(out)


def raw_description(text):
    """The text between <description> and the next </description> in a file read as text, or ""."""
    found = _between(text, r"<description\b[^<>]*>", r"</description\s*>")
    return found if found is not None else ""
