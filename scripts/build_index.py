#!/usr/bin/env python3
"""Builds the index of the base from the Properties of notes (notes/) and cards (wiki/).

Writes only to wiki/index/. Does not change notes or cards.

    python3 scripts/build_index.py            # rebuild the index
    python3 scripts/build_index.py --check    # write nothing, report only
    python3 scripts/build_index.py --pending  # notes with no description or a stale one,
                                              # one JSON line each

Descriptions of my notes that have no description field come from
wiki/_meta/note-descriptions.jsonl. Line format:
    {"note": "Note name", "sha": "<first 12 chars of the file's sha1>", "description": "..."}
"""
import argparse
import collections
import hashlib
import json
import os
import re
import signal
import sys
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_DIR = os.path.join(ROOT, "wiki", "index")
DESCRIPTIONS = os.path.join(ROOT, "wiki", "_meta", "note-descriptions.jsonl")
WIKI_SKIP_DIRS = {"index", "_meta"}
WIKI_SKIP_FILES = {"log.md"}
MIN_THEME_SIZE = 5      # a topic with fewer entries goes to index-other.md
STUB_BODY_CHARS = 80    # a shorter note counts as a stub (a heading and a link)
UNTYPED = "untyped"
HEADER = "> Built by `scripts/build_index.py`. Do not edit by hand: edits are lost on the next rebuild.\n"

FM_RE = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.S)
KEY_RE = re.compile(r"^([A-Za-z_][\w\- ]*):[ \t]*(.*)$")
ITEM_RE = re.compile(r"^\s+-\s*(.*)$")
NFC = lambda s: unicodedata.normalize("NFC", s)


def unquote(value):
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return value.strip()


def parse_frontmatter(text):
    """Minimal YAML parsing: `key: value`, lists as `- ` and `[a, b]`."""
    match = FM_RE.match(text)
    if not match:
        return {}, text
    props, key = {}, None
    for line in match.group(1).split("\n"):
        key_match = KEY_RE.match(line)
        if key_match:
            key, value = key_match.group(1).strip(), key_match.group(2).strip()
            if value.startswith("[") and value.endswith("]"):
                props[key] = [unquote(x) for x in value[1:-1].split(",") if x.strip()]
            elif value:
                props[key] = unquote(value)
            else:
                props[key] = []
            continue
        item_match = ITEM_RE.match(line)
        if item_match and key is not None:
            if not isinstance(props.get(key), list):
                props[key] = [props[key]] if props.get(key) else []
            item = unquote(item_match.group(1))
            if item:
                props[key].append(item)
    return props, text[match.end():]


def as_list(value):
    if value is None or value == "":
        return []
    return value if isinstance(value, list) else [value]


def as_text(value):
    if isinstance(value, list):
        return ", ".join(value)
    return value or ""


def load_descriptions():
    result = {}
    if not os.path.exists(DESCRIPTIONS):
        return result
    with open(DESCRIPTIONS, encoding="utf-8") as handle:
        for number, line in enumerate(handle, 1):
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
                result[NFC(row["note"])] = (row.get("sha", ""), row["description"].strip())
            except (ValueError, KeyError) as error:
                print("! note-descriptions.jsonl:%d skipped: %s" % (number, error), file=sys.stderr)
    return result


def collect(zone):
    entries = []
    base = os.path.join(ROOT, zone)
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if zone == "wiki" and folder == base:
            dirs[:] = [d for d in dirs if d not in WIKI_SKIP_DIRS]
        for name in sorted(files):
            if not name.endswith(".md") or name.startswith("."):
                continue
            if zone == "wiki" and folder == base and name in WIKI_SKIP_FILES:
                continue
            path = os.path.join(folder, name)
            with open(path, "rb") as handle:
                raw = handle.read()
            props, body = parse_frontmatter(raw.decode("utf-8", errors="replace"))
            entries.append({
                "zone": zone,
                "name": NFC(name[:-3]),
                "path": os.path.relpath(path, ROOT),
                "sha": hashlib.sha1(raw).hexdigest()[:12],
                "props": props,
                "body_chars": len(body.strip()),
            })
    return entries


def clean_tag(tag):
    return tag.strip().lstrip("#")


def link(name):
    return "[[%s]]" % name if not re.search(r"[\[\]|#^]", name) else "`%s`" % name


def theme_file(theme):
    return "index-%s" % re.sub(r"[\\/:*?\"<>|#^\[\]]+", "_", theme)


def entry_line(entry, descriptions):
    props = entry["props"]
    description = as_text(props.get("description")).strip()
    if not description and entry["zone"] == "notes":
        description = descriptions.get(entry["name"], ("", ""))[1]
    parts = [link(entry["name"])]
    if description:
        parts.append("- " + description.replace("\n", " "))
    extra = []
    if entry["zone"] == "wiki":
        for key in ("topic", "kind", "evidence", "status"):
            if as_text(props.get(key)):
                extra.append("%s: %s" % (key, as_text(props[key])))
    elif entry["body_chars"] < STUB_BODY_CHARS:
        extra.append("stub")
    aliases = [a for a in as_list(props.get("aliases")) if a]
    if aliases:
        extra.append("aliases: " + ", ".join(aliases))
    tags = [clean_tag(t) for t in as_list(props.get("tags")) if clean_tag(t)]
    if tags:
        extra.append("tags: " + ", ".join(tags))
    if extra:
        parts.append("· " + " · ".join(extra))
    return "- " + " ".join(parts)


