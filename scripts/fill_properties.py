#!/usr/bin/env python3
"""Fills empty Properties of my notes from the agent's proposals.

I run it myself from a regular terminal: writing to notes/ is closed for the agent.

    python3 scripts/fill_properties.py                     # show what would be written; changes nothing
    python3 scripts/fill_properties.py --apply             # write
    python3 scripts/fill_properties.py --apply --new-tags  # also write tags that are not in the base yet
    python3 scripts/fill_properties.py --pending           # notes with empty tags or type, one JSON line each
    python3 scripts/fill_properties.py --pending --days 7  # the same, only notes created or changed in 7 days

How it works:
  1. I create a note and write its text. The fields description, aliases, tags and type may stay empty.
  2. The agent reads such notes (--pending) and writes its proposals to
     wiki/_meta/properties-proposals.jsonl, one JSON line per note:
       {"note": "Note name", "sha": "<first 12 chars of the file's sha1>", "description": "...",
        "aliases": ["..."], "tags": ["..."], "type": "..."}
     Any of the four fields may be missing.
  3. I look at the preview and run the script with --apply.

What the script may do to a note:
  * write description, aliases, tags and type, each only when the field is empty or missing;
  * replace unexpanded Templater lines in created, modified and uid with the dates of the file;
  * add a Properties block by the basic_note_tmpl template when the note has none.
It never changes the text of a note or a field that already has a value. A note that changed after
the agent read it (another sha) is skipped: the proposal has to be made again.

A tag that is not in the base yet is written only with --new-tags, and only in the base format
(English letters, digits and `_`). With --apply the script also empties the proposals file (skipped
proposals have to be made again), refreshes wiki/_meta/note-descriptions.jsonl, appends a line to wiki/log.md and
rebuilds the index.
"""
import argparse
import datetime
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import time

from build_index import FM_RE, KEY_RE, NFC, as_list, as_text, parse_frontmatter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NOTES = os.path.join(ROOT, "notes")
WIKI = os.path.join(ROOT, "wiki")
PROPOSALS = os.path.join(WIKI, "_meta", "properties-proposals.jsonl")
DESCRIPTIONS = os.path.join(WIKI, "_meta", "note-descriptions.jsonl")
LOG = os.path.join(WIKI, "log.md")

FILLABLE = ["description", "aliases", "tags", "type"]
TEMPLATE_ORDER = ["description", "aliases", "tags", "type", "source_url", "referenced_by",
                  "referenced_to", "created", "modified", "uid"]
DATE_KEYS = ["created", "modified", "uid"]
NEW_TAG_RE = re.compile(r"^[A-Za-z0-9_]+$")
TYPE_RE = re.compile(r"^[^\s:#\[\]{},\"']+$")
PLAIN_RE = re.compile(r"^[^\s\-?:,\[\]{}#&*!|>'\"%@`][^\n]*$")
YAML_WORDS = {"true", "false", "null", "yes", "no", "on", "off", "~"}
WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]


class Skip(Exception):
    """The proposal cannot be applied; the exception text is the reason."""


# --- reading the base ---------------------------------------------------------

def sha12(raw):
    return hashlib.sha1(raw).hexdigest()[:12]


def note_files():
    """{note name: path} for every note in notes/."""
    found = {}
    for folder, dirs, files in os.walk(NOTES):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for name in sorted(files):
            if name.endswith(".md") and not name.startswith("."):
                found[NFC(name[:-3])] = os.path.join(folder, name)
    return found


def base_vocabulary(notes):
    """Tags, types and uids already used in notes/ and wiki/ ({lowercase: spelling in the base})."""
    tags, types, uids = {}, {}, set()
    paths = list(notes.values())
    for folder, dirs, files in os.walk(WIKI):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("index", "_meta")]
        paths += [os.path.join(folder, n) for n in files if n.endswith(".md") and n != "log.md"]
    for path in paths:
        with open(path, encoding="utf-8", errors="replace") as handle:
            props, _ = parse_frontmatter(handle.read())
        for tag in as_list(props.get("tags")):
            tag = tag.strip().lstrip("#")
            if tag:
                tags.setdefault(tag.lower(), tag)
        kind = as_text(props.get("type")).strip()
        if kind:
            types.setdefault(kind.lower(), kind)
        uid = as_text(props.get("uid")).strip()
        if uid.isdigit():
            uids.add(uid)
    return tags, types, uids


