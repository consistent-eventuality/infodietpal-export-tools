#!/usr/bin/env python3
"""Private Instagram report: what Instagram recorded about you, from your own export.

Reads an Instagram "Export your information" download (JSON format), as a ZIP or
an unzipped folder, and writes a self-contained HTML report you open in your
browser. The report contains names, captions and links, so keep it private.

The terminal prints only totals and percentages, with no names, links or
captions. That summary is safe to paste elsewhere if you choose to.

Usage:
    python3 -I instagram_report.py path/to/export.zip [output.html]

Standard library only. Makes no network requests. The HTML report blocks all
network loads too, so opening it doesn't contact Instagram or anyone else.
"""
import html
import json
import re
import statistics
import sys
import zipfile
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

# ---------------------------------------------------------------- reading


class Export:
    def __init__(self, root):
        p = Path(root)
        self.files = {}
        if p.is_file() and zipfile.is_zipfile(p):
            z = zipfile.ZipFile(p)
            for i in z.infolist():
                if not i.is_dir() and i.filename.lower().endswith(".json"):
                    self.files[i.filename] = (lambda i=i: z.read(i))
        elif p.is_dir():
            for f in p.rglob("*.json"):
                if f.is_file() and not f.is_symlink():
                    self.files[f.relative_to(p).as_posix()] = (lambda f=f: f.read_bytes())
        else:
            sys.exit(f"Not a zip file or folder: {root}")

    def load(self, suffix):
        """Load the first JSON file whose path ends with suffix (folder layout varies)."""
        for path, read in sorted(self.files.items()):
            if path.endswith(suffix) and "/messages/" not in path:
                try:
                    return json.loads(read().decode("utf-8", errors="replace"))
                except ValueError:
                    return None
        return None


def fix(s):
    """Meta double-encodes non-ASCII text (UTF-8 bytes read as Latin-1)."""
    if isinstance(s, str):
        try:
            return s.encode("latin-1").decode("utf-8")
        except (UnicodeEncodeError, UnicodeDecodeError):
            return s
    return s


def first_list(data):
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for v in data.values():
            if isinstance(v, list):
                return v
    return []


def parse_record(rec):
    """Normalize one record from either Meta format into fields, groups and a timestamp."""
    r = {"ts": rec.get("timestamp"), "f": {}, "groups": [], "title": fix(rec.get("title") or "")}
    if "label_values" in rec:
        for lv in rec.get("label_values") or []:
            if not isinstance(lv, dict):
                continue
            label = fix(lv.get("label") or "")
            if "dict" in lv:
                entries = []
                for g in lv.get("dict") or []:
                    if isinstance(g, dict) and isinstance(g.get("dict"), list):
                        entries.append({fix(d.get("label") or ""): fix(d.get("value") or d.get("href") or d.get("timestamp_value") or "")
                                        for d in g["dict"] if isinstance(d, dict)})
                    elif isinstance(g, dict) and "label" in g:
                        entries.append({fix(g.get("label")): fix(g.get("value") or g.get("timestamp_value") or "")})
                r["groups"].append((fix(lv.get("title") or label), entries))
            elif "vec" in lv:
                r["f"][label] = [fix(v.get("value") or v.get("href") or "") for v in lv.get("vec") or [] if isinstance(v, dict)]
            elif label:
                v = lv.get("timestamp_value", lv.get("value") or lv.get("href") or "")
                r["f"][label] = fix(v)
    smd = rec.get("string_map_data")
    if isinstance(smd, dict):
        for k, v in smd.items():
            if isinstance(v, dict):
                r["f"][fix(k)] = fix(v.get("value") or v.get("href") or "")
                if not r["ts"] and isinstance(v.get("timestamp"), int) and v["timestamp"] > 1e9:
                    r["ts"] = v["timestamp"]
    sld = rec.get("string_list_data")
    if isinstance(sld, list) and sld and isinstance(sld[0], dict):
        r["f"].setdefault("value", fix(sld[0].get("value") or ""))
        r["f"].setdefault("href", fix(sld[0].get("href") or ""))
        if not r["ts"]:
            r["ts"] = sld[0].get("timestamp")
    return r


