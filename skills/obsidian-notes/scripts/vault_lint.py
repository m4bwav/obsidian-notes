#!/usr/bin/env python3
"""vault_lint.py: check and repair a folder of markdown so it reads as a linked
graph in Obsidian and still works on GitHub and in VS Code. Standard library only,
Python 3.9 or newer, Windows, macOS and Linux.

  python vault_lint.py <root> [--json] [--exclude NAME ...] [--max N]   # --max: 15 in text; --json lists all unless given
  python vault_lint.py <root> --fix-index          # write INDEX.md (title + purpose clause per file) where a folder has none, link it from the index above
  python vault_lint.py <root> --root-index [--group Claude/Projects Documents]   # write only <root>/INDEX.md: one line per top folder
  python vault_lint.py <root> --to-markdown-links  # rewrite [[wikilinks]] that resolve to one file as relative markdown links
  python vault_lint.py <root> --vault-init [--ignore FOLDER ...]   # .obsidian/app.json (markdown links, relative paths) + .gitignore lines
  python vault_lint.py --probe                     # is the `obsidian` CLI on PATH (or its Windows shim beside the app), which vaults exist

Errors (exit code 1): broken markdown links (missing target, a space in the target,
or a target whose case differs from the file on disk, which is a 404 on GitHub and
Linux), broken or ambiguous wikilinks, frontmatter that is opened but never closed,
tab-indented, or has a line without a key (a quick check, not a YAML parser).
Warnings: orphans (no inbound link), folders without an index, duplicate basenames,
links that leave the root, unreadable files and folders (permission denied: skipped,
listed, never fatal), wikilink count (they do not render on GitHub).

An index is README.md, INDEX.md, _index.md, MOC.md or SKILL.md (any case), or a file
named after its folder. Links from index files are what cover a folder: a folder whose
every file is linked from some index anywhere in the tree is not reported. Only an
index at the root is exempt from the orphan check. The walk skips hidden folders
(a leading dot, or hidden + system on Windows, such as the My Documents junction),
common build folders (node_modules, __pycache__, venv, Library, Temp, obj, Logs,
Builds, bin, dist, build) and Windows profile data (AppData, Application Data, Local
Settings; --include-appdata walks them, only with the user's approval); --exclude adds
folder names. All skips match at any depth.

Home-folder guard: when the root is a user profile (it holds NTUSER.DAT, or it is
USERPROFILE or HOME) or the tree holds more than 1,000 markdown files, --fix-index and
--to-markdown-links write nothing unless --yes is given; they print how many files they
would touch and exit 3. The lint itself still runs. --root-index writes one file and
never overwrites an existing root INDEX.md, so it is the safe choice for a big tree.
Exit codes: 0 clean, 1 errors found, 2 bad arguments or missing root, 3 a fix refused.
Reference-style links count; links inside code fences (any length, also inside
blockquotes), inline code, HTML comments and frontmatter are ignored, except that
wikilinks in frontmatter count as links (Obsidian treats them as properties).
"""
import argparse
import datetime
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, unquote

SKIP_DIRS = {".git", ".obsidian", ".trash", "node_modules", "__pycache__", ".venv", "venv",
             "Library", "Temp", "obj", "Logs", "Builds", "bin", "dist", "build", ".idea", ".vs"}
# Windows profile data: thousands of tool caches and app files nobody browses as notes. Skipped unless
# --include-appdata, and that flag needs the user's approval (a 2026-10-13 run on a profile walked them).
APPDATA_DIRS = {"AppData", "Application Data", "Local Settings"}
BIG_TREE = 1000  # markdown files; above this the fix flags need --yes
INDEX_NAMES = ("readme.md", "index.md", "_index.md", "moc.md", "skill.md")
FENCE_OPEN_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
FENCE_CLOSE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})\s*$")
BLOCKQUOTE_RE = re.compile(r"^\s{0,3}(?:>\s?)+")
HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
MD_LINK_RE = re.compile(r"(?<!\!)\[((?:[^\]\\]|\\.)*)\]\((?:<([^>]*)>|([^)\s]+))(?:\s+\"[^\"]*\")?\)")
MD_EMBED_RE = re.compile(r"\!\[((?:[^\]\\]|\\.)*)\]\((?:<([^>]*)>|([^)\s]+))(?:\s+\"[^\"]*\")?\)")
SPACE_LINK_RE = re.compile(r"(?<!\!)\[(?:[^\]\\]|\\.)*\]\(([^)<>\s\"']*\s[^)\"']*)\)")
REF_DEF_RE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*(\S+)", re.M)
WIKI_RE = re.compile(r"(\!?)\[\[([^\]\|#]*?)(#[^\]\|]*)?(\\?\|[^\]]*)?\]\]")
# A target that starts with a URI scheme (RFC 3986: a letter, then letters, digits, + . -) is not a file:
# zotero://, vscode://, obsidian://, mailto: and any app scheme a vault links to. Two characters at least,
# so a Windows drive path (C:\ or C:/) is still checked as a path.
URI_SCHEME_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]+:")


