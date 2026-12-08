#!/usr/bin/env python3
"""Describe the structure of a platform data export without revealing its contents.

Prints, for each JSON file: the field paths, their value types, how often each
field appears, and the date range of any timestamps. It never prints a text
value, URL, username, or number, except short "label" field names (Meta's newer
format stores field names like "Author" there).

Folders that are sensitive even as file names (messages, contacts, login and
security, locations, payments, media) are skipped and only counted.

Usage:
    python3 -I inspect_export.py path/to/export.zip > structure.txt
    python3 -I inspect_export.py path/to/unzipped_folder > structure.txt

Read structure.txt yourself before sharing it with anyone.
Standard library only. Reads the ZIP in place without extracting it.
"""
import json
import re
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

# Any path containing one of these segments is skipped and only counted.
SENSITIVE = re.compile(
    r"(^|/)(messages|inbox|message_requests|contacts?|contacts_uploaded[^/]*|"
    r"security_and_login_information|login|devices?|location[^/]*|"
    r"payments?|saved_payment[^/]*|personal_information|media|photos?|videos?|"
    r"stories|posts|reels|profile|ip[^/]*)(/|$)",
    re.I,
)
# X (Twitter) archives keep everything in data/*.js, so match on the file name.
X_SENSITIVE = re.compile(
    r"(^|/)(direct-message[^/]*|message-event|audio-video-calls[^/]*|ip-audit|account-creation-ip|"
    r"device-token|ni-devices|phone-number|email-address-change|contact|key-registry|account|"
    r"periscope-[^/]*|sso|verified-organization)\.js$",
    re.I,
)
X_PREFIX = re.compile(r"^\s*window\.[\w.]+\s*=\s*")
X_DATE = re.compile(r"^[A-Z][a-z]{2} ([A-Z][a-z]{2}) (\d{2}) [\d:]{8} [+-]\d{4} (\d{4})$")
MAX_BYTES = 300 * 1024 * 1024
MAX_KEYS_SHOWN = 30
LABEL_KEYS = {"label"}
LABEL_MAX = 40
URL = re.compile(r"^https?://", re.I)
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def month_of_epoch(n):
    if 1_000_000_000 <= n <= 2_100_000_000:
        sec = n
    elif 1_000_000_000_000 <= n <= 2_100_000_000_000:
        sec = n / 1000
    else:
        return None
    return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%d")


def kind_of_string(s):
    if s == "":
        return "empty"
    if URL.match(s):
        return "url"
    if ISO_DATE.match(s) or X_DATE.match(s):
        return "date-text"
    return "text"


def day_of(s):
    m = X_DATE.match(s)
    if m:
        return datetime.strptime(f"{m[3]} {m[1]} {m[2]}", "%Y %b %d").strftime("%Y-%m-%d")
    return s[:10]


class Field:
    __slots__ = ("count", "kinds", "months", "labels")

    def __init__(self):
        self.count = 0
        self.kinds = Counter()
        self.months = []
        self.labels = Counter()


def walk(value, path, fields, key=None):
    f = fields[path]
    f.count += 1
    if isinstance(value, dict):
        f.kinds["object"] += 1
        keys = list(value)
        if len(keys) > MAX_KEYS_SHOWN:
            # Probably data used as keys (e.g. names); don't print them.
            f.kinds[f"object with {len(keys)} keys, names hidden"] += 1
            for v in value.values():
                walk(v, path + ".<key>", fields)
            return
        for k in keys:
            safe = k if len(k) <= 60 else k[:57] + "..."
            walk(value[k], f"{path}.{safe}", fields, key=k)
    elif isinstance(value, list):
        f.kinds[f"list"] += 1
        for item in value:
            walk(item, path + "[]", fields)
    elif isinstance(value, bool):
        f.kinds["true/false"] += 1
    elif isinstance(value, (int, float)):
        m = month_of_epoch(value)
        if m:
            f.kinds["timestamp"] += 1
            f.months.append(m)
        else:
            f.kinds["number"] += 1
    elif isinstance(value, str):
        k = kind_of_string(value)
        f.kinds[k] += 1
        if k == "date-text":
            f.months.append(day_of(value))
        if key in LABEL_KEYS and 0 < len(value) <= LABEL_MAX:
            f.labels[value] += 1
    elif value is None:
        f.kinds["null"] += 1


def iter_files(root):
    """Yield (relative_path, size, reader) for every file in a zip or folder."""
    p = Path(root)
    if p.is_file() and zipfile.is_zipfile(p):
        z = zipfile.ZipFile(p)
        for info in z.infolist():
            if info.is_dir():
                continue
            yield info.filename, info.file_size, (lambda i=info: z.read(i))
    elif p.is_dir():
        for f in sorted(p.rglob("*")):
            if f.is_file() and not f.is_symlink():
                yield f.relative_to(p).as_posix(), f.stat().st_size, (lambda f=f: f.read_bytes())
    else:
        sys.exit(f"Not a zip file or folder: {root}")


def main():
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    skipped = Counter()
    other = Counter()
    reports = []
    for rel, size, read in iter_files(sys.argv[1]):
        parts = PurePosixPath(rel).parts
        top = parts[0] if len(parts) > 1 else "(root)"
        if SENSITIVE.search(rel.lower()) or X_SENSITIVE.search(rel):
            skipped[top] += 1
            continue
        is_x = rel.startswith("data/") and rel.endswith(".js") and "/" not in rel[5:]
        if not (rel.lower().endswith(".json") or is_x):
            other[(top, PurePosixPath(rel).suffix.lower() or "(none)")] += 1
            continue
        if size > MAX_BYTES:
            reports.append((rel, size, None, "too large, skipped"))
            continue
        try:
            text = read().decode("utf-8", errors="replace")
            if is_x:
                text = X_PREFIX.sub("", text, count=1)
            data = json.loads(text)
        except (ValueError, zipfile.BadZipFile) as e:
            reports.append((rel, size, None, f"could not parse ({type(e).__name__})"))
            continue
        fields = defaultdict(Field)
        walk(data, "$", fields)
        reports.append((rel, size, fields, None))

    out = []
    out.append("# Export structure (no content values)\n")
    out.append(f"JSON files described: {sum(1 for r in reports if r[2] is not None)}")
    out.append(f"Files skipped as sensitive: {sum(skipped.values())}")
    for top, n in sorted(skipped.items()):
        out.append(f"  - {top}/: {n} files")
    if other:
        out.append("Non-JSON files (counted only):")
        for (top, ext), n in sorted(other.items()):
            out.append(f"  - {top}/ *{ext}: {n}")
    for rel, size, fields, err in sorted(reports, key=lambda r: r[0]):
        out.append(f"\n## {rel}  ({size:,} bytes)")
        if err:
            out.append(f"  {err}")
            continue
        biggest = max((f.count for p, f in fields.items() if p.endswith("[]")), default=0)
        out.append(f"  largest list: {biggest:,} items")
        for path, f in fields.items():
            kinds = ", ".join(f"{k} x{n:,}" if n > 1 else k for k, n in f.kinds.most_common())
            line = f"  {path}: {kinds}"
            if f.months:
                line += f"  [range {min(f.months)} to {max(f.months)}, {len(set(f.months))} distinct days]"
            if f.labels:
                line += "  labels: " + ", ".join(f"{l} x{n:,}" for l, n in f.labels.most_common(12))
            out.append(line)
    print("\n".join(out))


if __name__ == "__main__":
    main()
