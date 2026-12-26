#!/usr/bin/env python3
"""Health check of the base: lists what needs attention in notes/ and wiki/.

Reads notes and cards, never changes them. Writes only wiki/_meta/lint-report.md and one line
to wiki/log.md (when the report changed).

    python3 scripts/lint_base.py               # run the checks, write the report, print the summary
    python3 scripts/lint_base.py --check       # print the summary, write nothing
    python3 scripts/lint_base.py --list CHECK  # print every finding of one check, write nothing

The checks are mechanical: spelling of types and tags, links, empty notes, duplicates, Properties,
strings that look like secrets, the form of cards, service files. Everything found is a proposal.
What needs judgement (which near-duplicates are real, contradictions between a card and a note,
claims that went stale) is done by the agent on top of this report, see AGENTS.md.

Values that look like secrets are never printed: only the note, the line number and the kind.
Tag pairs that share a row in wiki/_meta/tag-synonyms.md are known and are not reported again.
A finding that was looked at and left as it is goes to wiki/_meta/lint-ignore.md (check, words,
reason) and is not reported again.
"""
import argparse
import base64
import collections
import datetime
import hashlib
import itertools
import json
import os
import re
import signal
import sys

from build_index import FM_RE, NFC, as_list, as_text, clean_tag, parse_frontmatter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
META = os.path.join(ROOT, "wiki", "_meta")
REPORT = os.path.join(META, "lint-report.md")
SYNONYMS = os.path.join(META, "tag-synonyms.md")
TOPICS = os.path.join(META, "topics.md")
IGNORE = os.path.join(META, "lint-ignore.md")
WORDS = "/usr/share/dict/words"  # English word list of macOS; without it more word pairs are reported
DESCRIPTIONS = os.path.join(META, "note-descriptions.jsonl")
PROPOSALS = os.path.join(META, "properties-proposals.jsonl")
LOG = os.path.join(ROOT, "wiki", "log.md")

SKIP_DIRS = {".git", ".obsidian", ".smart-env", ".trash", ".claude", "__pycache__"}
WIKI_SKIP_DIRS = {"index", "_meta"}
REPORT_LIMIT = 30        # findings shown per check in the report; --list prints all of them
EMPTY_BODY_CHARS = 50    # a note with less text than this counts as empty
DUPLICATE_BODY_CHARS = 80
DRAFT_DAYS = 14          # a draft card older than this is waiting too long
RARE_KEY_NOTES = 2       # a Properties key used in this many notes or fewer may be a typo
TAG_MIN_COUNT = 3        # a type is compared with tags used at least this many times
KNOWN_KEYS = {"description", "aliases", "tags", "type", "source_url", "referenced_by", "referenced_to",
              "created", "modified", "uid", "topic", "kind", "evidence", "status", "source_date"}
CARD_REQUIRED = ["description", "tags", "type", "topic", "kind", "evidence", "status", "created"]
CARD_VALUES = {"kind": {"tactic", "case", "concept", "reference"},
               "evidence": {"data", "case", "opinion"},
               # yes and no are the words I type; accepted and cancel are the old ones and still work
               "status": {"draft", "yes", "no", "accepted", "cancel", "outdated"}}
CLOSEST_RE = re.compile(r"\*\*(?:Ближайшая запись|Closest record):\*\*")

LINK_RE = re.compile(r"\[\[([^\[\]\n]+?)\]\]")
FENCE_RE = re.compile(r"^(```|~~~).*?^\1[^\n]*$", re.S | re.M)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
PLACEHOLDER_RE = re.compile(r"^[<{$%\[]|^[xX*.]+$|example|changeme|your[_-]|placeholder|redacted|password|secret", re.I)
SECRET_RULES = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), None),
    ("AWS access key id", re.compile(r"\b((?:AKIA|ASIA)[0-9A-Z]{16})\b"), 1),
    ("GitHub token", re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{40,})"), 1),
    ("GitLab token", re.compile(r"\b(gl(?:pat|rt|dt)-[A-Za-z0-9_\-]{20,})"), 1),
    ("Slack token", re.compile(r"\b(xox[abprs]-[A-Za-z0-9-]{10,})"), 1),
    ("Slack webhook", re.compile(r"hooks\.slack\.com/services/(T[A-Za-z0-9]+/[^\s\"'<>]+)"), 1),
    ("API key (sk-...)", re.compile(r"\b(sk-[A-Za-z0-9_\-]{20,})"), 1),
    ("Telegram bot token", re.compile(r"\b(\d{8,10}:[A-Za-z0-9_-]{35})\b"), 1),
    ("JWT", re.compile(r"\b(eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,})"), 1),
    ("bcrypt hash", re.compile(r"(\$2[aby]\$\d{2}\$[./A-Za-z0-9]{53})"), 1),
    ("password in a URL", re.compile(r"://[^:/\s\"'@<>$]+:([^@\s\"'/]{6,})@"), 1),
]
WEAK_SECRET_RE = re.compile(
    r"(?i)\b(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)\b[\"']?\s*[:=]\s*[\"']?([^\s\"',;)]{8,})")