# ---------- text helpers ----------

def read(p):
    """Return (text, had_bom). Newlines are kept as they are on disk so a rewrite does not change them."""
    raw = p.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    if bom:
        raw = raw[3:]
    return raw.decode("utf-8", errors="replace"), bom


def write(p, text, bom=False):
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w", encoding="utf-8", newline="") as fh:
        if bom:
            fh.write("\ufeff")
        fh.write(text)


def newline_of(text):
    return "\r\n" if "\r\n" in text else "\n"


def posix(p):
    return str(p).replace("\\", "/")


def frontmatter_end(text):
    """Offset just after the closing --- line; 0 when there is no frontmatter; -1 when it is never closed."""
    if not text.startswith("---"):
        return 0
    lines = text.splitlines(keepends=True)
    if lines[0].strip() != "---":
        return 0
    for i in range(1, min(len(lines), 200)):
        if lines[i].strip() == "---":
            return sum(len(l) for l in lines[: i + 1])
    return -1


def check_frontmatter(text):
    end = frontmatter_end(text)
    if end == 0:
        return None
    if end < 0:
        return "frontmatter opened with --- but never closed"
    for ln in text[:end].splitlines()[1:-1]:
        if ln.strip() == "" or ln.startswith("#") or ln.startswith(" ") or ln.startswith("- "):
            continue
        if "\t" in ln[: len(ln) - len(ln.lstrip())]:
            return "tab indentation in frontmatter"
        if ":" not in ln:
            return f"line without key: {ln.strip()[:40]}"
    return None


def split_prose(text):
    """List of (chunk, is_prose). Frontmatter, HTML comments, fenced code (any fence length,
    also inside blockquotes) and inline code are not prose."""
    chunks = []
    end = frontmatter_end(text)
    if end > 0:
        chunks.append((text[:end], False))
        text = text[end:]
    pieces, pos = [], 0
    for m in HTML_COMMENT_RE.finditer(text):
        pieces.append((text[pos:m.start()], True))
        pieces.append((m.group(0), False))
        pos = m.end()
    pieces.append((text[pos:], True))
    fence = None
    for piece, prose in pieces:
        if not prose:
            chunks.append((piece, False))
            continue
        for line in piece.splitlines(keepends=True):
            core = BLOCKQUOTE_RE.sub("", line, count=1)
            if fence is None:
                m = FENCE_OPEN_RE.match(core)
                if m:
                    fence = m.group(1)
                    chunks.append((line, False))
                    continue
                for seg in re.split(r"(`[^`\n]*`)", line):
                    if seg:
                        chunks.append((seg, not seg.startswith("`")))
            else:
                m = FENCE_CLOSE_RE.match(core)
                if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                    fence = None
                chunks.append((line, False))
    return chunks


def prose_only(text):
    return "".join(c for c, prose in split_prose(text) if prose)


def title_of(path, text):
    end = max(frontmatter_end(text), 0)
    m = re.search(r"^#\s+(.+?)\s*$", text[end:], re.M)
    title = m.group(1).strip() if m else path.stem.replace("-", " ").replace("_", " ")
    return title.replace("[", "\\[").replace("]", "\\]")


FM_PURPOSE_RE = re.compile(r"^(?:description|summary):[ \t]*(.+?)\s*$", re.M | re.I)
NOT_PROSE_START = ("#", "|", ">", "<", "- ", "* ", "+ ", "![", "---", "***", "Related:", "Up:")


def nav_line(line):
    """A line that is mostly links ("Back to [index](../README.md).") navigates; it says nothing about the file."""
    if not (MD_LINK_RE.search(line) or WIKI_RE.search(line)):
        return False
    rest = WIKI_RE.sub(" ", MD_LINK_RE.sub(" ", line))
    return len(re.findall(r"\w+", rest)) < 4


def purpose_of(text, limit=120):
    """One clause saying what a file is, for its index line: the frontmatter description or summary,
    else the first sentence of prose that is not navigation. Links are reduced to their labels."""
    end = max(frontmatter_end(text), 0)
    m = FM_PURPOSE_RE.search(text[:end]) if end else None
    if m and m.group(1).strip("'\" ") not in ("", ">", "|", ">-", "|-"):
        clause = m.group(1).strip().strip("'\"")
    else:
        paras, para, fence = [], [], None
        for line in text[end:].splitlines() + [""]:
            s = line.strip()
            fm = FENCE_OPEN_RE.match(line)
            if fence:
                if fm and fm.group(1)[0] == fence[0]:
                    fence = None
                continue
            if fm:
                fence = fm.group(1)
            if fm or not s or s.startswith(NOT_PROSE_START) or re.match(r"\d+[.)]\s", s):
                if para:
                    paras.append(" ".join(para))
                    para = []
                continue
            para.append(s)
        sentences = (x for p in paras for x in re.split(r"(?<=[.!?])\s+", p))
        clause = next((x for x in sentences if not nav_line(x)), "")
        if not clause:
            return ""
    clause = MD_LINK_RE.sub(lambda x: x.group(1), clause)
    clause = WIKI_RE.sub(lambda x: (x.group(4) or "").lstrip("\\")[1:] or x.group(2), clause)
    clause = re.sub(r"\s+", " ", clause).strip().rstrip(":;,")
    if len(clause) > limit:
        clause = clause[:limit].rsplit(" ", 1)[0].rstrip(".,;:") + "..."
    return clause


