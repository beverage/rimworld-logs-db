"""The links a mod's own text gives: where its source lives, and where a player reaches its author.

A copy of rim-sentinel's links.py (its commit 7eb392c), so the links this project writes beside
rim-sentinel's in the mods schema follow the same rules. Change both copies together.

Read from the Steam description and from About.xml (its description and <url>), the two places a
player reads before running the mod. Two kinds are kept, each named for what the link is rather
than which site it points at:

- source: a repository, or an owner's page, on a known code host. Cut to the repository root, so
  links into its files, releases or issues count once. A lead, not a match: nothing here reads the
  repository to see that it holds this mod.
- channel: a Discord invite, a QQ group, or a site the author runs on GitHub or GitLab Pages (wikis,
  manuals, report forms, landing pages), cut to the site's root.

Addresses inside [img] tags are pictures, not links, and are skipped; Steam's link filter is
unwrapped. The text is the uploader's, so every address is parsed, never followed, and every
search here runs in time linear in the text: About.xml can hold a megabyte shaped to stall a regex.
"""

import re
import urllib.parse

# Code hosts whose first two path segments are owner and repository.
OWNER_REPO_HOSTS = {"github.com", "codeberg.org", "bitbucket.org", "gitee.com"}
# GitLab and its instances: groups nest, so a repository root ends where a route starts.
GITLAB_HOSTS = {"gitlab.com", "gitgud.io"}
SOURCE_HOSTS = OWNER_REPO_HOSTS | GITLAB_HOSTS
# First path segments on a code host that are the site's own pages, not an owner.
RESERVED = {
    "about", "apps", "collections", "contact", "customer-stories", "enterprise", "explore", "features",
    "help", "issues", "login", "marketplace", "new", "notifications", "orgs", "pricing", "pulls",
    "search", "settings", "signup", "site", "sponsors", "topics", "trending", "user-attachments",
    "users", "-", "dashboard", "groups", "projects", "repos", "repo",
}
# Path segments that start a route inside a GitLab repository (older URLs leave out the "-").
GITLAB_ROUTES = {"-", "tree", "blob", "raw", "releases", "issues", "wikis", "commits", "merge_requests",
                 "archive", "tags", "branches", "pipelines", "jobs"}
PAGES_SUFFIXES = (".github.io", ".gitlab.io")
DISCORD_INVITE_HOSTS = {"discord.com", "discordapp.com"}
QQ_GROUP_HOSTS = {"qm.qq.com"}

IMG_OPEN = re.compile(r"\[img\]", re.IGNORECASE)
IMG_CLOSE = re.compile(r"\[/img\]", re.IGNORECASE)
# The most of each text read. Links sit near the top of a description; the cap bounds the work.
MAX_TEXT = 200_000
# An address with its scheme, or a known host written without one. Stops at whitespace, quotes,
# brackets and angle brackets, which end an address in BBCode and in About.xml text alike.
ADDRESS = re.compile(
    r"(?:https?://|(?<![\w./@-])(?=(?:www\.)?(?:github\.com|gitlab\.com|gitgud\.io|codeberg\.org|"
    r"bitbucket\.org|gitee\.com|discord\.gg|discord\.com/invite|discordapp\.com/invite)/))"
    r"[^\s\"'<>\[\]{}|\\^`]+",
    re.IGNORECASE)
TRAILING = ".,;:!?)('*"
LINKFILTER = "steamcommunity.com/linkfilter/"


def _clean(addr):
    addr = addr.rstrip(TRAILING)
    if not re.match(r"https?://", addr, re.IGNORECASE):
        addr = "https://" + addr
    return addr


def _without_images(text):
    """The text with each [img]...[/img] span blanked. An [img] with no [/img] after it leaves the
    rest of the text as it is."""
    out, pos = [], 0
    while True:
        a = IMG_OPEN.search(text, pos)
        b = IMG_CLOSE.search(text, a.end()) if a else None
        if b is None:
            out.append(text[pos:])
            return " ".join(out)
        out.append(text[pos:a.start()])
        pos = b.end()


