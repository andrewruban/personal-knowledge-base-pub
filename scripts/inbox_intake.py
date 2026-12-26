#!/usr/bin/env python3
"""Moves materials from _inbox/ to sources/ (read) or _failed/ (not read, with the reason).

    python3 scripts/inbox_intake.py             # process _inbox/
    python3 scripts/inbox_intake.py --dry-run   # show what would be done, change nothing
    python3 scripts/inbox_intake.py --no-fetch  # do not download links, leave them in _inbox/
    python3 scripts/inbox_intake.py --pending   # sources that have no entry in wiki/log.md yet

What can go into _inbox/ (the root of the folder only):
  * .md / .txt with text. If the first line is a link, it becomes source_url and the rest is
    the text. Web clipper properties (source, url, title, published) are read too.
  * .md / .txt with links only (one per line), and also .url and .webloc:
    the page is downloaded and its text is taken.
  * .html / .htm: the text is taken from the file.
Everything else (pdf, docx, images) goes to _failed/ with the reason.

A source in sources/ gets the name `yyyy_mm_dd_title.md` (lowercase Latin letters and digits
only, words joined with `_`; Cyrillic is transliterated) and the properties source_url,
source_title, source_date, added, origin, sha256. The file is not changed after it is written.
Reasons for rejection pile up in _failed/_reasons.md. Every operation is written to wiki/log.md.

The log entry after a source is processed (--pending works from it):
    - YYYY-MM-DD cards: sources/<file> → [[Card 1]], [[Card 2]]
    - YYYY-MM-DD skip: sources/<file>: reason
When run through inbox_run.sh the script writes this line itself, from which cards appeared,
not the agent. When a source is processed in the chat the agent writes it.

Standard library only. Telegram and video are not processed: such links go to _failed/.
"""
import argparse
import datetime
import hashlib
import html
import html.parser
import json
import os
import plistlib
import re
import sys
import unicodedata
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEXT_EXT = {".md", ".txt", ".markdown"}
HTML_EXT = {".html", ".htm"}
LINK_EXT = {".url", ".webloc"}
MIN_TEXT_CHARS = 400            # less means the page is empty, behind a login or rendered by scripts
MAX_BYTES = 5 * 1024 * 1024
TIMEOUT = 20
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Safari/605.1.15"
UNSUPPORTED_HOSTS = {
    "t.me": "Telegram is not processed: put the text of the post into _inbox/",
    "telegram.me": "Telegram is not processed: put the text of the post into _inbox/",
    "youtube.com": "video: a transcript is needed, put it into _inbox/ as text",
    "youtu.be": "video: a transcript is needed, put it into _inbox/ as text",
}
URL_RE = re.compile(r"https?://[^\s<>\"')\]]+")
URL_LINE_RE = re.compile(r"^\s*(?:[-*]\s*)?(?:\[[^\]]*\]\()?<?(https?://[^\s<>\"')\]]+)>?\)?\s*$")
FM_RE = re.compile(r"^---[ \t]*\n(.*?)\n---[ \t]*(?:\n|$)", re.S)
NFC = lambda s: unicodedata.normalize("NFC", s)


class Failure(Exception):
    """The material was not read; the exception text is the reason for _failed/."""


# --- text extraction from HTML -------------------------------------------------