def link_target(m):
    """Target of an MD_LINK_RE / MD_EMBED_RE match: the <...> form or the plain form."""
    return m.group(2) if m.group(2) is not None else m.group(3)


def names_in(folder):
    """Entry names of a folder, or None when it cannot be listed. scan() passes a cached version."""
    try:
        return {e.name for e in os.scandir(folder)}
    except OSError:
        return None


def resolve_typed(base, typed, names_of=names_in):
    """Resolve a typed relative path against the disk one component at a time.
    Returns (exact_case, path): path is None when nothing matches even case-insensitively;
    exact_case is False when it only matches with a different case (Windows and macOS resolve
    that, GitHub and Linux do not). A last component without .md may match name.md."""
    cur = Path(base)
    exact = True
    parts = [x for x in typed.replace("\\", "/").split("/") if x not in ("", ".")]
    for i, part in enumerate(parts):
        if part == "..":
            cur = cur.parent
            continue
        names = names_of(cur)
        if names is None:
            return exact, None
        last = i == len(parts) - 1
        if part in names:
            cur = cur / part
            continue
        if last and part + ".md" in names:
            cur = cur / (part + ".md")
            continue
        lower = {n.lower(): n for n in names}
        hit = lower.get(part.lower()) or (lower.get(part.lower() + ".md") if last else None)
        if hit is None:
            return exact, None
        exact = False
        cur = cur / hit
    return exact, cur


def index_in(folder, names_of=names_in):
    """The index file of a folder, if any (README.md first)."""
    listed = names_of(folder)
    if listed is None:
        return None
    names = {n.lower(): n for n in listed}
    for n in INDEX_NAMES:
        if n in names:
            return folder / names[n]
    own = folder.name.lower() + ".md"
    if own in names:
        return folder / names[own]
    return None


def resolve_wikilink(name, embed, by_base, by_name_any):
    """Candidate files for a wikilink name, the way Obsidian resolves it: by basename,
    narrowed by a folder path when one is given. Attachments (non-.md extension) and embeds
    look at every file; plain links look at markdown files."""
    n = name.strip().rstrip("\\")
    if not n:
        return []
    base = n.rsplit("/", 1)[-1]
    low = base.lower()
    stem = low[:-3] if low.endswith(".md") else low
    ext = low.rsplit(".", 1)[1] if "." in low else ""
    # A file with exactly this name (for example board.canvas) makes it an attachment link,
    # whatever the extension length; otherwise only short alphanumeric extensions count.
    exact = any(p.name.lower() == low for p in by_name_any.get(low, []))
    attachment = bool(ext) and ext != "md" and (exact or (len(ext) <= 5 and ext.isalnum()))
    if embed or attachment:
        matches = by_name_any.get(low, []) or by_name_any.get(stem, [])
    else:
        matches = by_base.get(stem, [])
    if "/" in n:
        path = n.lower()
        path = path[:-3] if path.endswith(".md") else path
        exact = [c for c in matches if posix(c).lower().endswith("/" + path + ".md") or posix(c).lower().endswith("/" + path)]
        matches = exact or matches
    return matches


# ---------- walking ----------

def walk(root, excludes, include_appdata=False, unreadable=None):
    """One pass over the tree: (markdown files in sorted order, every file). Folders that cannot be
    listed are appended to `unreadable` instead of stopping the walk."""
    skip = SKIP_DIRS | set(excludes) | (set() if include_appdata else APPDATA_DIRS)
    md, every = [], []

    def onerror(e):
        if unreadable is not None:
            unreadable.append((Path(e.filename or ""), e.strerror or str(e)))

    def os_owned(dirpath, d):
        """Windows marks its own folders hidden + system: the legacy profile junctions (My Documents, Cookies,
        NetHood), which deny listing by design, and System Volume Information. Skipped like dot folders."""
        if os.name != "nt":
            return False
        try:
            attrs = os.lstat(os.path.join(dirpath, d)).st_file_attributes
        except (OSError, AttributeError):
            return False
        hs = stat.FILE_ATTRIBUTE_HIDDEN | stat.FILE_ATTRIBUTE_SYSTEM
        return attrs & hs == hs

    for dirpath, dirnames, filenames in os.walk(root, onerror=onerror):
        dirnames[:] = sorted(d for d in dirnames if d not in skip and not d.startswith(".") and not os_owned(dirpath, d))
        for f in sorted(filenames):
            p = Path(dirpath) / f
            every.append(p)
            if f.lower().endswith(".md"):
                md.append(p)
    return md, every