def _unwrap(addr):
    """Steam's link filter carries the real address in its u parameter (url in older pages)."""
    if LINKFILTER in addr.lower():
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(addr).query)
        inner = (q.get("u") or q.get("url") or [""])[0]
        return _clean(inner) if inner else None
    return addr


def _host(parts):
    host = (parts.hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def _segments(path):
    return [urllib.parse.unquote(s) for s in path.split("/") if s]


def source_root(addr):
    """The repository root (or owner page) an address on a code host points into, or None."""
    parts = urllib.parse.urlsplit(addr)
    host = _host(parts)
    if host not in SOURCE_HOSTS:
        return None
    segs = _segments(parts.path)
    if not segs or segs[0].lower() in RESERVED:
        return None
    if host in GITLAB_HOSTS:
        keep = []
        for s in segs:
            if s.lower() in GITLAB_ROUTES:
                break
            keep.append(s)
        segs = keep
    else:
        segs = segs[:2]
    if not segs:
        return None
    if segs[-1].lower().endswith(".git"):
        segs[-1] = segs[-1][:-4]
    segs = [s for s in segs if s]
    if not segs or any(not re.fullmatch(r"[\w.-]+", s) for s in segs):
        return None
    return f"https://{host}/" + "/".join(segs)


def channel_root(addr):
    """The channel an address names, in one spelling: a Discord invite, a QQ group link, or the
    root of a Pages site. None for anything else."""
    parts = urllib.parse.urlsplit(addr)
    host = _host(parts)
    segs = _segments(parts.path)
    if host == "discord.gg" and segs and segs[0].lower() != "invite":
        code = segs[0]
    elif host == "discord.gg" or host in DISCORD_INVITE_HOSTS:
        code = segs[1] if len(segs) >= 2 and segs[0].lower() == "invite" else ""
    else:
        code = None
    if code is not None:
        return f"https://discord.gg/{code}" if re.fullmatch(r"[A-Za-z0-9-]+", code) else None
    if host in QQ_GROUP_HOSTS:
        return urllib.parse.urlunsplit(("https", host, parts.path or "/", parts.query, ""))
    if host.endswith(PAGES_SUFFIXES) and host.count(".") >= 2:
        # A project site lives under its first path segment; a page file at the top is the user site.
        if segs and "." not in segs[0]:
            return f"https://{host}/{segs[0]}/"
        return f"https://{host}/"
    return None


def _key(v):
    """What two spellings of one link share: code hosts ignore case in owner and repository;
    Discord invite codes, QQ group codes and Pages paths do not."""
    return v.lower() if urllib.parse.urlsplit(v).hostname in SOURCE_HOSTS else v


def _dedupe(values):
    seen, out = set(), []
    for v in values:
        k = _key(v)
        if k not in seen:
            seen.add(k)
            out.append(v)
    return out


def extract(*texts):
    """{"source": [...], "channel": [...]} from the texts, in order of first appearance."""
    source, channel = [], []
    for text in texts:
        if not text:
            continue
        for m in ADDRESS.finditer(_without_images(text[:MAX_TEXT])):
            # An address that does not parse ("https://[x", unwrapped from Steam's link filter)
            # names no link; it must not stop the listing it came in.
            try:
                addr = _unwrap(_clean(m.group(0)))
                if not addr:
                    continue
                s = source_root(addr)
                c = None if s else channel_root(addr)
            except ValueError:
                continue
            if s:
                source.append(s)
            elif c:
                channel.append(c)
    return {"source": _dedupe(source), "channel": _dedupe(channel)}


def merge(*found):
    """One {"source", "channel"} from several, each list in order, without repeats."""
    return {k: _dedupe([v for f in found if f for v in f.get(k) or []]) for k in ("source", "channel")}