def load_proposals():
    """[(raw line, row or None, error text)] in file order."""
    rows = []
    if not os.path.exists(PROPOSALS):
        return rows
    with open(PROPOSALS, encoding="utf-8") as handle:
        for line in handle:
            line = line.rstrip("\n")
            if not line.strip():
                continue
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("note"), str):
                    raise ValueError("no note name")
                rows.append((line, row, ""))
            except ValueError as error:
                rows.append((line, None, str(error)))
    return rows


# --- the Properties block -----------------------------------------------------

def split_block(block):
    """Lines of the block and {key: (first line, line after the last one)}."""
    lines, spans, key = block.split("\n"), {}, None
    for number, line in enumerate(lines):
        found = KEY_RE.match(line)
        if found:
            key = found.group(1).strip()
            spans[key] = (number, number + 1)
        elif key is not None:
            spans[key] = (spans[key][0], number + 1)
    return lines, spans


def is_empty(lines, span):
    """True when the key holds no value: nothing after the colon and no filled list items."""
    first = KEY_RE.match(lines[span[0]]).group(2).strip()
    if first not in ("", "[]", '""', "''", "null", "~"):
        return False
    return all(re.fullmatch(r"\s*(-\s*(\"\"|'')?\s*)?", line) for line in lines[span[0] + 1:span[1]])


def scalar(value):
    """A YAML value on one line: plain when that is safe, otherwise in double quotes."""
    value = " ".join(str(value).split())
    plain = PLAIN_RE.match(value) and ": " not in value and " #" not in value \
        and not value.endswith(":") and value.lower() not in YAML_WORDS \
        and not re.fullmatch(r"[\d.eE+\-_:]+", value)
    return value if plain else json.dumps(value, ensure_ascii=False)


def render(key, value):
    if key in ("aliases", "tags"):
        return ["%s:" % key] + ["  - %s" % scalar(item) for item in value]
    return ["%s: %s" % (key, scalar(value))]


def modified_text(when):
    """Template format: dddd Do MMMM YYYY HH:mm:ss, for example Tuesday 4th March 2025 16:28:34."""
    day = when.day
    suffix = "th" if 11 <= day % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return "%s %d%s %s %d %s" % (WEEKDAYS[when.weekday()], day, suffix, MONTHS[when.month - 1],
                                 when.year, when.strftime("%H:%M:%S"))


def file_dates(path, uids):
    """Values for created, modified and uid from the dates of the file; the uid is not used elsewhere."""
    stat = os.stat(path)
    born = datetime.datetime.fromtimestamp(getattr(stat, "st_birthtime", stat.st_mtime))
    changed = datetime.datetime.fromtimestamp(stat.st_mtime)
    stamp = born
    while stamp.strftime("%Y%m%d%H%M%S") in uids:
        stamp += datetime.timedelta(seconds=1)
    uids.add(stamp.strftime("%Y%m%d%H%M%S"))
    return {"created": born.strftime("%Y-%m-%d %H:%M"), "modified": modified_text(changed),
            "uid": stamp.strftime("%Y%m%d%H%M%S")}


# --- one proposal -------------------------------------------------------------

def clean_values(row, tags, types, allow_new_tags):
    """Proposal values ready to write, plus messages about what was left out."""
    values, notes = {}, []
    description = row.get("description")
    if isinstance(description, str) and description.strip():
        values["description"] = " ".join(description.split())
    aliases = [" ".join(str(a).split()) for a in as_list(row.get("aliases")) if str(a).strip()]
    if aliases:
        values["aliases"] = list(dict.fromkeys(aliases))
    known, new, bad = [], [], []
    for tag in as_list(row.get("tags")):
        tag = str(tag).strip().lstrip("#")
        if not tag:
            continue
        if tag.lower() in tags:
            known.append(tags[tag.lower()])
        elif NEW_TAG_RE.match(tag):
            new.append(tag)
        else:
            bad.append(tag)
    if new and not allow_new_tags:
        notes.append("? new tags, not written without --new-tags: %s" % ", ".join(new))
        new = []
    if bad:
        notes.append("! tags in a wrong format, left out: %s" % ", ".join(bad))
    if known or new:
        values["tags"] = list(dict.fromkeys(known + new))
        if new:
            notes.append("? new tags written: %s" % ", ".join(new))
    kind = row.get("type")
    if isinstance(kind, str) and kind.strip():
        kind = kind.strip()
        if kind.lower() in types:
            values["type"] = types[kind.lower()]
        elif TYPE_RE.match(kind):
            values["type"] = kind
            notes.append("? new type, no other note has it: %s" % kind)
        else:
            notes.append("! type in a wrong format, left out: %s" % kind)
    return values, notes