def resolved_path(p):
    """Path.resolve() that survives a file it may not open: Python 3.9 on Windows raises PermissionError there."""
    try:
        return Path(p).resolve()
    except OSError:
        return Path(os.path.abspath(p))


def rel(p, root):
    """Path relative to the root as walked (so a junction inside the root stays a vault-relative path)."""
    p = Path(p)
    for cand in (p, resolved_path(p)):
        try:
            return posix(cand.relative_to(root))
        except ValueError:
            pass
    return posix(p)


def under(resolved, root):
    try:
        resolved.relative_to(root)
        return True
    except ValueError:
        return False


# ---------- scan ----------

def scan(root, excludes, include_appdata=False):
    root = Path(root).resolve()
    unreadable = []
    files, every = walk(root, excludes, include_appdata, unreadable)
    by_base, by_name_any = {}, {}
    for p in files:
        by_base.setdefault(p.stem.lower(), []).append(p)
    for p in every:
        by_name_any.setdefault(p.name.lower(), []).append(p)
        by_name_any.setdefault(p.stem.lower(), []).append(p)
    # Folder listings and resolved paths are cached for this scan only: on a big tree they were most
    # of the run time (one scandir per link component, two realpath calls per link).
    listings, resolved = {}, {}

    def names_of(folder):
        key = str(folder)
        if key not in listings:
            listings[key] = names_in(folder)
        return listings[key]

    def res(p):
        key = str(p)
        if key not in resolved:
            resolved[key] = resolved_path(p)
        return resolved[key]

    inbound = {res(p): [0, p] for p in files}
    from_index = set()
    f = {"broken_md_links": [], "broken_wikilinks": [], "ambiguous_wikilinks": [], "frontmatter_errors": [],
         "duplicate_basenames": [], "orphans": [], "folders_without_index": [], "links_outside_root": [],
         "unreadable_files": [{"file": rel(p, root), "error": err} for p, err in unreadable],
         "wikilinks": 0, "md_links": 0, "files": len(files)}
    texts, boms = {}, {}

    def credit(cand, src):
        key = res(cand)
        if key == res(src):
            return  # a link to itself does not make a file reachable
        if key in inbound:
            inbound[key][0] += 1
            if src.name.lower() in INDEX_NAMES:
                from_index.add(key)

    def check_md_target(p, target, raw):
        if URI_SCHEME_RE.match(target) or target.startswith("#"):
            return
        f["md_links"] += 1
        t = unquote(target.split("#", 1)[0].split("?", 1)[0])
        if not t:
            return
        exact, cand = resolve_typed(p.parent, t, names_of)
        if cand is None:
            f["broken_md_links"].append({"file": rel(p, root), "target": raw})
            return
        if not exact:
            f["broken_md_links"].append({"file": rel(p, root), "target": raw + " (case differs from the file on disk)"})
            return
        if cand.is_dir():
            idx = index_in(cand, names_of)
            cand = idx if idx else cand
        if not under(res(cand), root):
            f["links_outside_root"].append({"file": rel(p, root), "target": raw})
            return
        credit(cand, p)

    def check_wikilink(p, m):
        f["wikilinks"] += 1
        name = m.group(2).strip().rstrip("\\")
        if not name:
            return  # same-file heading link
        matches = resolve_wikilink(name, bool(m.group(1)), by_base, by_name_any)
        if not matches:
            f["broken_wikilinks"].append({"file": rel(p, root), "target": name})
        elif len(matches) > 1:
            f["ambiguous_wikilinks"].append({"file": rel(p, root), "target": name, "candidates": [rel(c, root) for c in matches]})
        else:
            credit(matches[0], p)

    for p in files:
        try:
            text, bom = read(p)
        except OSError as e:
            # One locked or permission-denied file must not end the lint (a 2026-10-13 run on a profile died
            # on one). It still exists, so links to it resolve; its own links are unknown.
            f["unreadable_files"].append({"file": rel(p, root), "error": e.strerror or str(e)})
            text, bom = "", False
        texts[p], boms[p] = text, bom
        err = check_frontmatter(text)
        if err:
            f["frontmatter_errors"].append({"file": rel(p, root), "error": err})
        end = max(frontmatter_end(text), 0)
        prose = prose_only(text)
        for m in list(MD_LINK_RE.finditer(prose)) + list(MD_EMBED_RE.finditer(prose)):
            check_md_target(p, link_target(m), link_target(m))
        for m in REF_DEF_RE.finditer(prose):
            check_md_target(p, m.group(2), m.group(2))
        for m in SPACE_LINK_RE.finditer(prose):
            f["md_links"] += 1
            f["broken_md_links"].append({"file": rel(p, root), "target": m.group(1) + " (space in link target: use %20 or <...>)"})
        for m in WIKI_RE.finditer(prose):
            check_wikilink(p, m)
        for m in WIKI_RE.finditer(text[:end]):
            check_wikilink(p, m)

    for stem, ps in sorted(by_base.items()):
        if len(ps) > 1 and stem + ".md" not in INDEX_NAMES:
            f["duplicate_basenames"].append({"basename": ps[0].name, "files": [rel(x, root) for x in ps]})
    for key, (n, p) in inbound.items():
        if n == 0 and not (p.name.lower() in INDEX_NAMES and resolved_path(p.parent) == root):
            f["orphans"].append(rel(p, root))
    folders = {}
    for p in files:
        folders.setdefault(p.parent, []).append(p)
    for folder, ps in sorted(folders.items()):
        covered = all(res(x) in from_index for x in ps)
        if index_in(folder, names_of) is None and not covered:
            f["folders_without_index"].append(rel(folder, root) or ".")
    f["_root"], f["_texts"], f["_boms"], f["_files"], f["_folders"] = root, texts, boms, files, folders
    f["_by_base"], f["_by_name_any"], f["_include_appdata"] = by_base, by_name_any, include_appdata
    return f