def norm(word):
    return re.sub(r"[\s\-]+", "_", NFC(word).strip().lower())


def one_edit(a, b):
    """True when a and b differ by one insert, delete, replace or swap of two neighbours."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or (len(diff) == 2 and diff[1] == diff[0] + 1
                                  and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]])
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1:] == short for i in range(len(long_)))


def dictionary():
    if not os.path.exists(WORDS):
        return None
    with open(WORDS, encoding="utf-8", errors="replace") as handle:
        return {line.strip().lower() for line in handle}


def is_word(word, real_words):
    """The word list has no plurals and no -ing forms, so their stems are checked too."""
    stems = [word]
    if word.endswith("s"):
        stems.append(word[:-1])
    if word.endswith("ing"):
        stems += [word[:-3], word[:-3] + "e"]
    return any(stem in real_words for stem in stems)


def near_pairs(words, min_len, real_words=None):
    """Pairs of words one edit apart, found through shared one-letter deletions.

    Two dictionary words (banks and tanks) are different words, not a typo, and are skipped.
    """
    buckets = collections.defaultdict(set)
    for word in words:
        if len(word) < min_len:
            continue
        buckets[word].add(word)
        for i in range(len(word)):
            buckets[word[:i] + word[i + 1:]].add(word)
    pairs = set()
    for group in buckets.values():
        for a, b in itertools.combinations(sorted(group), 2):
            if not one_edit(a, b) or re.sub(r"\d+", "#", a) == re.sub(r"\d+", "#", b):
                continue
            if real_words and is_word(a, real_words) and is_word(b, real_words):
                continue
            pairs.add((a, b))
    return sorted(pairs)


def load(zone):
    entries, base = [], os.path.join(ROOT, zone)
    for folder, dirs, files in os.walk(base):
        dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        if zone == "wiki" and folder == base:
            dirs[:] = [d for d in dirs if d not in WIKI_SKIP_DIRS]
        for name in sorted(files):
            if not name.endswith(".md") or name.startswith(".") or (zone == "wiki" and folder == base):
                continue
            path = os.path.join(folder, name)
            with open(path, "rb") as handle:
                raw = handle.read()
            text = raw.decode("utf-8", errors="replace")
            props, body = parse_frontmatter(text)
            head = FM_RE.match(text)
            entries.append({"zone": zone, "name": NFC(name[:-3]), "path": os.path.relpath(path, ROOT),
                            "text": text, "props": props, "body": body, "head": head.group(1) if head else None,
                            "sha": hashlib.sha1(raw).hexdigest()[:12],
                            "type": as_text(props.get("type")).strip(),
                            "tags": [clean_tag(t) for t in as_list(props.get("tags")) if clean_tag(t)]})
    return entries


def vault_files():
    """Lower-case names every [[link]] may point to: notes without .md, other files with the extension."""
    known = set()
    for folder, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            name = NFC(name).lower()
            known.add(name)
            if name.endswith(".md"):
                known.add(name[:-3])
    return known


def links_of(entry):
    """Targets of [[links]] outside code: (target name in lower case, as written)."""
    text = INLINE_CODE_RE.sub("", FENCE_RE.sub("", entry["text"]))
    result = []
    for match in LINK_RE.finditer(text):
        target = re.split(r"[|#^]", match.group(1))[0].strip()
        if not target or target != target.strip() or match.group(1).startswith(" "):
            continue
        result.append((NFC(os.path.basename(target)).lower(), target))
    return result


def synonym_rows():
    rows = []
    if os.path.exists(SYNONYMS):
        with open(SYNONYMS, encoding="utf-8") as handle:
            for line in handle:
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) >= 3 and cells[0] not in ("Group", "") and not set(cells[0]) <= set("-: "):
                    rows.append({norm(cells[0])} | {norm(t) for t in cells[1].split(",") if t.strip()})
    return rows


def ignore_rows():
    """Word groups already looked at and left as they are: {check: [set of words]}.

    wiki/_meta/lint-ignore.md is a table: check, words separated by commas, the reason.
    """
    rows = collections.defaultdict(list)
    if os.path.exists(IGNORE):
        with open(IGNORE, encoding="utf-8") as handle:
            for line in handle:
                cells = [c.strip().strip("`") for c in line.strip().strip("|").split("|")]
                if len(cells) >= 2 and re.match(r"^[a-z_]+$", cells[0]):
                    rows[cells[0]].append({norm(w.strip().strip("`")) for w in cells[1].split(",") if w.strip()})
    return rows


def ignored(line, rows):
    """A finding is hidden when every word it names in backticks is in one row of the ignore table."""
    words = {norm(w) for w in re.findall(r"`([^`]+)`", line)}
    return bool(words) and any(words <= row for row in rows)


def topics_by_type():
    result, current = collections.defaultdict(set), None
    if os.path.exists(TOPICS):
        with open(TOPICS, encoding="utf-8") as handle:
            for line in handle:
                head = re.match(r"^##\s+type:\s*(.+?)\s*$", line)
                if head:
                    current = head.group(1)
                row = re.match(r"^\|\s*`([^`]+)`\s*\|", line)
                if row and current:
                    result[current].add(row.group(1))
    return result


def name_of(entry):
    return "[[%s]]" % entry["name"] if entry["zone"] == "notes" else "[[%s]] (wiki)" % entry["name"]


# --- checks: each returns a list of finding lines ------------------------------

def check_type_variants(ctx):
    found = []
    types = collections.Counter(e["type"] for e in ctx["all"] if e["type"])
    label = lambda t: "`%s` (%d)" % (t, types[t])
    by_norm = collections.defaultdict(list)
    for name in types:
        by_norm[norm(name)].append(name)
    for names in by_norm.values():
        if len(names) > 1:
            found.append("same word, different spelling: " + ", ".join(label(t) for t in sorted(names)))
    flagged = set()
    for a, b in near_pairs(by_norm, 4, ctx["words"]):
        flagged |= {a, b}
        found.append("one letter apart: %s and %s" % (", ".join(map(label, by_norm[a])), ", ".join(map(label, by_norm[b]))))
    tags = collections.Counter(norm(t) for e in ctx["all"] for t in e["tags"])
    for a, b in near_pairs(set(by_norm) | {t for t, n in tags.items() if n >= TAG_MIN_COUNT}, 5, ctx["words"]):
        for kind, tag in ((a, b), (b, a)):
            if kind + "s" != tag and tag + "s" != kind and kind in by_norm and kind not in tags and kind not in flagged and tag not in by_norm and tags[tag] >= TAG_MIN_COUNT:
                found.append("looks like a misspelling of the tag `%s` (%d): %s" % (tag, tags[tag], ", ".join(map(label, by_norm[kind]))))
    for row in ctx["synonyms"]:
        names = sorted(t for n in row if n in by_norm for t in by_norm[n])
        if len(names) > 1:
            found.append("one row in tag-synonyms.md, may be one topic or just related: " + ", ".join(map(label, names)))
    for name in sorted(types):
        if re.search(r"[^\x00-\x7F]", name):
            found.append("not in English: %s" % label(name))
        if re.search(r"[\s,]", name):
            found.append("several words or values in one type: %s" % label(name))
    return found


def check_tag_variants(ctx):
    found = []
    tags = collections.Counter(t for e in ctx["all"] for t in e["tags"])
    label = lambda t: "`%s` (%d)" % (t, tags[t])
    known = lambda a, b: any(a in row and b in row for row in ctx["synonyms"])
    by_norm = collections.defaultdict(list)
    for name in tags:
        by_norm[norm(name)].append(name)
    in_table = set().union(*ctx["synonyms"]) if ctx["synonyms"] else set()
    for key, names in sorted(by_norm.items()):
        if len(names) > 1 and key not in in_table:
            found.append("same word, different spelling: " + ", ".join(label(t) for t in sorted(names)))
    for a, b in near_pairs(by_norm, 5, ctx["words"]):
        if known(a, b):
            continue
        kind = "singular and plural" if a + "s" == b or b + "s" == a else "one letter apart"
        found.append("%s: %s and %s" % (kind, ", ".join(map(label, by_norm[a])), ", ".join(map(label, by_norm[b]))))
    return found


def check_tags_not_english(ctx):
    tags = collections.Counter(t for e in ctx["all"] for t in e["tags"])
    in_table = set().union(*ctx["synonyms"]) if ctx["synonyms"] else set()
    rest = [t for t in tags if re.search(r"[^\x00-\x7F]", t) and norm(t) not in in_table]
    return ["`%s` (%d)" % (t, tags[t]) for t in sorted(rest, key=lambda t: (-tags[t], t.lower()))]


def check_broken_links(ctx):
    found = []
    for entry in ctx["all"]:
        missing = collections.Counter(written for target, written in ctx["links"][entry["path"]] if target not in ctx["files"])
        for written, count in sorted(missing.items()):
            found.append("%s -> `[[%s]]`%s" % (name_of(entry), written, " x%d" % count if count > 1 else ""))
    return found


def check_no_links(ctx):
    note_names = {e["name"].lower() for e in ctx["notes"]}
    incoming = collections.Counter()
    outgoing = {}
    for entry in ctx["all"]:
        targets = {t for t, _ in ctx["links"][entry["path"]] if t in note_names and t != entry["name"].lower()}
        outgoing[entry["path"]] = targets
        incoming.update(targets)
    found = []
    for entry in ctx["notes"]:
        if not outgoing[entry["path"]] and not incoming[entry["name"].lower()]:
            found.append("%s · type: %s" % (name_of(entry), entry["type"] or "empty"))
    ctx["no_incoming"] = sum(1 for e in ctx["notes"] if not incoming[e["name"].lower()])
    by_type = collections.Counter(line.rsplit("type: ", 1)[1] for line in found)
    ctx["no_links_by_type"] = ", ".join("%s %d" % item for item in by_type.most_common(12))
    return found


def check_empty_notes(ctx):
    return ["%s · %d chars of text · type: %s" % (name_of(e), len(e["body"].strip()), e["type"] or "empty")
            for e in ctx["notes"]
            if len(e["body"].strip()) < EMPTY_BODY_CHARS and "```query" not in e["body"] and "![[" not in e["body"]]


def check_duplicates(ctx):
    found = []
    by_key = collections.defaultdict(list)
    for entry in ctx["all"]:
        by_key[re.sub(r"[\W_]+", "", entry["name"].lower())].append(entry)
    for key, group in sorted(by_key.items()):
        if key and len(group) > 1:
            found.append("names differ only in case or punctuation: " + ", ".join(name_of(e) for e in group))
    by_body = collections.defaultdict(list)
    for entry in ctx["all"]:
        body = re.sub(r"\s+", " ", entry["body"]).strip()
        if len(body) >= DUPLICATE_BODY_CHARS:
            by_body[hashlib.sha1(body.encode("utf-8")).hexdigest()].append(entry)
    for group in by_body.values():
        if len(group) > 1:
            found.append("the same text: " + ", ".join(name_of(e) for e in group))
    by_uid = collections.defaultdict(list)
    for entry in ctx["all"]:
        uid = as_text(entry["props"].get("uid")).strip()
        if uid and "<%" not in uid:
            by_uid[uid].append(entry)
    for uid, group in sorted(by_uid.items()):
        if len(group) > 1:
            found.append("the same uid %s: %s" % (uid, ", ".join(name_of(e) for e in group)))
    return found


def check_properties(ctx):
    found = []
    counts = collections.Counter()
    keys = collections.defaultdict(list)
    for entry in ctx["notes"]:
        if entry["head"] is None:
            counts["no Properties block"] += 1
            continue
        if "<%" in entry["head"]:
            counts["Templater lines not expanded"] += 1
        if not entry["type"]:
            counts["empty type"] += 1
        if not entry["tags"]:
            counts["empty tags"] += 1
        for key in entry["props"]:
            keys[key].append(entry)
    for label, count in counts.most_common():
        found.append("%s: %d notes (filled by `scripts/fill_properties.py` from the agent's proposals)" % (label, count))
    for key, group in sorted(keys.items()):
        if len(group) <= RARE_KEY_NOTES and key not in KNOWN_KEYS:
            found.append("rare key `%s`, may be a typo: %s" % (key, ", ".join(name_of(e) for e in group)))
    return found


def tutorial_value(value):
    """A base64 value that decodes to a placeholder word is an example from a tutorial."""
    try:
        decoded = base64.b64decode(value, validate=True).decode("ascii")
    except (ValueError, UnicodeDecodeError):
        return False
    return bool(PLACEHOLDER_RE.search(decoded)) or decoded.lower() in {"admin", "root", "user", "test"}


def check_secrets(ctx):
    found = []
    for entry in ctx["all"]:
        for number, line in enumerate(entry["text"].split("\n"), 1):
            kinds = []
            for kind, regex, group in SECRET_RULES:
                match = regex.search(line)
                if match and not (group and PLACEHOLDER_RE.search(match.group(group))):
                    kinds.append(kind)
            if not kinds:
                match = WEAK_SECRET_RE.search(line)
                if match:
                    value = match.group(1)
                    mixed = re.search(r"[A-Za-z]", value) and re.search(r"\d", value)
                    if mixed and not PLACEHOLDER_RE.search(value) and not tutorial_value(value) and not re.search(r"[/\\(){}\[\]]|\.\w+$", value):
                        kinds.append("value after a password or token keyword (weak sign)")
            for kind in kinds:
                found.append("%s line %d: %s" % (name_of(entry), number, kind))
    return found


def check_cards(ctx):
    found = []
    base_tags = {t for e in ctx["notes"] for t in e["tags"]}
    today = datetime.date.today()
    for entry in ctx["wiki"]:
        if not entry["path"].startswith(os.path.join("wiki", "cards")):
            continue
        props, problems = entry["props"], []
        missing = [k for k in CARD_REQUIRED if not as_text(props.get(k)).strip()]
        if missing:
            problems.append("empty fields: " + ", ".join(missing))
        for key, allowed in CARD_VALUES.items():
            value = as_text(props.get(key)).strip()
            if value and value not in allowed:
                problems.append("%s: `%s` is not one of %s" % (key, value, "/".join(sorted(allowed))))
        topic = as_text(props.get("topic")).strip()
        if topic and topic not in ctx["topics"].get(entry["type"], set()):
            problems.append("topic `%s` is not in topics.md for type %s" % (topic, entry["type"] or "empty"))
        new_tags = [t for t in entry["tags"] if t not in base_tags]
        if new_tags:
            problems.append("tags that no note has: " + ", ".join(new_tags))
        if not CLOSEST_RE.search(entry["body"]):
            problems.append("no closest-record line")
        created = re.match(r"(\d{4})-(\d{2})-(\d{2})", as_text(props.get("created")))
        if as_text(props.get("status")).strip() == "draft" and created:
            age = (today - datetime.date(*map(int, created.groups()))).days
            if age > DRAFT_DAYS:
                problems.append("draft for %d days, waits for my review" % age)
        found += ["%s: %s" % (name_of(entry), p) for p in problems]
    return found


def check_service_files(ctx):
    found = []
    described, shas = set(), {}
    if os.path.exists(DESCRIPTIONS):
        with open(DESCRIPTIONS, encoding="utf-8") as handle:
            for line in handle:
                try:
                    row = json.loads(line)
                    described.add(NFC(row["note"]))
                    shas[NFC(row["note"])] = row.get("sha", "")
                except (ValueError, KeyError):
                    continue
    names = {e["name"] for e in ctx["notes"]}
    for name in sorted(described - names):
        found.append("note-descriptions.jsonl has a description for a note that does not exist: `%s`" % name)
    for entry in ctx["notes"]:
        if as_text(entry["props"].get("description")).strip():
            continue
        if entry["name"] not in described:
            found.append("no description in the index: %s" % name_of(entry))
        elif shas[entry["name"]] != entry["sha"]:
            found.append("the note changed after its description was written: %s" % name_of(entry))
    if os.path.exists(PROPOSALS):
        with open(PROPOSALS, encoding="utf-8") as handle:
            waiting = sum(1 for line in handle if line.strip())
        if waiting:
            found.append("properties-proposals.jsonl: %d proposals wait for `scripts/fill_properties.py --apply`" % waiting)
    return found


CHECKS = [
    ("type_variants", "Types that look like one topic", check_type_variants,
     "One topic under two names splits the index. I decide which name stays; the agent prepares a fix script."),
    ("tag_variants", "Tags that look like one tag", check_tag_variants,
     "Tags are not renamed. The agent adds a row to tag-synonyms.md so that search covers both spellings."),
    ("tags_not_english", "Tags not in English with no row in tag-synonyms.md", check_tags_not_english,
     "Normal for my own words. The agent adds a row when the base also has the English tag, so that search finds both."),
    ("broken_links", "Links to notes that do not exist", check_broken_links,
     "The note was renamed or never written. Fix the link or create the note."),
    ("no_links", "Notes with no links in or out", check_no_links,
     "Found only by type, tags and text. The agent can propose links when I ask."),
    ("empty_notes", "Notes with almost no text", check_empty_notes,
     "Fill in or delete. The agent does not describe such notes."),
    ("duplicates", "Possible duplicates", check_duplicates,
     "Compare and merge by hand, or ask the agent for a merge proposal."),
    ("properties", "Properties of my notes", check_properties,
     "Empty fields: ask the agent to fill them. Rare keys: check the spelling."),
    ("secrets", "Lines that look like secrets", check_secrets,
     "Check each line. A real secret is replaced with a placeholder and reissued."),
    ("cards", "Cards in wiki/cards", check_cards,
     "The agent fixes its drafts. Old drafts wait for my yes or no."),
    ("service_files", "Service files in wiki/_meta", check_service_files,
     "The agent refreshes descriptions; proposals wait for my run of the script."),
]


def render(ctx, results):
    lines = ["# Base check", "",
             "> Built by `scripts/lint_base.py`. Do not edit by hand: the file is overwritten on the next run.",
             "> Everything here is a proposal. Notes are changed only by me.", "",
             "Notes: %d, wiki entries: %d. Notes that nothing links to: %d." % (len(ctx["notes"]), len(ctx["wiki"]), ctx["no_incoming"]), "",
             "| Check | Found | What to do |", "|---|---|---|"]
    for key, title, _, advice in CHECKS:
        lines.append("| `%s` %s | %d | %s |" % (key, title, len(results[key]), advice))
    for key, title, _, _ in CHECKS:
        found = results[key]
        if not found:
            continue
        lines += ["", "## %s: %s (%d)" % (key, title, len(found)), ""]
        if key == "no_links":
            lines += ["By type: %s." % ctx["no_links_by_type"], ""]
        lines += ["- " + line for line in found[:REPORT_LIMIT]]
        if len(found) > REPORT_LIMIT:
            lines += ["", "Shown %d of %d. All of them: `python3 scripts/lint_base.py --list %s`" % (REPORT_LIMIT, len(found), key)]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", action="store_true", help="print the summary, write nothing")
    parser.add_argument("--list", metavar="CHECK", choices=[c[0] for c in CHECKS], help="print every finding of one check")
    args = parser.parse_args()
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # exit quietly under `| head`

    notes, wiki = load("notes"), load("wiki")
    ctx = {"notes": notes, "wiki": wiki, "all": notes + wiki, "files": vault_files(),
           "synonyms": synonym_rows(), "topics": topics_by_type(), "words": dictionary(), "no_incoming": 0, "no_links_by_type": ""}
    ctx["links"] = {e["path"]: links_of(e) for e in ctx["all"]}
    skip = ignore_rows()
    results = {key: [line for line in check(ctx) if not ignored(line, skip.get(key, []))] for key, _, check, _ in CHECKS}

    if args.list:
        print("\n".join(results[args.list]))
        return 0

    print("notes: %d, wiki entries: %d" % (len(notes), len(wiki)))
    for key, title, _, _ in CHECKS:
        print("%5d  %-17s %s" % (len(results[key]), key, title))
    if args.check:
        return 0

    report = render(ctx, results)
    old = open(REPORT, encoding="utf-8").read() if os.path.exists(REPORT) else None
    if old == report:
        print("report unchanged: %s" % os.path.relpath(REPORT, ROOT))
        return 0
    with open(REPORT, "w", encoding="utf-8") as handle:
        handle.write(report)
    counts = ", ".join("%s %d" % (key, len(results[key])) for key, _, _, _ in CHECKS)
    tail = ""
    if os.path.exists(LOG):
        with open(LOG, "rb") as handle:
            tail = "" if handle.read().endswith(b"\n") else "\n"
    with open(LOG, "a", encoding="utf-8") as handle:
        handle.write("%s- %s lint: `scripts/lint_base.py` wrote `wiki/_meta/lint-report.md`: %s.\n"
                     % (tail, datetime.date.today().isoformat(), counts))
    print("report written: %s" % os.path.relpath(REPORT, ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