class TextExtractor(html.parser.HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "nav", "header", "footer", "aside", "form",
            "button", "iframe", "template", "select", "figure"}
    BLOCK = {"p", "div", "section", "article", "main", "br", "tr", "table", "ul", "ol",
             "blockquote", "pre", "hr", "dd", "dt"}
    VOID = {"br", "hr", "img", "meta", "link", "input", "source", "wbr", "area", "base", "col", "embed", "track"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.main_parts = [], []
        self.skip = self.main = 0
        self.in_title = False
        self.title, self.meta = "", {}

    def emit(self, text):
        self.parts.append(text)
        if self.main:
            self.main_parts.append(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "meta":
            key = (attrs.get("property") or attrs.get("name") or "").lower()
            if key and attrs.get("content"):
                self.meta.setdefault(key, attrs["content"].strip())
            return
        if tag == "title":
            self.in_title = True
        if tag in self.VOID and tag != "br":
            return
        if tag in self.SKIP:
            self.skip += 1
        if self.skip:
            return
        if tag in ("article", "main"):
            self.main += 1
        if re.fullmatch(r"h[1-6]", tag):
            self.emit("\n\n" + "#" * int(tag[1]) + " ")
        elif tag == "li":
            self.emit("\n- ")
        elif tag in self.BLOCK:
            self.emit("\n\n" if tag != "br" else "\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self.in_title = False
        if tag in self.SKIP:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag in self.BLOCK or re.fullmatch(r"h[1-6]", tag):
            self.emit("\n\n")
        if tag in ("article", "main"):
            self.main = max(0, self.main - 1)

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        elif not self.skip:
            self.emit(data)


def tidy(text):
    text = NFC(text).replace("\r\n", "\n").replace("\r", "\n").replace("\u00a0", " ")
    text = re.sub(r"!\[[^\]]*\]\(data:[^)\s]*\)", "", text)   # embedded images: no text in them, only bulk
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.split("\n")]
    text = "\n".join(lines)
    text = re.sub(r"\n(#{1,6}|-)\n+", r"\n\1 ", text)      # a heading or list item torn away from its text
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def html_to_text(markup):
    parser = TextExtractor()
    parser.feed(markup)
    parser.close()
    whole, main = tidy("".join(parser.parts)), tidy("".join(parser.main_parts))
    text = main if len(main) >= MIN_TEXT_CHARS else whole
    title = tidy(parser.meta.get("og:title") or parser.title).replace("\n", " ")
    date = parser.meta.get("article:published_time") or parser.meta.get("date") or ""
    return text, title, date[:10]


# --- reading materials ---------------------------------------------------------

def decode(raw, declared=None):
    for encoding in (declared, "utf-8", "cp1251"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", errors="replace")


def fetch(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    host = host[4:] if host.startswith("www.") else host
    for blocked, reason in UNSUPPORTED_HOSTS.items():
        if host == blocked or host.endswith("." + blocked):
            raise Failure(reason)
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ru,en;q=0.8"})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            content_type = response.headers.get_content_type()
            charset = response.headers.get_content_charset()
            raw = response.read(MAX_BYTES + 1)
    except urllib.error.HTTPError as error:
        hint = ""
        if error.code in (401, 403, 429):
            hint = ": the site blocks automatic download; save the page from the browser as .html " \
                   "or put the text into _inbox/ (the link on the first line)"
        raise Failure("the site answered %d %s%s" % (error.code, error.reason, hint))
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise Failure("download failed: %s" % getattr(error, "reason", error))
    if len(raw) > MAX_BYTES:
        raise Failure("the page is larger than %d MB" % (MAX_BYTES // 1024 // 1024))
    if content_type == "text/plain":
        return tidy(decode(raw, charset)), "", ""
    if content_type not in ("text/html", "application/xhtml+xml"):
        raise Failure("the link leads not to a page but to %s" % content_type)
    markup = decode(raw, charset)
    if not charset:
        declared = re.search(r"<meta[^>]+charset=[\"']?([\w-]+)", markup[:4000], re.I)
        if declared and declared.group(1).lower() not in ("utf-8", "utf8"):
            markup = decode(raw, declared.group(1))
    return html_to_text(markup)


def clipper_properties(text):
    """Properties from web clipper frontmatter: returns (text without frontmatter, url, title, date)."""
    match = FM_RE.match(text)
    if not match:
        return text, "", "", ""
    props = {}
    for line in match.group(1).split("\n"):
        pair = re.match(r"^([A-Za-z_]+):[ \t]*(.+)$", line)
        if pair:
            props[pair.group(1).lower()] = pair.group(2).strip().strip("\"'")
    url = next((props[k] for k in ("source_url", "url", "source") if URL_RE.fullmatch(props.get(k, ""))), "")
    date = props.get("source_date") or props.get("published") or ""
    return text[match.end():], url, props.get("title", ""), date[:10]


def read_item(path, allow_fetch):
    """Returns the list of materials in a file: (url, title, date, text | Failure | None).

    None instead of text means "the link was not downloaded" (--no-fetch).
    """
    name = os.path.basename(path)
    stem, ext = os.path.splitext(name)
    ext = ext.lower()
    with open(path, "rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        return [("", stem, "", Failure("the file is larger than %d MB" % (MAX_BYTES // 1024 // 1024)))]
    urls = None
    if ext == ".webloc":
        try:
            urls = [plistlib.loads(raw)["URL"]]
        except Exception:
            return [("", stem, "", Failure("could not read the .webloc"))]
    elif ext == ".url":
        found = re.search(r"^URL=(\S+)", decode(raw), re.M)
        if not found:
            return [("", stem, "", Failure("the .url has no URL= line"))]
        urls = [found.group(1)]
    elif ext in HTML_EXT:
        markup = decode(raw)
        text, title, date = html_to_text(markup)
        # The address of a page saved from the browser: <link rel="canonical"> or og:url.
        address = re.search(r"<link[^>]+rel=[\"']canonical[\"'][^>]*href=[\"'](https?://[^\"']+)", markup, re.I) \
            or re.search(r"<meta[^>]+property=[\"']og:url[\"'][^>]*content=[\"'](https?://[^\"']+)", markup, re.I)
        return [(html.unescape(address.group(1)) if address else "", title or stem, date, text)]
    elif ext in TEXT_EXT:
        if b"\x00" in raw:
            return [("", stem, "", Failure("the file is not text"))]
        text, url, title, date = clipper_properties(decode(raw))
        lines = [line for line in text.strip().split("\n") if line.strip()]
        if lines and all(URL_LINE_RE.match(line) for line in lines):
            urls = [URL_LINE_RE.match(line).group(1) for line in lines]
        else:
            if lines and URL_LINE_RE.match(lines[0]) and not url:
                url = URL_LINE_RE.match(lines[0]).group(1)
                text = text.strip().split("\n", 1)[1] if "\n" in text.strip() else ""
            return [(url, title or stem, date, tidy(text))]
    else:
        return [("", stem, "", Failure("format %s is not supported" % (ext or "without an extension")))]

    items = []
    for url in dict.fromkeys(urls):
        if not allow_fetch:
            items.append((url, "", "", None))
            continue
        try:
            text, title, date = fetch(url)
            items.append((url, title or stem, date, text))
        except Failure as failure:
            items.append((url, stem, "", failure))
    return items


# --- writing ---------------------------------------------------------------------

TRANSLIT = dict(zip(
    "абвгдеёжзийклмнопрстуфхцчшщъыьэюяіїєґ",
    ["a", "b", "v", "g", "d", "e", "e", "zh", "z", "i", "y", "k", "l", "m", "n", "o", "p", "r", "s", "t", "u", "f",
     "h", "ts", "ch", "sh", "sch", "", "y", "", "e", "yu", "ya", "i", "yi", "ye", "g"]))


def slugify(title):
    """File name: lowercase Latin letters and digits only, words joined with `_`."""
    text = "".join(TRANSLIT.get(char, char) for char in NFC(title).lower())
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    slug = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return slug[:80].rstrip("_") or "material"


def existing_sources(root):
    """Sources already accepted: ({sha256 or source_url: file name}, {file name: text length})."""
    known, sizes = {}, {}
    folder = os.path.join(root, "sources")
    for name in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if not name.endswith(".md"):
            continue
        with open(os.path.join(folder, name), encoding="utf-8", errors="replace") as handle:
            content = handle.read()
        head = FM_RE.match(content)
        sizes[name] = len(content) - (head.end() if head else 0)
        for key, value in re.findall(r"^(sha256|source_url):[ \t]*(\S+)", head.group(1) if head else "", re.M):
            known[value] = name
    return known, sizes


def taken_names(root):
    names = set()
    for zone in ("notes", "wiki", "sources"):
        for _, _, files in os.walk(os.path.join(root, zone)):
            names.update(NFC(f[:-3]).lower() for f in files if f.endswith(".md"))
    return names


def free_name(base, taken):
    name, counter = base, 2
    while NFC(name).lower() in taken:
        name, counter = "%s_%d" % (base, counter), counter + 1
    taken.add(NFC(name).lower())
    return name


def free_path(folder, name):
    stem, ext = os.path.splitext(name)
    path, counter = os.path.join(folder, name), 2
    while os.path.exists(path):
        path, counter = os.path.join(folder, "%s-%d%s" % (stem, counter, ext)), counter + 1
    return path


def yaml_value(value):
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"') if value else ""


def append_line(path, line):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tail = ""
    if os.path.exists(path):
        with open(path, "rb") as handle:
            data = handle.read()
        tail = "" if not data or data.endswith(b"\n") else "\n"
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(tail + line + "\n")


def pending(root):
    log_path = os.path.join(root, "wiki", "log.md")
    log = open(log_path, encoding="utf-8").read() if os.path.exists(log_path) else ""
    done = set(re.findall(r"^- \S+ (?:cards|skip): sources/(.+?\.md)", log, re.M))
    folder = os.path.join(root, "sources")
    names = sorted(n for n in os.listdir(folder) if n.endswith(".md")) if os.path.isdir(folder) else []
    return [n for n in names if n not in done]


def cards_state(root):
    """Name and checksum of every card and summary note."""
    state = {}
    for zone in ("cards", "summaries"):
        for folder, _, files in os.walk(os.path.join(root, "wiki", zone)):
            for name in files:
                if name.endswith(".md") and not name.startswith("."):
                    with open(os.path.join(folder, name), "rb") as handle:
                        state[NFC(name[:-3])] = hashlib.sha1(handle.read()).hexdigest()
    return state


def record(root, source, before_path, reason, answer_path=None):
    """Writes the result for a source to the log: which cards appeared or were updated since the snapshot.

    Lines of the agent's answer like "REPEAT: [[Note]] - what the source confirms" go to the log
    as `seen:` - the idea is already in the base, no new card was created.
    """
    source = os.path.basename(source)
    seen = []
    if answer_path and os.path.exists(answer_path):
        with open(answer_path, encoding="utf-8", errors="replace") as handle:
            for line in handle:
                found = re.match(r"\s*REPEAT:\s*(.+\S)", line)
                if found and "[[" in found.group(1):
                    seen.append(found.group(1)[:400])
    with open(before_path, encoding="utf-8") as handle:
        before = json.load(handle)
    after = cards_state(root)
    created = sorted(name for name in after if name not in before)
    updated = sorted(name for name in after if name in before and before[name] != after[name])
    today = datetime.date.today().isoformat()
    # Only I set yes and no: cards_review.py uses them to move a card to notes/ or delete it.
    # Everything the agent created or changed goes back to draft.
    reset = []
    for folder, _, files in os.walk(os.path.join(root, "wiki", "cards")):
        for name in files:
            if not name.endswith(".md") or NFC(name[:-3]) not in created + updated:
                continue
            path = os.path.join(folder, name)
            with open(path, encoding="utf-8", errors="replace") as handle:
                content = handle.read()
            head = FM_RE.match(content)
            status = re.search(r"^status:[ \t]*(.*)$", head.group(1), re.M) if head else None
            if status and status.group(1).split("#")[0].strip().strip("\"'").lower() != "draft":
                fixed = content[:head.start(1) + status.start()] + "status: draft" + content[head.start(1) + status.end():]
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write(fixed)
                reset.append(NFC(name[:-3]))
    if created or updated:
        parts = []
        if created:
            parts.append(", ".join("[[%s]]" % name for name in created))
        if updated:
            parts.append("updated: " + ", ".join("[[%s]]" % name for name in updated))
        if reset:
            parts.append("status reset to draft: " + ", ".join("[[%s]]" % name for name in sorted(reset)))
        line = "- %s cards: sources/%s → %s" % (today, source, "; ".join(parts))
    else:
        line = "- %s skip: sources/%s: %s" % (today, source, reason or "no cards, no reason given")
    append_line(os.path.join(root, "wiki", "log.md"), line)
    print(line)
    for item in seen[:10]:
        extra = "- %s seen: sources/%s: idea already in %s" % (today, source, item)
        append_line(os.path.join(root, "wiki", "log.md"), extra)
        print(extra)
    return 0 if created or updated else 3


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cards-state", action="store_true", help=argparse.SUPPRESS)   # snapshot of the cards (for inbox_run.sh)
    parser.add_argument("--record", metavar="SOURCE", help=argparse.SUPPRESS)           # write the result for a source to the log
    parser.add_argument("--before", help=argparse.SUPPRESS)                             # snapshot file for --record
    parser.add_argument("--reason", default="", help=argparse.SUPPRESS)                 # the reason when there are no cards
    parser.add_argument("--answer", help=argparse.SUPPRESS)                             # file with the agent's answer ("REPEAT:" lines)
    parser.add_argument("--dry-run", action="store_true", help="change nothing, only show")
    parser.add_argument("--no-fetch", action="store_true", help="do not download links, leave them in _inbox/")
    parser.add_argument("--pending", action="store_true", help="sources with no cards/skip entry in the log")
    parser.add_argument("--root", default=ROOT, help=argparse.SUPPRESS)  # for testing on a copy of the base
    args = parser.parse_args()
    root = os.path.abspath(args.root)
    inbox, sources, failed = (os.path.join(root, d) for d in ("_inbox", "sources", "_failed"))
    log_path = os.path.join(root, "wiki", "log.md")
    today = datetime.date.today().isoformat()

    if args.cards_state:
        json.dump(cards_state(root), sys.stdout, ensure_ascii=False)
        return 0
    if args.record:
        if not args.before:
            parser.error("--record requires --before")
        return record(root, args.record, args.before, args.reason.strip(), args.answer)
    if args.pending:
        for name in pending(root):
            print("sources/" + name)
        return 0

    files = sorted(n for n in os.listdir(inbox) if not n.startswith(".") and os.path.isfile(os.path.join(inbox, n))) \
        if os.path.isdir(inbox) else []
    (known, sizes), taken = existing_sources(root), taken_names(root)
    accepted = rejected = kept = 0

    def reject(origin, reason, url=""):
        nonlocal rejected
        rejected += 1
        print("  _failed: %s%s - %s" % (origin, " (%s)" % url if url else "", reason))
        if not args.dry_run:
            append_line(os.path.join(failed, "_reasons.md"),
                        "- %s `%s`%s: %s" % (today, origin, " %s" % url if url else "", reason))
            append_line(log_path, "- %s intake-failed: _inbox/%s%s: %s" % (today, origin, " %s" % url if url else "", reason))

    for name in files:
        path = os.path.join(inbox, name)
        print(name)
        items = read_item(path, allow_fetch=not args.no_fetch)
        is_link_file = any(url and text is None or isinstance(text, Failure) and url for url, _, _, text in items) \
            or len(items) > 1 or os.path.splitext(name)[1].lower() in LINK_EXT
        failed_urls, skipped_urls = [], []
        whole_file_failed = False
        for url, title, date, text in items:
            if text is None:
                skipped_urls.append(url)
                continue
            if not isinstance(text, Failure) and len(text) < MIN_TEXT_CHARS:
                text = Failure("too little text (%d chars): the page is empty, behind a login or rendered by scripts" % len(text)
                               if url and is_link_file else "too little text (%d chars)" % len(text))
            fuller_than = None
            if not isinstance(text, Failure):
                sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
                duplicate = known.get(sha)
                if not duplicate and url and known.get(url):
                    # Same address but noticeably more text: the earlier source was cut short (preview, paywall).
                    if len(text) > sizes.get(known[url], 0) * 1.2:
                        fuller_than = known[url]
                    else:
                        duplicate = known[url]
                if duplicate:
                    text = Failure("duplicate: sources/%s already exists" % duplicate)
            if isinstance(text, Failure):
                reject(name, str(text), url)
                if url and is_link_file:
                    failed_urls.append(url)
                else:
                    whole_file_failed = True
                continue
            target = free_name("%s_%s" % (today.replace("-", "_"), slugify(title)), taken) + ".md"
            header = ["---", "source_url: %s" % url, "source_title: %s" % yaml_value(title.replace("\n", " ")),
                      "source_date: %s" % (date if re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) else ""),
                      "added: %s" % today, "origin: %s" % yaml_value("_inbox/" + name), "sha256: %s" % sha, "---", ""]
            accepted += 1
            known[sha] = target
            if url:
                known[url] = target
            sizes[target] = len(text)
            note = " (fuller than sources/%s)" % fuller_than if fuller_than else ""
            print("  sources/%s (%d chars)%s" % (target, len(text), note))
            if not args.dry_run:
                os.makedirs(sources, exist_ok=True)
                temporary = os.path.join(sources, "." + target + ".tmp")
                with open(temporary, "w", encoding="utf-8") as handle:
                    handle.write("\n".join(header) + text + "\n")
                os.replace(temporary, os.path.join(sources, target))
                append_line(log_path, "- %s intake: _inbox/%s → sources/%s%s" % (today, name, target, note))

        if skipped_urls:
            kept += 1
            print("  left in _inbox/: links were not downloaded (--no-fetch)")
            continue
        if args.dry_run:
            continue
        os.makedirs(failed, exist_ok=True)
        if whole_file_failed:
            os.replace(path, free_path(failed, name))                 # the file itself goes to _failed/ as is
        else:
            if failed_urls:                                           # failed links only: can be put back into _inbox/
                stem = os.path.splitext(name)[0]
                with open(free_path(failed, stem + ".md"), "w", encoding="utf-8") as handle:
                    handle.write("\n".join(failed_urls) + "\n")
            os.remove(path)

    print("files in _inbox: %d, accepted into sources: %d, to _failed: %d, left: %d%s"
          % (len(files), accepted, rejected, kept, " (dry-run, nothing changed)" if args.dry_run else ""))
    waiting = pending(root)
    print("waiting for the agent: %d" % len(waiting))
    return 0


if __name__ == "__main__":
    sys.exit(main())