def records(data):
    return [parse_record(x) for x in first_list(data) if isinstance(x, dict)]


def author(r):
    for _title, entries in r["groups"]:
        for e in entries:
            if e.get("Username"):
                return e["Username"].lstrip("@")
    a = r["f"].get("Author") or r["f"].get("Username")
    return a.lstrip("@") if isinstance(a, str) and a else None


def is_branded(r):
    for k in ("Brand partner", "Brand partner's profile"):
        v = r["f"].get(k)
        if v and (isinstance(v, str) or any(v)):
            return True
    for title, entries in r["groups"]:
        if "brand partner" in title.lower() and any(any(e.values()) for e in entries):
            return True
    return False


def username_from(s):
    if not isinstance(s, str) or not s:
        return None
    m = re.search(r"instagram\.com/(?:_u/)?([A-Za-z0-9._]+)", s)
    return (m.group(1) if m else s).lstrip("@").lower()


def when(ts):
    try:
        return datetime.fromtimestamp(int(ts))
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def parse_time(v):
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        return when(v)
    if isinstance(v, str):
        for fmt in ("%b %d, %Y %I:%M:%S %p", "%b %d, %Y %I:%M %p", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(v.strip(), fmt)
            except ValueError:
                pass
    return None


# ---------------------------------------------------------------- analysis

VIEW_FILES = {
    "Stories": "story_interactions/stories_viewed.json",
    "Posts": "ads_and_topics/posts_viewed.json",
    "Videos": "ads_and_topics/videos_watched.json",
    "Threads posts": "threads/threads_viewed.json",
    "Ads": "ads_and_topics/ads_viewed.json",
}


def analyze(ex):
    a = {}
    following = set()
    for rec in records(ex.load("followers_and_following/following.json")):
        u = username_from(rec["title"]) or username_from(rec["f"].get("value")) or username_from(rec["f"].get("href"))
        if u:
            following.add(u)
    a["following"] = len(following)
    a["followers"] = len(records(ex.load("followers_and_following/followers_1.json")))

    views = {}
    for kind, path in VIEW_FILES.items():
        recs = [r for r in records(ex.load(path)) if when(r["ts"])]
        views[kind] = recs
    a["views"] = views

    # Per-type stats
    stats = {}
    for kind, recs in views.items():
        authors = [author(r) for r in recs]
        known = [x for x in authors if x]
        not_followed = [x for x in known if x.lower() not in following]
        days = sorted({when(r["ts"]).date() for r in recs})
        stats[kind] = {
            "n": len(recs),
            "first": days[0] if days else None,
            "last": days[-1] if days else None,
            "days": len(days),
            "with_author": len(known),
            "not_followed": len(not_followed),
            "branded": sum(1 for r in recs if is_branded(r)),
            "top": Counter(known).most_common(15),
            "top_not_followed": Counter(not_followed).most_common(10),
            "accounts": len(set(known)),
        }
    a["stats"] = stats

    all_views = [r for k, rs in views.items() if k != "Ads" for r in rs]
    a["by_day"] = Counter(when(r["ts"]).date() for r in all_views)
    a["by_hour"] = Counter(when(r["ts"]).hour for r in all_views)
    late = sum(1 for r in all_views if when(r["ts"]).hour < 5)
    a["late_night"] = late

    # Ads: who advertised to you
    a["ad_brands"] = Counter(author(r) for r in views["Ads"] if author(r)).most_common(15)

    # Advertisers with your information
    groups = []
    adv = ex.load("advertisers_using_your_activity_or_information.json")
    if isinstance(adv, dict):
        for lv in adv.get("label_values") or []:
            names = [fix(v.get("value")) for v in lv.get("vec") or [] if isinstance(v, dict) and v.get("value")]
            groups.append((fix(lv.get("label") or "Unlabeled list"), names))
    a["adv_groups"] = groups
    norm = lambda s: re.sub(r"[^a-z0-9]", "", s.lower())
    all_names = {}
    for _label, names in groups:
        for n in names:
            all_names.setdefault(norm(n), n)
    a["adv_distinct"] = len(all_names)
    a["adv_in_ads_seen"] = sorted({b for b, _ in Counter(author(r) for r in views["Ads"] if author(r)).items()
                                   if norm(b) in all_names})

    cats = ex.load("other_categories_used_to_reach_you.json")
    a["categories"] = [x for r in records({"x": [cats]} if isinstance(cats, dict) else cats) for v in r["f"].values() if isinstance(v, list) for x in v]

    # Off-Meta activity
    off = []
    for rec in first_list(ex.load("your_activity_off_meta_technologies.json")):
        if not isinstance(rec, dict):
            continue
        name = fix(rec.get("title") or "")
        events = []
        for lv in rec.get("label_values") or []:
            for v in lv.get("vec") or []:
                ev = {fix(d.get("label")): d.get("timestamp_value") or fix(d.get("value") or "") for d in v.get("dict") or [] if isinstance(d, dict)}
                if ev:
                    events.append(ev)
        off.append((name, events))
    a["off_meta"] = off

    # In-app browser
    sessions = []
    for r in records(ex.load("link_history/link_history.json")):
        f = r["f"]
        start, end = parse_time(f.get("Website session start time")), parse_time(f.get("Website session end time"))
        secs = (end - start).total_seconds() if start and end and end >= start else None
        sessions.append({"url": f.get("Website link you visited", ""), "title": f.get("Title of website page you visited", ""),
                         "when": when(r["ts"]), "secs": secs})
    a["sessions"] = sessions

    # Photo location retained in Meta's copy of your story uploads (counted, never shown)
    gps = []
    ins = ex.load("past_instagram_insights/stories.json")
    for rec in first_list(ins):
        thumb = ((rec.get("media_map_data") or {}).get("Media Thumbnail") or {}) if isinstance(rec, dict) else {}
        meta = thumb.get("media_metadata") or {}
        has = any("latitude" in e for k in ("photo_metadata", "video_metadata")
                  for e in (meta.get(k) or {}).get("exif_data") or [] if isinstance(e, dict))
        if has:
            gps.append(when(thumb.get("creation_timestamp")))
    a["gps_uploads"] = [d for d in gps if d]
    a["insight_uploads"] = len(first_list(ins))

    # Old commerce data still held
    chk = ex.load("shopping/checkout_payment_information.json")
    a["checkout_fields"] = sorted({lv.get("label") for lv in (chk or {}).get("label_values") or [] if isinstance(lv, dict) and lv.get("label")}) if isinstance(chk, dict) else []
    a["recently_viewed_products"] = [x for r in records({"x": [ex.load("shopping/recently_viewed_items.json")]})
                                     for v in r["f"].values() if isinstance(v, list) for x in v] if ex.load("shopping/recently_viewed_items.json") else []

    # Searches
    a["searches"] = [(r["f"].get("Search query") or r["f"].get("Search"), when(r["ts"]))
                     for path in ("recent_searches/recent_searches.json", "recent_searches/word_or_phrase_searches.json")
                     for r in records(ex.load(path)) if r["f"].get("Search query") or r["f"].get("Search")]
    a["profile_searches"] = [(r["title"] or username_from(r["f"].get("href")), when(r["ts"]))
                             for r in records(ex.load("recent_searches/profile_searches.json"))]

    a["see_less"] = [t for r in records(ex.load("your_ads_see_more/see_less_topics.json")) for t, _ in r["groups"] if t]
    a["field_names"] = {k: sorted({lab for r in rs[:200] for lab in r["f"]} | {f"[{t}]" for r in rs[:200] for t, _ in r["groups"]})
                        for k, rs in views.items()}
    return a


# ---------------------------------------------------------------- output

def pct(n, d):
    return f"{(100 * n / d):.0f}%" if d else "n/a"


def summary(a):
    lines = ["Instagram export summary (counts only, no names or content)", ""]
    for kind, s in a["stats"].items():
        if not s["n"]:
            lines.append(f"{kind}: none found")
            continue
        lines.append(f"{kind}: {s['n']:,} items over {s['days']} days ({s['first']} to {s['last']}), "
                     f"{s['accounts']:,} accounts, {pct(s['not_followed'], s['with_author'])} from accounts you don't follow, "
                     f"{pct(s['branded'], s['n'])} with a brand partner")
    lines.append(f"Viewed items between midnight and 5am: {a['late_night']:,}")
    lines.append(f"You follow {a['following']:,} accounts.")
    for label, names in a["adv_groups"]:
        lines.append(f"Advertiser list '{label}': {len(names):,} entries")
    lines.append(f"Distinct advertisers across lists: {a['adv_distinct']:,}")
    store = [names for label, names in a["adv_groups"] if "store" in label.lower()]
    lines.append(f"Store-visit advertisers: {len(set(n.lower() for g in store for n in g)):,}"
                 if store else "Store-visit advertisers: no store-visit list in this export")
    lines.append(f"Advertisers on those lists whose ads you saw: {len(a['adv_in_ads_seen']):,}")
    lines.append(f"Categories used to reach you: {len(a['categories'])}")
    lines.append(f"Off-Meta apps and websites: {len(a['off_meta'])}, events: {sum(len(e) for _, e in a['off_meta'])}")
    secs = [s["secs"] for s in a["sessions"] if s["secs"] is not None]
    lines.append(f"In-app browser sessions: {len(a['sessions'])}, with durations: {len(secs)}"
                 + (f", median {statistics.median(secs):.0f}s" if secs else ""))
    lines.append(f"Story uploads with GPS in Meta's copy: {len(a['gps_uploads'])} of {a['insight_uploads']} in the insights file"
                 + ("" if a["insight_uploads"] else " (no insights file, so GPS couldn't be checked)"))
    lines.append(f"Checkout info fields kept: {len(a['checkout_fields'])}")
    lines.append(f"Searches: {len(a['searches'])}, profile searches: {len(a['profile_searches'])}")
    return "\n".join(lines)


def e(s):
    return html.escape(str(s if s is not None else ""))


def link(url, text=None):
    if isinstance(url, str) and url.startswith("https://"):
        return f'<a href="{e(url)}" rel="noopener noreferrer" target="_blank">{e(text or url)}</a>'
    return e(text or url)


def bars(counter, keys, fmt=str):
    top = max([counter.get(k, 0) for k in keys] or [1]) or 1
    rows = "".join(f'<div class="bar-row"><span class="bar-k">{e(fmt(k))}</span>'
                   f'<span class="bar"><i style="width:{100 * counter.get(k, 0) / top:.1f}%"></i></span>'
                   f'<span class="bar-v">{counter.get(k, 0):,}</span></div>' for k in keys)
    return f'<div class="bars">{rows}</div>'


def table(rows, head):
    if not rows:
        return '<p class="muted">Nothing in your export.</p>'
    th = "".join(f"<th>{e(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


CSS = """
:root{--bg:#f7f6f2;--card:#fff;--ink:#1c1c1a;--muted:#67655e;--line:#e2dfd6;--accent:#3b5bdb;--warn:#a33d18;--warn-soft:#fbeee8}
@media (prefers-color-scheme:dark){:root{--bg:#151513;--card:#1e1e1b;--ink:#ecebe6;--muted:#a19e95;--line:#33322e;--accent:#8ea6ff;--warn:#ff9e7a;--warn-soft:#352219;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:900px;margin:0 auto;padding:32px 16px 80px}h1{font-size:28px;margin:0 0 4px}h2{font-size:20px;margin:0 0 4px}
h3{font-size:13px;text-transform:uppercase;letter-spacing:.05em;color:var(--muted);margin:18px 0 6px}
section{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:18px 20px;margin:16px 0}
.muted{color:var(--muted)}.private{background:var(--warn-soft);color:var(--warn);border-radius:8px;padding:8px 12px;margin:8px 0;font-size:14px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-top:12px}
.tile{border:1px solid var(--line);border-radius:10px;padding:10px 12px}.tile b{display:block;font-size:24px;font-variant-numeric:tabular-nums}
.tile span{color:var(--muted);font-size:13px}
.bars{display:grid;gap:3px}.bar-row{display:grid;grid-template-columns:110px 1fr 70px;gap:8px;align-items:center;font-size:13px}
.bar{background:var(--line);height:10px;border-radius:5px;overflow:hidden}.bar i{display:block;height:100%;background:var(--accent)}
.bar-v{text-align:right;font-variant-numeric:tabular-nums}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}th,td{text-align:left;padding:5px 8px;border-bottom:1px solid var(--line);vertical-align:top}
td{max-width:420px;overflow-wrap:anywhere}a{color:var(--accent)}details{margin-top:8px}summary{cursor:pointer;color:var(--accent)}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));gap:16px}
"""


def report(a, source_name):
    s = a["stats"]
    tiles = "".join(f'<div class="tile"><b>{s[k]["n"]:,}</b><span>{e(k.lower())} viewed'
                    f'{" over " + str(s[k]["days"]) + " days" if s[k]["days"] else ""}</span></div>' for k in s)
    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">
<meta name="referrer" content="no-referrer"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>What Instagram recorded</title><style>{CSS}</style></head><body><main>
<h1>What Instagram recorded about you</h1>
<p class="muted">Built on your computer from {e(source_name)} on {datetime.now():%b %d, %Y}. This file contains names, captions and links from your account. Don't share it.</p>
<div class="tiles">{tiles}
<div class="tile"><b>{a['adv_distinct']:,}</b><span>advertisers listed with your information</span></div></div>"""]

    # Viewing
    days = sorted(a["by_day"])
    out.append("<section><h2>What you were shown</h2>"
               '<p class="muted">Each viewed item is logged with a timestamp. The export records that something appeared, not how long you looked at it. Stories advance automatically, so story counts overstate attention.</p>')
    if days:
        out.append("<h3>Items per day (stories, posts, videos, Threads)</h3>" + bars(a["by_day"], days, lambda d: d.strftime("%a %b %d")))
        out.append("<h3>By hour of day</h3>" + bars(a["by_hour"], list(range(24)), lambda h: f"{h:02d}:00"))
    rows = [(e(k), f"{v['n']:,}", f"{v['accounts']:,}", pct(v["not_followed"], v["with_author"]), pct(v["branded"], v["n"]))
            for k, v in s.items() if v["n"]]
    out.append("<h3>By type</h3>" + table(rows, ["Type", "Items", "Accounts", "From accounts you don't follow", "With a brand partner"]))
    out.append('<p class="muted">"Accounts you don\'t follow" compares each item\'s account with your current following list. Those items came from recommendations, ads, search, shares or Explore. The export doesn\'t say which.</p>')
    out.append('<div class="private">Private: the lists below show whose content you see most.</div><div class="cols">')
    for k in ("Stories", "Posts", "Videos", "Threads posts"):
        if s[k]["top"]:
            out.append(f"<div><h3>Top {e(k.lower())}</h3>" + table([(e(u), f"{n:,}") for u, n in s[k]["top"]], ["Account", "Items"]) + "</div>")
    out.append("</div><div class='cols'>")
    for k in ("Posts", "Videos"):
        if s[k]["top_not_followed"]:
            out.append(f"<div><h3>{e(k)} from accounts you don't follow</h3>" + table([(e(u), f"{n:,}") for u, n in s[k]["top_not_followed"]], ["Account", "Items"]) + "</div>")
    out.append("</div></section>")

    # Advertisers
    out.append("<section><h2>Who has your information</h2>"
               '<p class="muted">Meta lists advertisers that used your activity or information to reach you, for example by uploading a customer list that matched you, or by recording your visit to their website or store.</p>')
    out.append(table([(e(label), f"{len(names):,}") for label, names in a["adv_groups"]], ["List", "Entries"]))
    for label, names in a["adv_groups"]:
        out.append(f"<details><summary>{e(label)} ({len(names):,})</summary><p>{e(', '.join(sorted(set(names), key=str.lower)))}</p></details>")
    if a["adv_in_ads_seen"]:
        out.append(f"<h3>Advertisers on these lists whose ads you saw in this export</h3><p>{e(', '.join(a['adv_in_ads_seen']))}</p>")
    if a["ad_brands"]:
        out.append("<h3>Accounts behind the ads you saw</h3>" + table([(e(b), f"{n:,}") for b, n in a["ad_brands"]], ["Advertiser", "Ads"]))
    if a["categories"]:
        out.append("<h3>Other categories Meta used to reach you</h3><p>" + e(", ".join(a["categories"])) + "</p>")
    if a["off_meta"]:
        rows = [(e(name), f"{len(ev):,}", e(", ".join(sorted({str(x.get('Event', '')) for x in ev if x.get('Event')}))))
                for name, ev in a["off_meta"]]
        out.append("<h3>Apps and websites that sent your activity to Meta</h3>" + table(rows, ["Business", "Events", "Event types"]))
    out.append("</section>")

    # Beyond the app
    out.append("<section><h2>Beyond the app</h2>")
    secs = [x["secs"] for x in a["sessions"] if x["secs"] is not None]
    out.append(f"<h3>Websites you opened inside Instagram ({len(a['sessions'])})</h3>"
               '<p class="muted">Instagram\'s built-in browser logs the page and when your session started and ended. Meta says it may use this link history for ads. You can turn it off in the browser\'s menu.</p>')
    if secs:
        out.append(f"<p>Median time on a page: {statistics.median(secs):.0f} seconds. Total: {sum(secs) / 60:.0f} minutes.</p>")
    rows = [(e(x["when"].strftime("%b %d %H:%M") if x["when"] else ""), link(x["url"], x["title"] or x["url"]),
             e(f"{x['secs']:.0f}s" if x["secs"] is not None else "")) for x in a["sessions"]]
    out.append('<div class="private">Private: pages you visited.</div>' + table(rows, ["When", "Page", "Time on page"]))
    out.append(f"<h3>Location kept from your photos</h3><p>{len(a['gps_uploads'])} of the {a['insight_uploads']} story uploads in your insights file still carry GPS coordinates in Meta's copy"
               + (f", dated {e(', '.join(d.strftime('%b %d, %Y') for d in a['gps_uploads']))}" if a["gps_uploads"] else "")
               + ". Instagram removes location from the public copy of a photo. This report doesn't display the coordinates.</p>")
    if a["checkout_fields"]:
        out.append(f"<h3>Checkout details still held</h3><p>Fields: {e(', '.join(a['checkout_fields']))}.</p>")
    if a["recently_viewed_products"]:
        out.append(f"<h3>Products you looked at</h3><p>{e(', '.join(a['recently_viewed_products']))}</p>")
    out.append("</section>")

    # Searches
    out.append('<section><h2>What you looked for</h2><div class="private">Private: your searches and the profiles you looked up.</div>')
    out.append(table([(e(q), e(t.strftime("%b %d %H:%M") if t else "")) for q, t in a["searches"]], ["Search", "When"]))
    out.append("<h3>Profiles you searched for</h3>" + table([(e(u), e(t.strftime("%b %d %H:%M") if t else "")) for u, t in a["profile_searches"]], ["Profile", "When"]))
    if a["see_less"]:
        out.append("<h3>Ad topics you asked to see less of</h3><p>" + e(", ".join(a["see_less"])) + "</p>")
    out.append("</section>")

    # Diagnostics
    out.append("<section><h2>Fields found</h2><p class='muted'>Field names in each viewed-content file, for checking the parser. Names in [brackets] are groups.</p>")
    out.append(table([(e(k), e(", ".join(v))) for k, v in a["field_names"].items()], ["File", "Fields"]))
    out.append("</section></main></body></html>")
    return "\n".join(out)


def main():
    if len(sys.argv) not in (2, 3):
        sys.exit(__doc__)
    src = sys.argv[1]
    dest = Path(sys.argv[2] if len(sys.argv) == 3 else "instagram_report.html")
    a = analyze(Export(src))
    dest.write_text(report(a, Path(src).name), encoding="utf-8")
    print(summary(a))
    print(f"\nPrivate report written to {dest.resolve()}  (contains names and content; don't share it)")


if __name__ == "__main__":
    main()