def plan(row, path, vocabulary, allow_new_tags):
    """(new text of the note, old sha, report lines, fields written). Raises Skip."""
    tags, types, uids = vocabulary
    with open(path, "rb") as handle:
        raw = handle.read()
    old_sha = sha12(raw)
    if row.get("sha") != old_sha:
        raise Skip("the note changed after the proposal was made (sha %s, proposal %s); ask the agent again"
                   % (old_sha, row.get("sha")))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise Skip("the note is not valid UTF-8")
    values, remarks = clean_values(row, tags, types, allow_new_tags)
    report, written = [], []

    head = FM_RE.match(text)
    if not head:
        if text.lstrip().startswith("---"):
            raise Skip("the Properties block is not recognised (no closing line or unusual line ends)")
        if not values:
            raise Skip("nothing to write")
        dates = file_dates(path, uids)
        block = []
        for key in TEMPLATE_ORDER:
            if key in values:
                block += render(key, values[key])
                written.append(key)
            elif key in dates:
                block.append("%s: %s" % (key, dates[key]))
            else:
                block.append("%s:%s" % (key, " []" if key in ("aliases", "referenced_by", "referenced_to") else ""))
        report = ["+ Properties block added (the note had none)"] \
            + ["+ %s: %s" % (k, as_text(values[k])) for k in written] + remarks
        return "---\n%s\n---\n%s" % ("\n".join(block), text), old_sha, report, written

    lines, spans = split_block(head.group(1))
    edits = []  # (first line, line after the last one, new lines)
    for key in FILLABLE:
        if key not in values:
            continue
        if key in spans:
            if not is_empty(lines, spans[key]):
                report.append("= %s kept: already filled" % key)
                continue
            edits.append((spans[key][0], spans[key][1], render(key, values[key])))
        else:
            later = [spans[k][0] for k in TEMPLATE_ORDER[TEMPLATE_ORDER.index(key) + 1:] if k in spans]
            at = min(later) if later else len(lines)
            edits.append((at, at, render(key, values[key])))
        written.append(key)
        report.append("+ %s: %s" % (key, as_text(values[key])))
    stale = [k for k in DATE_KEYS if k in spans and "<%" in "\n".join(lines[spans[k][0]:spans[k][1]])]
    if stale and written:
        dates = file_dates(path, uids)
        for key in stale:
            edits.append((spans[key][0], spans[key][1], ["%s: %s" % (key, dates[key])]))
        report.append("+ %s: filled from the dates of the file (the template was not expanded)" % ", ".join(stale))
    report += remarks
    if not written:
        raise Skip("nothing to write" + "".join("; " + line for line in report))
    # Apply from the bottom so line numbers stay valid. At the same line a replacement goes before
    # an insertion, and of two insertions the later key goes first: the template order is kept.
    for start, end, new in sorted(reversed(edits), key=lambda e: (e[0], e[1]), reverse=True):
        lines[start:end] = new
    new_text = text[:head.start(1)] + "\n".join(lines) + text[head.end(1):]
    return new_text, old_sha, report, written


# --- service files ------------------------------------------------------------

def refresh_descriptions(changed):
    """changed: {note: (old sha, new sha, description was written into the note)}."""
    if not os.path.exists(DESCRIPTIONS):
        return
    with open(DESCRIPTIONS, encoding="utf-8") as handle:
        lines = handle.read().split("\n")
    kept = []
    for line in lines:
        try:
            row = json.loads(line) if line.strip() else None
        except ValueError:
            row = None
        state = changed.get(NFC(row["note"])) if isinstance(row, dict) and "note" in row else None
        if state is None:
            kept.append(line)
        elif state[2]:
            continue                      # the note has its own description now
        else:
            if row.get("sha") == state[0]:
                row["sha"] = state[1]     # the text is the same, only Properties changed
            kept.append(json.dumps(row, ensure_ascii=False))
    write_atomic(DESCRIPTIONS, "\n".join(kept))