# ---------- report ----------

def error_count(f):
    return len(f["broken_md_links"]) + len(f["broken_wikilinks"]) + len(f["ambiguous_wikilinks"]) + len(f["frontmatter_errors"])


def report(f, max_items):
    errs = error_count(f)
    print(f"vault-lint {f['_root']}: {f['files']} markdown files, {f['md_links']} markdown links, {f['wikilinks']} wikilinks")
    print(f"  errors {errs}: broken md links {len(f['broken_md_links'])}, broken wikilinks {len(f['broken_wikilinks'])}, "
          f"ambiguous wikilinks {len(f['ambiguous_wikilinks'])}, frontmatter {len(f['frontmatter_errors'])}")
    print(f"  warnings: orphans {len(f['orphans'])}, folders without index {len(f['folders_without_index'])}, "
          f"duplicate basenames {len(f['duplicate_basenames'])}, links outside root {len(f['links_outside_root'])}, "
          f"unreadable files {len(f['unreadable_files'])}")

    def show(label, items, fmt):
        if not items:
            return
        print(f"  {label}:")
        for it in items[:max_items]:
            print("    " + fmt(it))
        if len(items) > max_items:
            print(f"    ... {len(items) - max_items} more (use --json or --max)")

    show("broken markdown links", f["broken_md_links"], lambda i: f"{i['file']} -> {i['target']}")
    show("broken wikilinks", f["broken_wikilinks"], lambda i: f"{i['file']} -> [[{i['target']}]]")
    show("ambiguous wikilinks", f["ambiguous_wikilinks"], lambda i: f"{i['file']} -> [[{i['target']}]] matches {', '.join(i['candidates'])}")
    show("frontmatter", f["frontmatter_errors"], lambda i: f"{i['file']}: {i['error']}")
    show("duplicate basenames", f["duplicate_basenames"], lambda i: f"{i['basename']}: {', '.join(i['files'])}")
    show("folders without an index", f["folders_without_index"], lambda i: i)
    show("orphans (no inbound link)", f["orphans"], lambda i: i)
    show("links outside the root (Obsidian cannot follow them from a vault)", f["links_outside_root"], lambda i: f"{i['file']} -> {i['target']}")
    show("unreadable files and folders (skipped)", f["unreadable_files"], lambda i: f"{i['file']}: {i['error']}")
    if f["wikilinks"]:
        print("  note: wikilinks do not render on GitHub or in VS Code; --to-markdown-links converts them")
    return errs


# ---------- fixes ----------

def fix_index(f):
    root = f["_root"]
    pending = {(root / r if r != "." else root) for r in f["folders_without_index"]}
    written = []
    md_folders = set(f["_folders"])

    def index_below(d):
        """Relative path of the index a folder will have after this run, or the nearest one below it."""
        for cand in sorted((x for x in md_folders if x == d or d in x.parents), key=lambda x: len(x.parts)):
            if cand in pending:
                return posix((cand / "INDEX.md").relative_to(d))
            idx = index_in(cand)
            if idx is not None:
                return posix(idx.relative_to(d))
        return None

    for folder in sorted(pending, key=lambda d: len(d.parts)):
        entries = sorted(p for p in f["_files"] if p.parent == folder)
        children = set()
        for d in md_folders:
            if d != folder and folder in d.parents:
                c = d
                while c.parent != folder:
                    c = c.parent
                children.add(c)
        lines = [f"# {folder.name or root.name}", "",
                 "Index of this folder: one line per document, saying what it holds. Add a line when you add a file.", ""]
        for p in entries:
            text = f["_texts"][p]
            clause = purpose_of(text)
            lines.append(f"- [{title_of(p, text)}]({quote(p.name)})" + (f": {clause}" if clause else ""))
        for c in sorted(children):
            below = index_below(c)
            target = f"{c.name}/{below}" if below else f"{c.name}/"
            lines.append(f"- [{c.name}/]({quote(target)})")
        out = folder / "INDEX.md"
        write(out, "\n".join(lines) + "\n")
        written.append(rel(out, root))
        if folder == root:
            continue
        # Link the new index from the nearest index above, unless that ancestor is also being written now
        # (its listing already links this folder) or it is a generated everlast index (rebuilt from frontmatter).
        anc = folder.parent
        while True:
            if anc in pending:
                break
            idx = index_in(anc)
            if idx is not None:
                try:
                    txt, bom = read(idx)
                except OSError:
                    break
                if "everlast.py index" in txt:
                    break
                have = {unquote(link_target(m)).rstrip("/") for m in MD_LINK_RE.finditer(prose_only(txt))}
                frel = posix(folder.relative_to(anc))
                target = frel + "/INDEX.md"
                if target not in have and frel not in have:
                    nl = newline_of(txt)
                    write(idx, txt.rstrip("\r\n") + f"{nl}- [{frel}/]({quote(target)}){nl}", bom)
                    written.append(rel(idx, root) + " (one line)")
                break
            if anc == root or anc.parent == anc:
                break
            anc = anc.parent
    return written


