#!/usr/bin/env python3
"""Processes the cards I have reviewed in wiki/cards/.

    python3 scripts/cards_review.py            # run
    python3 scripts/cards_review.py --dry-run  # show what would be done, change nothing

After a source is processed, a card sits in wiki/cards/ with status: draft. I look at it and
change the status:
  * status: yes   - the script writes status: accepted into the card and moves it to notes/.
                    From then on it is my note.
  * status: no    - the script deletes the card and removes the link lines that point to it
                    from the other drafts.
  * status: draft - the card keeps waiting for review.

Only I set yes and no. The old words accepted and cancel still work. A status the script does
not know is reported, and the card keeps waiting. Cards created or changed by the agent during
an automatic run are reset to draft by inbox_run.sh, so only what I have seen myself gets into
notes/.

Every action is written to wiki/log.md. After this script the index has to be rebuilt
(scripts/build_index.py); inbox_run.sh does that itself.
"""
import argparse
import datetime
import os
import re
import sys
import unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FM_RE = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.S)
NFC = lambda s: unicodedata.normalize("NFC", s)
STATUS_RE = re.compile(r"^status:[ \t]*([^\s#]+)", re.M)
ACCEPT = {"yes", "accepted", "accept"}             # yes is the word I type; the rest are the old words
CANCEL = {"no", "cancel", "cancelled", "canceled"}
WAITING = {"draft", "outdated", ""}
STORED = "accepted"                                # what an accepted card keeps in notes/


def status_of(text):
    head = FM_RE.match(text)
    found = STATUS_RE.search(head.group(1)) if head else None
    return found.group(1).strip("\"'").lower() if found else ""


def with_stored_status(text):
    """The same text with the status line set to accepted; nothing else changes."""
    head = FM_RE.match(text)
    found = STATUS_RE.search(head.group(1)) if head else None
    if not found:
        return text
    start, end = head.start(1) + found.start(1), head.start(1) + found.end(1)
    return text[:start] + STORED + text[end:]


def source_of(text):
    found = re.search(r"sources/[\w.\-]+\.md", text)
    return found.group(0) if found else ""


def append_log(root, line):
    path = os.path.join(root, "wiki", "log.md")
    tail = ""
    if os.path.exists(path):
        with open(path, "rb") as handle:
            tail = "" if handle.read().endswith(b"\n") else "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(tail + line + "\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dry-run", action="store_true", help="change nothing, only show")
    parser.add_argument("--root", default=ROOT, help=argparse.SUPPRESS)  # for testing on a copy of the base
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    cards_dir, notes_dir = os.path.join(root, "wiki", "cards"), os.path.join(root, "notes")
    today = datetime.date.today().isoformat()

    cards = {}
    for folder, _, files in os.walk(cards_dir):
        for name in sorted(files):
            if name.endswith(".md") and not name.startswith("."):
                path = os.path.join(folder, name)
                with open(path, encoding="utf-8", errors="replace") as handle:
                    cards[path] = handle.read()
    note_names = set()
    for _, _, files in os.walk(notes_dir):
        note_names.update(NFC(f[:-3]).lower() for f in files if f.endswith(".md"))

    name_of = lambda path: NFC(os.path.basename(path)[:-3])
    to_accept, to_cancel, waiting, problems, unknown = [], [], 0, 0, 0
    for path, text in sorted(cards.items()):
        status = status_of(text)
        if status in ACCEPT:
            if name_of(path).lower() in note_names:
                problems += 1
                print("  ! %s: notes/ already has a note with this name, the card was not moved" % name_of(path))
            else:
                note_names.add(name_of(path).lower())
                to_accept.append(path)
        elif status in CANCEL:
            to_cancel.append(path)
        else:
            waiting += 1
            if status not in WAITING:
                unknown += 1
                print("  ? %s: status `%s` is not known, the card keeps waiting (write yes or no)"
                      % (name_of(path), status))
    removed = [name_of(path) for path in to_cancel]

    # Lines like "- [[Cancelled card]] - ..." in the other cards no longer lead anywhere.
    # Remove them before the move, so an accepted card arrives in notes/ without such links.
    for path, text in sorted(cards.items()):
        if not removed or path in to_cancel:
            continue
        lines = text.split("\n")
        kept = [line for line in lines
                if not any(re.match(r"\s*-\s*\[\[%s(\||\]\])" % re.escape(name), NFC(line)) for name in removed)]
        if len(kept) != len(lines):
            print("  ~ %s: link lines to cancelled cards removed: %d" % (name_of(path), len(lines) - len(kept)))
            if not args.dry_run:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(kept))
        left = [name for name in removed if "[[%s" % name in NFC("\n".join(kept))]
        if left:
            print("  ! %s: the text still links to a cancelled card: %s" % (name_of(path), ", ".join(left)))

    for path in to_cancel:
        print("  - cancelled: %s (deleting)" % name_of(path))
        if not args.dry_run:
            os.remove(path)
            source = source_of(cards[path])
            append_log(root, "- %s cancel: card \"%s\" cancelled by me and deleted%s."
                       % (today, name_of(path), " (source `%s`)" % source if source else ""))
    for path in to_accept:
        print("  + accepted: %s -> notes/" % name_of(path))
        if not args.dry_run:
            # Read the file again: link lines to cancelled cards may have been removed above.
            with open(path, encoding="utf-8", errors="replace") as handle:
                current = handle.read()
            stored = with_stored_status(current)
            if stored != current:
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(stored)
            os.replace(path, os.path.join(notes_dir, os.path.basename(path)))
            append_log(root, "- %s accept: card [[%s]] accepted by me and moved from `wiki/cards/` to `notes/`."
                       % (today, name_of(path)))
    accepted, cancelled = len(to_accept), len(to_cancel)

    print("cards: accepted %d, cancelled %d, waiting for review %d%s%s%s"
          % (accepted, cancelled, waiting, ", with errors %d" % problems if problems else "",
             ", with an unknown status %d" % unknown if unknown else "",
             " (dry-run, nothing changed)" if args.dry_run else ""))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