def write_atomic(path, text):
    temporary = os.path.join(os.path.dirname(path), "." + os.path.basename(path) + ".tmp")
    with open(temporary, "w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    os.replace(temporary, path)


def append_log(line):
    tail = ""
    if os.path.exists(LOG):
        with open(LOG, "rb") as handle:
            tail = "" if handle.read().endswith(b"\n") else "\n"
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write(tail + line + "\n")


# --- commands -----------------------------------------------------------------

def pending(days):
    limit = time.time() - days * 86400 if days else None
    for name, path in sorted(note_files().items(), key=lambda item: item[0].lower()):
        stat = os.stat(path)
        if limit and max(stat.st_mtime, getattr(stat, "st_birthtime", 0)) < limit:
            continue
        with open(path, "rb") as handle:
            raw = handle.read()
        text = raw.decode("utf-8", errors="replace")
        head = FM_RE.match(text)
        if head:
            lines, spans = split_block(head.group(1))
            empty = [k for k in FILLABLE if k not in spans or is_empty(lines, spans[k])]
            body = text[head.end():]
        else:
            empty, body = list(FILLABLE), text
        if head and "tags" not in empty and "type" not in empty:
            continue
        print(json.dumps({"note": name, "path": os.path.relpath(path, ROOT), "sha": sha12(raw),
                          "empty": empty, "no_properties": not head,
                          "template_not_expanded": bool(head and "<%" in head.group(1)),
                          "body_chars": len(body.strip())}, ensure_ascii=False))
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="write (without it, show only)")
    parser.add_argument("--new-tags", action="store_true", help="also write tags that are not in the base yet")
    parser.add_argument("--pending", action="store_true", help="print notes with empty tags or type")
    parser.add_argument("--days", type=int, default=0, help="with --pending: only notes created or changed in N days")
    args = parser.parse_args()
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # exit quietly under `| head`

    if args.pending:
        return pending(args.days)

    rows = load_proposals()
    if not rows:
        print("no proposals: %s is empty or missing. Ask the agent to fill the Properties of new notes."
              % os.path.relpath(PROPOSALS, ROOT))
        return 0

    notes = note_files()
    vocabulary = base_vocabulary(notes)
    changed, skipped, seen = {}, 0, set()
    for line, row, error in rows:
        if row is None:
            skipped += 1
            print("! a line of the proposals file is not readable (%s): %s" % (error, line[:80]))
            continue
        name = NFC(row["note"])
        print(name)
        try:
            if name in seen:
                raise Skip("a second proposal for the same note")
            seen.add(name)
            if name not in notes:
                raise Skip("there is no such note in notes/")
            new_text, old_sha, report, written = plan(row, notes[name], vocabulary, args.new_tags)
        except Skip as reason:
            skipped += 1
            print("  ! skipped: %s" % reason)
            continue
        for item in report:
            print("  " + item)
        if args.apply:
            # Written in place, not through a temporary file: the note keeps its creation date.
            with open(notes[name], "w", encoding="utf-8", newline="") as handle:
                handle.write(new_text)
            changed[name] = (old_sha, sha12(new_text.encode("utf-8")), "description" in written)
        else:
            changed[name] = None

    print("\nnotes to change: %d, skipped: %d" % (len(changed), skipped))
    if not args.apply:
        print("Nothing changed. To write: python3 scripts/fill_properties.py --apply")
        return 1 if skipped else 0

    # The queue is emptied: applied lines are done, skipped ones cannot be applied as they are.
    write_atomic(PROPOSALS, "")
    if skipped:
        print("Skipped proposals were removed from the queue; ask the agent to make them again.")
    if changed:
        refresh_descriptions(changed)
        names = sorted(changed, key=str.lower)
        shown = ", ".join("[[%s]]" % n for n in names[:10]) + (" and %d more" % (len(names) - 10) if len(names) > 10 else "")
        append_log("- %s properties: `scripts/fill_properties.py` run by me: empty Properties filled in %d notes from "
                   "the agent's proposals (%s); the text of the notes not changed."
                   % (datetime.date.today().isoformat(), len(names), shown))
        sys.stdout.flush()
        result = subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "build_index.py")])
        if result.returncode:
            print("! build_index.py finished with an error; run it again: python3 scripts/build_index.py")
        print("Done. To see the changes before a commit: git diff notes")
    return 1 if skipped else 0


if __name__ == "__main__":
    sys.exit(main())