def to_markdown_links(f, dry=False):
    """Rewrite wikilinks; with dry=True only list the files that would change."""
    root = f["_root"]
    rewritten = []
    for p in f["_files"]:
        text = f["_texts"][p]

        def sub(m):
            embed, name, anchor, alias = m.group(1), m.group(2).strip().rstrip("\\"), m.group(3) or "", m.group(4)
            label = alias.lstrip("\\")[1:] if alias else (name or anchor.lstrip("#"))
            enc_anchor = "#" + quote(anchor[1:], safe="^/") if anchor else ""
            if embed:
                return m.group(0)
            if not name:
                return f"[{label}]({enc_anchor})"
            matches = resolve_wikilink(name, False, f["_by_base"], f["_by_name_any"])
            if len(matches) != 1:
                return m.group(0)
            target = posix(os.path.relpath(matches[0], p.parent))
            return f"[{label}]({quote(target)}{enc_anchor})"

        new = "".join(WIKI_RE.sub(sub, c) if prose else c for c, prose in split_prose(text))
        if new != text:
            if not dry:
                write(p, new, f["_boms"][p])
            rewritten.append(rel(p, root))
    return rewritten


def root_index(f, groups):
    """Write <root>/INDEX.md only: one line per top-level folder that holds markdown (or per child of a
    --group folder such as Claude/Projects), linking the folder's own index by its H1 title; folders with
    markdown but no index are listed unlinked with their counts. Never overwrites a root INDEX.md.
    Returns the written path, or None when one exists."""
    root = f["_root"]
    out = root / "INDEX.md"
    if any(n.lower() == "index.md" for n in (names_in(root) or ())):
        return None
    counts = {}
    for p in f["_files"]:
        parts = p.relative_to(root).parts[:-1]
        for i in range(1, len(parts) + 1):
            counts[parts[:i]] = counts.get(parts[:i], 0) + 1
    groups = [tuple(x for x in g.replace("\\", "/").split("/") if x) for g in groups]
    groups = [g for g in groups if g in counts]

    def expand(k):
        """A folder above a group stands for its other children; a group is listed in its own section."""
        if k in groups:
            return []
        if any(g[:len(k)] == k for g in groups):
            return [x for c in sorted(c for c in counts if len(c) == len(k) + 1 and c[:len(k)] == k) for x in expand(c)]
        return [k]

    def index_through(k):
        """The folder's index, or the index of its only markdown subfolder when it holds no markdown itself
        (Documents/Everlast -> Documents/Everlast/vault/README.md)."""
        while True:
            idx = index_in(root.joinpath(*k))
            if idx is not None:
                return idx
            kids = [c for c in counts if len(c) == len(k) + 1 and c[:len(k)] == k]
            if len(kids) != 1 or counts[kids[0]] != counts[k]:
                return None
            k = kids[0]

    sections = [("/".join(g), sorted(c for c in counts if len(c) == len(g) + 1 and c[:len(g)] == g)) for g in groups]
    rest = [x for k in sorted(c for c in counts if len(c) == 1) for x in expand(k)]
    if rest:
        sections.append(("Other folders" if groups else "Folders", rest))
    name = root.name or posix(root)
    title = f"{name} index"
    left_out = "Hidden and build folders are" if f["_include_appdata"] else "Hidden folders, build folders and AppData are"
    lines = ["---", "title: " + (json.dumps(title) if re.search(r"[:#\[\]{}]", title) else title),
             f"date: {datetime.date.today().isoformat()}", "tags: [index, moc]", "---", "",
             f"# {title}", "",
             "Entry point for the markdown under this folder: one line per folder, linking its index by title. "
             f"Folders listed without a link have no index yet; counts are markdown files. {left_out} left out.", ""]
    top_files = sorted(p for p in f["_files"] if p.parent == root and p.name.lower() not in INDEX_NAMES)
    if top_files:
        lines += ["## Files at the root", ""]
        lines += [f"- [{title_of(p, f['_texts'].get(p, ''))}]({quote(p.name)})" for p in top_files] + [""]
    for heading, folders in sections:
        linked, bare = [], []
        for k in folders:
            idx = index_through(k)
            if idx is None:
                bare.append(k)
                continue
            text = f["_texts"].get(idx, "")
            clause = purpose_of(text)
            linked.append((k, f"- [{title_of(idx, text)}]({quote(posix(idx.relative_to(root)))})"
                              + (f": {clause}" if clause else "") + f" ({counts[k]} file{'s' if counts[k] != 1 else ''})"))
        if not (linked or bare):
            continue
        lines += [f"## {heading}", ""]
        lines += [line for k, line in sorted(linked, key=lambda x: (-counts[x[0]], x[0]))]
        if bare:
            bare.sort(key=lambda k: (-counts[k], k))
            lines.append("- No index yet: " + ", ".join(f"`{'/'.join(k)}` ({counts[k]})" for k in bare))
        lines.append("")
    write(out, "\n".join(lines).rstrip("\n") + "\n")
    return out