def build(entries, descriptions):
    themes = collections.defaultdict(list)
    for entry in entries:
        theme = as_text(entry["props"].get("type")).strip() or UNTYPED
        themes[theme].append(entry)

    files = {}
    big = sorted((t for t in themes if t != UNTYPED and len(themes[t]) >= MIN_THEME_SIZE), key=str.lower)
    small = sorted((t for t in themes if t != UNTYPED and len(themes[t]) < MIN_THEME_SIZE), key=str.lower)

    def section(items):
        lines = []
        notes = sorted((e for e in items if e["zone"] == "notes"), key=lambda e: e["name"].lower())
        cards = sorted((e for e in items if e["zone"] == "wiki"), key=lambda e: e["name"].lower())
        if notes:
            lines += ["", "**My notes (%d)**" % len(notes), ""] + [entry_line(e, descriptions) for e in notes]
        if cards:
            lines += ["", "**Wiki: cards and summaries (%d)**" % len(cards), ""] + [entry_line(e, descriptions) for e in cards]
        return lines

    for theme in big:
        files[theme_file(theme)] = "\n".join(["# Index: %s" % theme, "", HEADER.rstrip()] + section(themes[theme])) + "\n"
    if small:
        lines = ["# Index: small topics", "", HEADER.rstrip()]
        for theme in small:
            lines += ["", "## %s" % theme] + section(themes[theme])
        files["index-other"] = "\n".join(lines) + "\n"
    if themes.get(UNTYPED):
        files["index-untyped"] = "\n".join(["# Index: no topic (empty type)", "", HEADER.rstrip()] + section(themes[UNTYPED])) + "\n"

    # Root index: topic, number of entries, most frequent tags.
    lines = ["# Base index", "", HEADER.rstrip(), "",
             "| Topic (type) | File | Notes | Wiki | Top tags |", "|---|---|---|---|---|"]

    def row(theme, target):
        items = themes[theme]
        tags = collections.Counter(clean_tag(t) for e in items for t in as_list(e["props"].get("tags")) if clean_tag(t))
        top = ", ".join(t for t, _ in tags.most_common(8))
        notes = sum(1 for e in items if e["zone"] == "notes")
        return "| %s | [[%s]] | %d | %d | %s |" % (theme, target, notes, len(items) - notes, top)

    for theme in sorted(big, key=lambda t: (-len(themes[t]), t.lower())):
        lines.append(row(theme, theme_file(theme)))
    for theme in small:
        lines.append(row(theme, "index-other"))
    if themes.get(UNTYPED):
        lines.append(row(UNTYPED, "index-untyped"))
    files["index"] = "\n".join(lines) + "\n"

    # All tags of the base: the agent uses only existing ones.
    tags = collections.Counter(clean_tag(t) for e in entries for t in as_list(e["props"].get("tags")) if clean_tag(t))
    lines = ["# Tags of the base", "", HEADER.rstrip(), "", "Tags in total: %d. In brackets: the number of notes and cards." % len(tags), ""]
    by_count = collections.defaultdict(list)
    for tag, count in tags.items():
        by_count[count].append(tag)
    for count in sorted(by_count, reverse=True):
        names = sorted(by_count[count], key=str.lower)
        if count >= 5:
            lines += ["- %s (%d)" % (name, count) for name in names]
        else:
            lines += ["", "**%d each:** %s" % (count, ", ".join(names))]
    files["index-tags"] = "\n".join(lines) + "\n"
    return files, themes


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="report only, write nothing")
    parser.add_argument("--pending", action="store_true", help="print notes without an up-to-date description")
    args = parser.parse_args()
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # exit quietly under `| head`

    descriptions = load_descriptions()
    notes, wiki = collect("notes"), collect("wiki")
    entries = notes + wiki

    missing, stale = [], []
    for entry in notes:
        if as_text(entry["props"].get("description")).strip():
            continue
        known = descriptions.get(entry["name"])
        if not known:
            missing.append(entry)
        elif known[0] != entry["sha"]:
            stale.append(entry)

    if args.pending:
        for entry in missing + stale:
            print(json.dumps({"note": entry["name"], "path": entry["path"], "sha": entry["sha"],
                              "reason": "missing" if entry in missing else "stale"}, ensure_ascii=False))
        return 0

    files, themes = build(entries, descriptions)

    # Names in wiki/ must not match note names: links go by name.
    note_names = {e["name"].lower() for e in notes}
    collisions = sorted(e["path"] for e in wiki if e["name"].lower() in note_names)
    collisions += sorted("wiki/index/%s.md" % name for name in files if name.lower() in note_names)
    orphans = sorted(name for name in descriptions if name.lower() not in note_names)

    written = removed = 0
    if not args.check:
        os.makedirs(INDEX_DIR, exist_ok=True)
        for name, content in files.items():
            path = os.path.join(INDEX_DIR, name + ".md")
            old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
            if old != content:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(content)
                written += 1
        for name in os.listdir(INDEX_DIR):
            if name.startswith("index") and name.endswith(".md") and name[:-3] not in files:
                os.remove(os.path.join(INDEX_DIR, name))
                removed += 1

    print("notes: %d, wiki entries: %d, topics: %d, index files: %d" % (len(notes), len(wiki), len(themes), len(files)))
    print("notes without a description: %d, with a stale description: %d" % (len(missing), len(stale)))
    if orphans:
        print("descriptions for notes that do not exist: %d (for example: %s)" % (len(orphans), orphans[0]))
    if collisions:
        print("! same name in wiki and notes: %s" % "; ".join(collisions))
    if not args.check:
        print("files written: %d, stale files removed: %d" % (written, removed))
    return 1 if collisions else 0


if __name__ == "__main__":
    sys.exit(main())