def home_reason(root, n_files):
    """Why a tree is too big or too personal for a bulk fix, or None."""
    root = Path(root).resolve()
    if (root / "NTUSER.DAT").exists():
        return "the root is a Windows user profile (it holds NTUSER.DAT)"
    for var in ("USERPROFILE", "HOME"):
        v = os.environ.get(var)
        try:
            if v and resolved_path(v) == root:
                return f"the root is the home folder (${var})"
        except OSError:
            pass
    if n_files > BIG_TREE:
        return f"the tree holds {n_files} markdown files (over {BIG_TREE})"
    return None


def vault_init(root, ignore):
    root = Path(root).resolve()
    ob = root / ".obsidian"
    ob.mkdir(exist_ok=True)
    app = ob / "app.json"
    cfg = json.loads(read(app)[0]) if app.exists() else {}
    cfg["useMarkdownLinks"] = True
    cfg["newLinkFormat"] = "relative"
    cfg["alwaysUpdateLinks"] = True
    cfg["showUnsupportedFiles"] = False
    filters = list(cfg.get("userIgnoreFilters", []))
    for d in sorted(SKIP_DIRS - {".git", ".obsidian", ".trash"}):
        if (root / d).is_dir() and d + "/" not in filters:
            filters.append(d + "/")
    for d in ignore:
        d = d.strip("/\\") + "/"
        if d not in filters:
            filters.append(d)
    cfg["userIgnoreFilters"] = filters
    write(app, json.dumps(cfg, indent=2) + "\n")
    gi = root / ".gitignore"
    lines = [".obsidian/workspace.json", ".obsidian/workspace-mobile.json", ".obsidian/cache", ".obsidian/plugins/*/data.json"]
    header = "# Obsidian: per-machine state stays local; app.json travels"
    if gi.exists():
        existing, bom = read(gi)
        have = {ln.strip() for ln in existing.splitlines()}
        add = [l for l in lines if l not in have]
        if add:
            nl = newline_of(existing)
            write(gi, existing.rstrip("\r\n") + nl + nl + header + nl + nl.join(add) + nl, bom)
    else:
        add = lines
        write(gi, header + "\n" + "\n".join(lines) + "\n")
    print(f"vault config written: {app} (markdown links, relative paths, ignored: {', '.join(filters) or 'none'})")
    print(f".gitignore: {'added ' + ', '.join(add) if add else 'already covered'}")
    print("open it: Obsidian > Open folder as vault > " + str(root))


def probe():
    exe = shutil.which("obsidian") or shutil.which("obsidian.com")
    cands = [Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Obsidian" / "Obsidian.exe",
             Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Obsidian" / "Obsidian.exe",
             Path("/Applications/Obsidian.app"), Path.home() / ".local" / "bin" / "obsidian"]
    if os.name == "nt":
        cands += [Path(f"{d}:/Program Files/Obsidian/Obsidian.exe") for d in "DEFG" if Path(f"{d}:/").exists()]
    installed = next((str(c) for c in cands if c.exists()), None)
    # On Windows the toggle drops Obsidian.com beside Obsidian.exe and adds that folder to the user PATH;
    # a shell opened before the toggle does not see it, so report the shim's full path as well.
    shim = None
    if installed and os.name == "nt":
        cand = Path(installed).parent / "Obsidian.com"
        shim = str(cand) if cand.exists() else None
    run_as = exe or shim
    ver, vaults = None, None
    if run_as:
        try:
            utf8 = {"capture_output": True, "text": True, "encoding": "utf-8", "errors": "replace", "timeout": 20}
            ver = subprocess.run([run_as, "version"], **utf8).stdout.strip()
            vaults = [v for v in subprocess.run([run_as, "vaults"], **utf8).stdout.splitlines() if v.strip()]
        except Exception as e:  # noqa: BLE001
            ver = f"error: {e}"
    print(json.dumps({"cli_on_path": exe, "cli_shim": shim, "cli_version": ver, "vaults": vaults, "app_found": installed,
                      "enable": "Obsidian > Settings > General > Command line interface (needs the 1.12.7+ installer; restart the terminal afterwards, or call cli_shim by full path)"}, indent=2))


# ---------- main ----------

def main():
    # UTF-8 out, always: a cp1252 console turned em dashes in titles into mojibake (2026-10-13), and a
    # non-ASCII file name used to crash the report when stdout was a pipe.
    for s in (sys.stdout, sys.stderr):
        if hasattr(s, "reconfigure"):
            try:
                s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("root", nargs="?", help="folder to check (a vault, a docs folder, a repo)")
    ap.add_argument("--json", action="store_true", help="machine-readable report on stdout (fix messages go to stderr)")
    ap.add_argument("--max", type=int, default=None,
                    help="items shown per list: 15 by default in the text report; --json lists everything unless --max is given")
    ap.add_argument("--exclude", nargs="*", default=[], metavar="NAME", help="folder names to skip, matched at any depth")
    ap.add_argument("--include-appdata", action="store_true",
                    help="also walk AppData, Application Data and Local Settings (skipped by default; ask the user first)")
    ap.add_argument("--fix-index", action="store_true", help="write INDEX.md where a folder has no index and link it from the index above")
    ap.add_argument("--root-index", action="store_true",
                    help="write only <root>/INDEX.md (never over an existing one): each top folder's index linked by title, folders without one listed with counts")
    ap.add_argument("--group", nargs="*", default=[], metavar="PATH",
                    help="with --root-index: list the children of these folders (e.g. Claude/Projects Documents) under their own heading")
    ap.add_argument("--yes", action="store_true",
                    help="let --fix-index and --to-markdown-links write on a user profile or a tree of more than 1,000 markdown files")
    ap.add_argument("--to-markdown-links", action="store_true", help="rewrite wikilinks that resolve to one file as relative markdown links")
    ap.add_argument("--vault-init", action="store_true", help="write .obsidian/app.json (markdown links, relative paths, build folders ignored) and .gitignore lines")
    ap.add_argument("--ignore", nargs="*", default=[], metavar="FOLDER", help="extra folders for Obsidian to ignore (with --vault-init)")
    ap.add_argument("--probe", action="store_true", help="report whether the obsidian CLI is on PATH and where the app is")
    a = ap.parse_args()
    if a.probe:
        probe()
        return
    if not a.root:
        ap.error("root is required")
    if not Path(a.root).is_dir():
        ap.error(f"root is not a directory: {a.root}")
    if a.vault_init:
        vault_init(a.root, a.ignore)
        return
    def rescan():
        return scan(a.root, a.exclude, a.include_appdata)

    f = rescan()
    messages, written, rewritten, refused = [], [], [], None
    reason = home_reason(f["_root"], f["files"]) if (a.fix_index or a.to_markdown_links) and not a.yes else None
    if reason:
        would = []
        if a.fix_index:
            n = len(f["folders_without_index"])
            would.append(f"--fix-index would write {n} INDEX.md file(s) and add a line to the index above each")
        if a.to_markdown_links:
            would.append(f"--to-markdown-links would rewrite {len(to_markdown_links(f, dry=True))} file(s)")
        refused = (f"refused: {reason}; " + "; ".join(would) +
                   ". Nothing was written. Ask the user to pick a subfolder, use --root-index for one root INDEX.md, or rerun with --yes.")
        messages.append(refused)
    else:
        if a.to_markdown_links:
            rewritten = to_markdown_links(f)
            messages.append(f"rewrote wikilinks in {len(rewritten)} file(s); embeds, ambiguous and unresolved names left as they were")
            f = rescan()
    if a.root_index:
        out_path = root_index(f, a.group)
        if out_path is None:
            messages.append("root INDEX.md exists; not overwritten (edit it by hand)")
        else:
            written.append(rel(out_path, f["_root"]))
            messages.append(f"wrote {rel(out_path, f['_root'])} (root only)")
            f = rescan()
    if a.fix_index and not refused:
        fixed = fix_index(f)
        written += fixed
        messages.append("wrote " + (", ".join(fixed) if fixed else "nothing (every folder has an index)"))
        f = rescan()
    if a.json:
        for m in messages:
            print(m, file=sys.stderr)
        out = {k: v for k, v in f.items() if not k.startswith("_")}
        if a.max is not None:
            # Counts stay whole; long lists are cut so a big tree's report fits in an agent's context.
            out["truncated"] = {k: len(v) for k, v in out.items() if isinstance(v, list) and len(v) > a.max}
            out.update({k: v[:a.max] for k, v in out.items() if isinstance(v, list)})
        out["written"], out["rewritten"], out["refused"] = written, rewritten, refused
        print(json.dumps(out, indent=2))
        errs = error_count(f)
    else:
        for m in messages:
            print(m)
        errs = report(f, 15 if a.max is None else a.max)
    sys.exit(3 if refused else 1 if errs else 0)


if __name__ == "__main__":
    main()
