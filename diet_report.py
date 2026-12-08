#!/usr/bin/env python3
"""Information-diet report from your Instagram and YouTube exports.

Classifies what you were shown into InfoDietPal's 7 categories plus a 0-10
rage-bait score, using the InfoDietPal Decisions API classifier, and writes a
self-contained HTML report.

What leaves your machine: caption and title text, with @usernames and links
removed, plus the YouTube channel name. Usernames, timestamps and URLs stay local.
Results are cached, so reruns only classify new text.

Usage (run with the shared venv, which has httpx):
    ~/code/.venv/bin/python -I diet_report.py \
        --instagram ~/Downloads/instagram-....zip \
        --youtube "~/Downloads/Takeout/YouTube and YouTube Music/history/watch-history.html" \
        --days 30 --out ~/Desktop/diet_report.html [--dry-run]

The terminal prints totals only. The HTML report contains titles and account
names, so keep it private.
"""
import argparse
import asyncio
import hashlib
import html
import json
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(Path.home() / "code" / "my_api"))

import instagram_report as ig  # noqa: E402

CATEGORIES = ["Learning", "News", "Opinion", "Entertainment", "Social", "Shopping", "Productivity"]
NO_TEXT = "No text"
FAILED = "Not classified"

# ---------------------------------------------------------------- extraction

HANDLE = re.compile(r"(?<![\w.])@[A-Za-z0-9._]{2,30}")
LINK = re.compile(r"https?://\S+|www\.\S+")


def clean(text):
    text = LINK.sub("", HANDLE.sub("", text or ""))
    return re.sub(r"\s+", " ", text).strip()[:1500]


def instagram_items(path):
    ex = ig.Export(path)
    kinds = {
        # Labeled "stories" by Meta, but captions, hashtags and mostly-unfollowed
        # accounts suggest this is largely the Reels feed.
        "Instagram reels & stories": "story_interactions/stories_viewed.json",
        "Instagram posts": "ads_and_topics/posts_viewed.json",
        "Instagram videos": "ads_and_topics/videos_watched.json",
        # threads_viewed.json is skipped: in tested exports it duplicates posts_viewed.
    }
    items = []
    for kind, suffix in kinds.items():
        for r in ig.records(ex.load(suffix)):
            when = ig.when(r["ts"])
            if not when:
                continue
            cap, title = r["f"].get("Caption") or "", r["f"].get("Title") or ""
            text = clean(cap if not title or title in cap else f"{title}. {cap}")
            items.append({"platform": "Instagram", "kind": kind, "when": when, "source": ig.author(r) or "",
                          "title": cap or title, "text": text, "paid_label": ig.is_branded(r)})
    ads = [ig.when(r["ts"]) for r in ig.records(ex.load("ads_and_topics/ads_viewed.json"))]
    return items, [a for a in ads if a]


YT_CELL = re.compile(r'<div class="outer-cell.*?(?=<div class="outer-cell|\Z)', re.S)
YT_DATE = re.compile(r"([A-Z][a-z]{2}) (\d{1,2}), (\d{4}),? (\d{1,2}):(\d{2})(?::(\d{2}))? ?([AP]M)")
MONTHS = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}


def yt_date(text):
    m = YT_DATE.search(text.replace(" ", " ").replace("\xa0", " "))
    if not m:
        return None
    mon, day, year, hh, mm, ss, ampm = m.groups()
    h = int(hh) % 12 + (12 if ampm == "PM" else 0)
    return datetime(int(year), MONTHS[mon], int(day), h, int(mm), int(ss or 0))


def youtube_items(path):
    raw = Path(path).read_text(encoding="utf-8")
    items, ads, removed = [], [], 0
    for cell in YT_CELL.findall(raw):
        head = re.search(r'mdl-typography--title">(.*?)<', cell)
        product = html.unescape(head.group(1)).strip() if head else "YouTube"
        body = re.search(r'mdl-typography--body-1">(.*?)</div>', cell, re.S)
        if not body:
            continue
        b = body.group(1)
        when = yt_date(html.unescape(re.sub(r"<[^>]+>", " ", b)))
        if not when:
            continue
        if "From Google Ads" in cell:
            ads.append(when)
            continue
        links = re.findall(r'<a href="([^"]*)">(.*?)</a>', b, re.S)
        if not links:
            removed += 1
            continue
        title = html.unescape(re.sub(r"<[^>]+>", "", links[0][1])).strip()
        channel = html.unescape(re.sub(r"<[^>]+>", "", links[1][1])).strip() if len(links) > 1 else ""
        kind = "YouTube Music" if product == "YouTube Music" else "YouTube videos"
        text = clean(title) + (f" (channel: {channel})" if channel else "")
        cid = re.search(r"/channel/([A-Za-z0-9_-]+)", links[1][0]) if len(links) > 1 else None
        items.append({"platform": "YouTube", "kind": kind, "when": when, "source": channel,
                      "source_id": cid.group(1) if cid else "", "title": title, "text": text, "paid_label": False})
    return items, ads, removed


# ---------------------------------------------------------------- classification

QUESTION_SET = "v2-category-rage-click-info-promo"


def key(text):
    return hashlib.sha1(f"{QUESTION_SET}|{text}".encode("utf-8")).hexdigest()


def load_cache(path):
    cache = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
                cache[row["k"]] = row
            except (ValueError, KeyError):
                pass
    return cache


async def classify_all(texts, cache, cache_path, concurrency=12):
    import httpx
    from app.infodietpal.decisions_classifier import DecisionsError, classify_with_decisions

    todo = [t for t in texts if key(t) not in cache]
    sem = asyncio.Semaphore(concurrency)
    done, failed = 0, 0
    out = cache_path.open("a", encoding="utf-8")

    async with httpx.AsyncClient(timeout=20.0) as client:
        async def one(text):
            nonlocal done, failed
            async with sem:
                for attempt in range(5):
                    try:
                        r = await classify_with_decisions("social media post", text, client)
                        row = {"k": key(text), "category": r.category.value, "rage": r.rage_bait_score,
                               "conf": r.confidence, "click": r.clickbait_score, "info": r.info_value_score,
                               "promo": r.promotional_probability}
                        cache[row["k"]] = row
                        out.write(json.dumps(row) + "\n")
                        break
                    except DecisionsError as e:
                        msg = str(e)
                        retryable = any(c in msg for c in ("429", "500", "502", "503", "504", "request failed"))
                        if "credit_balance_exhausted" in msg or not retryable or attempt == 4:
                            failed += 1
                            if "credit_balance_exhausted" in msg:
                                raise
                            break
                        await asyncio.sleep(2 ** attempt + random.random())
                done += 1
                if done % 250 == 0 or done == len(todo):
                    print(f"  classified {done:,}/{len(todo):,} (failed {failed})", flush=True)

        await asyncio.gather(*(one(t) for t in todo))
    out.close()
    return failed


# ---------------------------------------------------------------- report

def e(s):
    return html.escape(str(s if s is not None else ""))


def label_of(item, cache):
    row = cache.get(key(item["text"])) if item["text"] else None
    if not row:
        item.update(cat=NO_TEXT if not item["text"] else FAILED, rage=None, conf=None,
                    click=None, info=None, promo=None, grade=None)
        return
    item.update(cat=row["category"], rage=row["rage"], conf=row["conf"],
                click=row.get("click"), info=row.get("info"), promo=row.get("promo"))
    item["grade"] = grade_of(item)


GRADES = ["A", "B", "C", "D", "E"]
GRADE_MEANING = {"A": "rich", "B": "solid", "C": "some", "D": "light", "E": "empty"}


def grade_of(item):
    """Nutrition grade from information value, one step worse if the packaging is bait.

    A: info 8-10, B: 6-7, C: 4-5, D: 2-3, E: 0-1. Clickbait or rage bait of 6+ drops one grade.
    """
    info = item.get("info")
    if info is None:
        return None
    g = 0 if info >= 8 else 1 if info >= 6 else 2 if info >= 4 else 3 if info >= 2 else 4
    if max(item.get("click") or 0, item.get("rage") or 0) >= 6:
        g = min(4, g + 1)
    return GRADES[g]


def is_junk(item):
    return item.get("info") is not None and item["info"] <= 2 and max(item.get("click") or 0, item.get("rage") or 0) >= 6


def mix(items):
    c = Counter(i["cat"] for i in items if i["cat"] in CATEGORIES)
    total = sum(c.values())
    return c, total


def stacked_bar(c, total, label, sub=""):
    """One 100% stacked horizontal bar with 2px gaps; hover shows each segment."""
    if not total:
        return f'<div class="row"><div class="rowlab">{e(label)}<small>{e(sub)}</small></div><div class="muted">No classified items</div></div>'
    segs = []
    for i, cat in enumerate(CATEGORIES):
        n = c.get(cat, 0)
        if not n:
            continue
        p = 100 * n / total
        text = f"{p:.0f}%" if p >= 9 else ""
        segs.append(f'<span class="seg" style="flex:{n};background:var(--c{i + 1})" '
                    f'data-tip="{e(label)} · {cat}: {n:,} ({p:.1f}%)"><b>{text}</b></span>')
    return (f'<div class="row"><div class="rowlab">{e(label)}<small>{e(sub)}</small></div>'
            f'<div class="stack">{"".join(segs)}</div></div>')


def legend():
    return '<div class="legend">' + "".join(
        f'<span><i style="background:var(--c{i + 1})"></i>{c}</span>' for i, c in enumerate(CATEGORIES)) + "</div>"


def histogram(values, label):
    c = Counter(values)
    total = len(values) or 1
    top = max(c.values() or [1])
    bars = "".join(
        f'<div class="hcol" data-tip="{e(label)} · rage-bait {s}: {c.get(s, 0):,} items ({100 * c.get(s, 0) / total:.1f}%)">'
        f'<div class="hbar" style="height:{100 * c.get(s, 0) / top:.1f}%"></div><span>{s}</span></div>' for s in range(11))
    return f'<div class="hist">{bars}</div>'


def table(rows, head, cls=""):
    if not rows:
        return '<p class="muted">None.</p>'
    th = "".join(f"<th>{e(h)}</th>" for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="scroll {cls}"><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def ceiling_note(graded):
    parts = []
    for plat in ("YouTube", "Instagram"):
        vals = [i["info"] for i in graded if i["platform"] == plat]
        if vals:
            parts.append(f"the highest {plat} score was {max(vals)} of 10, and {100 * sum(v >= 6 for v in vals) / len(vals):.1f}% reached 6")
    return "; ".join(parts)


def grade_legend():
    return '<div class="legend">' + "".join(
        f'<span><i style="background:var(--g{g})"></i>{g} · {GRADE_MEANING[g]}</span>' for g in GRADES) + "</div>"


def grade_bar(items, label, sub=""):
    c = Counter(i["grade"] for i in items if i.get("grade"))
    total = sum(c.values())
    if not total:
        return ""
    segs = []
    for g in GRADES:
        n = c.get(g, 0)
        if not n:
            continue
        p = 100 * n / total
        dark = " dark" if g in ("B", "C", "D") else ""
        segs.append(f'<span class="seg{dark}" style="flex:{n};background:var(--g{g})" '
                    f'data-tip="{e(label)} · grade {g} ({GRADE_MEANING[g]}): {n:,} ({p:.1f}%)"><b>{f"{g} {p:.0f}%" if p >= 8 else ""}</b></span>')
    return (f'<div class="row"><div class="rowlab">{e(label)}<small>{e(sub)}</small></div>'
            f'<div class="stack">{"".join(segs)}</div></div>')


BINS = [(0, 1), (2, 3), (4, 5), (6, 7), (8, 10)]


def bait_info_grid(items, label):
    """Counts by information value (x) and clickbait (y), shaded by share."""
    pts = [(i["info"], i["click"]) for i in items if i.get("info") is not None and i.get("click") is not None]
    if not pts:
        return ""
    def b(v):
        return next(k for k, (lo, hi) in enumerate(BINS) if lo <= v <= hi)
    grid = Counter((b(x), b(y)) for x, y in pts)
    top = max(grid.values())
    html_ = [f"<div><h3>{e(label)}</h3><div class='grid'>"]
    for yb in reversed(range(5)):
        lo, hi = BINS[yb]
        html_.append(f"<div class='axis'>bait {lo}-{hi}</div>")
        for xb in range(5):
            n = grid.get((xb, yb), 0)
            a = 0.08 + 0.85 * (n / top) if n else 0
            ink = "#fff" if a > 0.55 else "var(--ink)"
            lx, hx = BINS[xb]
            html_.append(f"<div class='cell' style='background:rgba(var(--heat),{a:.2f});color:{ink}' "
                         f"data-tip='{e(label)} · info {lx}-{hx}, clickbait {lo}-{hi}: {n:,} items ({100 * n / len(pts):.1f}%)'>"
                         f"{(f'{100 * n / len(pts):.0f}%') if n else ''}</div>")
    html_.append("<div></div>" + "".join(f"<div class='axis'>info {lo}-{hi}</div>" for lo, hi in BINS))
    html_.append("</div><div class='quad'><span>← empty</span><span>nutritious →</span></div></div>")
    return "".join(html_)


CSS = """
:root{--bg:#f6f5f1;--card:#fcfcfb;--ink:#0b0b0b;--ink2:#52514e;--line:#e3e1da;--accent:#2a78d6;--rage:#eb6834;
--c1:#2a78d6;--c2:#eb6834;--c3:#1baf7a;--c4:#eda100;--c5:#e87ba4;--c6:#008300;--c7:#6250d6;--gap:#fcfcfb;
--gA:#1c5cab;--gB:#6da7ec;--gC:#c3c2b7;--gD:#f0a089;--gE:#e34948;--heat:42,120,214;--on-mid:#0b0b0b}
@media (prefers-color-scheme:dark){:root{--bg:#121211;--card:#1a1a19;--ink:#f0efec;--ink2:#c3c2b7;--line:#33332f;--accent:#3987e5;--rage:#d95926;
--c1:#3987e5;--c2:#d95926;--c3:#199e70;--c4:#c98500;--c5:#d55181;--c6:#0ca30c;--c7:#9085e9;--gap:#1a1a19;
--gA:#3987e5;--gB:#256abf;--gC:#5d5c56;--gD:#b5502a;--gE:#e66767;--heat:57,135,229;--on-mid:#ffffff;color-scheme:dark}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,sans-serif}
main{max-width:980px;margin:0 auto;padding:36px 16px 90px}
h1{font-size:32px;line-height:1.15;margin:0 0 6px;letter-spacing:-.02em;text-wrap:balance}
h2{font-size:20px;margin:0 0 2px}h3{font-size:12px;text-transform:uppercase;letter-spacing:.06em;color:var(--ink2);margin:20px 0 8px}
.lede{color:var(--ink2);max-width:68ch;margin:0 0 20px}.muted{color:var(--ink2)}small{display:block;color:var(--ink2);font-size:12px}
section{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:20px 22px;margin:18px 0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:8px 0 4px}
.tile{border:1px solid var(--line);border-radius:12px;padding:12px 14px;background:var(--card)}
.tile b{display:block;font-size:28px;letter-spacing:-.02em;font-variant-numeric:tabular-nums}.tile span{color:var(--ink2);font-size:13px}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;margin:6px 0 14px;color:var(--ink2)}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.row{display:grid;grid-template-columns:190px 1fr;gap:12px;align-items:center;margin:8px 0}
.rowlab{font-size:14px;font-weight:600}.rowlab small{font-weight:400}
.stack{display:flex;gap:2px;height:30px}.seg{min-width:3px;border-radius:2px;display:flex;align-items:center;justify-content:center;cursor:default}
.seg:first-child{border-radius:4px 2px 2px 4px}.seg:last-child{border-radius:2px 4px 4px 2px}
.seg b{font-size:11px;font-weight:600;color:#fff;text-shadow:0 0 3px rgba(0,0,0,.45);font-variant-numeric:tabular-nums}
.seg:hover,.hcol:hover .hbar{filter:brightness(1.12)}
.seg.dark b{color:var(--on-mid);text-shadow:none}
.grid{display:grid;grid-template-columns:auto repeat(5,1fr);gap:3px;font-size:12px;align-items:stretch}
.cell{border-radius:4px;min-height:44px;display:flex;align-items:center;justify-content:center;font-variant-numeric:tabular-nums;cursor:default;border:1px solid var(--line)}
.axis{color:var(--ink2);display:flex;align-items:center;justify-content:center;text-align:center;padding:2px 4px}
.quad{display:flex;justify-content:space-between;font-size:12px;color:var(--ink2);margin:6px 0 0 60px}
.hist{display:grid;grid-template-columns:repeat(11,1fr);gap:4px;height:150px;align-items:end;padding-top:6px}
.hcol{height:100%;display:flex;flex-direction:column;justify-content:flex-end;align-items:stretch;cursor:default}
.hbar{background:var(--rage);border-radius:4px 4px 0 0;min-height:2px}.hcol span{text-align:center;font-size:12px;color:var(--ink2);margin-top:4px;font-variant-numeric:tabular-nums}
.cols{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:18px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top}
th{color:var(--ink2);font-weight:600}td{overflow-wrap:anywhere}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
.pill{display:inline-block;padding:0 8px;border-radius:99px;font-size:12px;background:var(--line);white-space:nowrap}
.private{font-size:13px;color:var(--ink2);border-left:3px solid var(--rage);padding:2px 10px;margin:6px 0 10px}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--bg);font-size:12px;padding:6px 9px;border-radius:7px;opacity:0;transition:opacity .08s;z-index:9;max-width:320px}
details summary{cursor:pointer;color:var(--accent);margin-top:8px}
@media (max-width:620px){.row{grid-template-columns:1fr}}
@media (prefers-reduced-motion:reduce){#tip{transition:none}}
"""

TIP_JS = """
const tip=document.getElementById('tip');
document.addEventListener('mousemove',ev=>{const t=ev.target.closest('[data-tip]');
if(!t){tip.style.opacity=0;return}tip.textContent=t.dataset.tip;tip.style.opacity=1;
const x=Math.min(ev.clientX+14,innerWidth-tip.offsetWidth-8);tip.style.left=x+'px';tip.style.top=(ev.clientY+16)+'px';});
"""


def build_report(items, ig_ads, yt_ads, window, stats):
    start, end = window
    classified = [i for i in items if i["cat"] in CATEGORIES]
    rage = [i["rage"] for i in classified]
    high = [i for i in classified if i["rage"] >= 6]
    by_kind = defaultdict(list)
    for i in items:
        by_kind[i["kind"]].append(i)
    by_platform = defaultdict(list)
    for i in items:
        by_platform[i["platform"]].append(i)

    top_cat, top_share = "n/a", 0
    c_all, t_all = mix(items)
    if t_all:
        top_cat, n = c_all.most_common(1)[0]
        top_share = 100 * n / t_all

    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<meta name="referrer" content="no-referrer"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>My Information Diet</title><style>{CSS}</style></head><body><main>
<h1>Your information diet, {start:%b} {start.day} to {end:%b} {end.day}, {end.year}</h1>
<p class="lede">Everything Instagram and YouTube recorded showing you in this window, sorted into seven kinds of content and scored for rage bait from 0 (neutral) to 10 (pure outrage bait). Built on your computer; only caption and title text was sent out for classification.</p>
<div class="tiles">
<div class="tile"><b>{len(items):,}</b><span>items you were shown</span></div>
<div class="tile"><b>{top_share:.0f}%</b><span>{e(top_cat)}, your biggest category</span></div>
<div class="tile"><b>{(statistics.mean(rage) if rage else 0):.1f}</b><span>average rage-bait score</span></div>
<div class="tile"><b>{(100 * len(high) / len(classified) if classified else 0):.0f}%</b><span>scored 6 or higher</span></div>
<div class="tile"><b>{len(ig_ads) + len(yt_ads):,}</b><span>ads on top of that</span></div>
</div>"""]

    # Mix by source
    out.append("<section><h2>What you were shown, by source</h2>"
               '<p class="muted">Share of classified items in each category. Hover a segment for exact counts.</p>' + legend())
    for kind in ["YouTube videos", "YouTube Music", "Instagram reels & stories", "Instagram posts", "Instagram videos"]:
        if kind in by_kind:
            c, t = mix(by_kind[kind])
            out.append(stacked_bar(c, t, kind, f"{t:,} classified of {len(by_kind[kind]):,}"))
    for plat in ["YouTube", "Instagram"]:
        if plat in by_platform:
            c, t = mix(by_platform[plat])
            out.append(stacked_bar(c, t, f"All {plat}", f"{t:,} items"))
    rows = []
    for kind, its in by_kind.items():
        c, t = mix(its)
        rows.append([e(kind)] + [f"{100 * c.get(cat, 0) / t:.0f}%" if t else "" for cat in CATEGORIES] + [f"{t:,}"])
    out.append("<details><summary>Show as a table</summary>" + table(rows, ["Source"] + CATEGORIES + ["Items"]) + "</details></section>")

    # Nutrition
    graded = [i for i in classified if i.get("grade")]
    if graded:
        info_vals = [i["info"] for i in graded]
        clicky = [i for i in classified if (i.get("click") or 0) >= 6]
        promo = [i for i in classified if (i.get("promo") or 0) >= 0.5]
        junk = [i for i in classified if is_junk(i)]
        out.append(f"""<section><h2>Nutrition</h2>
<p class="muted">Information value asks how much real information or usable skill an item likely gives you, from 0 to 10. Grades: A is 8-10, B 6-7, C 4-5, D 2-3, E 0-1, dropping one grade when clickbait or rage bait is 6 or higher. Junk food means information value of 2 or less with bait of 6 or more.</p>
<div class="tiles">
<div class="tile"><b>{statistics.mean(info_vals):.1f}</b><span>average information value</span></div>
<div class="tile"><b>{100 * sum(v >= 6 for v in info_vals) / len(info_vals):.0f}%</b><span>substantial (6 or higher)</span></div>
<div class="tile"><b>{100 * len(clicky) / len(classified):.0f}%</b><span>clickbait 6 or higher</span></div>
<div class="tile"><b>{100 * len(promo) / len(classified):.0f}%</b><span>selling or promoting something</span></div>
<div class="tile"><b>{100 * len(junk) / len(classified):.0f}%</b><span>junk food</span></div>
</div>
<p class="private">These scores come from captions and titles alone, so they run low: {ceiling_note(graded)}. Short captions score near zero whatever the content is. Read the grades as relative, not as a verdict on each video.</p>
<h3>Grade by source</h3>""" + grade_legend())
        for kind in ["YouTube videos", "YouTube Music", "Instagram reels & stories", "Instagram posts", "Instagram videos"]:
            its = [i for i in by_kind.get(kind, []) if i.get("grade")]
            if its:
                out.append(grade_bar(its, kind, f"{len(its):,} graded"))
        out.append("<h3>Grade by category</h3>" + grade_legend())
        for cat in CATEGORIES:
            its = [i for i in graded if i["cat"] == cat]
            if len(its) >= 10:
                out.append(grade_bar(its, cat, f"{len(its):,} items"))
        out.append('<h3>Information value against clickbait</h3><p class="muted">Each cell is the share of items with that mix. Bottom right is substance without bait; top left is junk food.</p><div class="cols">')
        for plat in ["YouTube", "Instagram"]:
            out.append(bait_info_grid([i for i in classified if i["platform"] == plat], plat))
        out.append("</div>")
        ig_promo = [i for i in promo if i["platform"] == "Instagram"]
        if ig_promo:
            labeled = sum(1 for i in ig_promo if i.get("paid_label"))
            out.append(f"<h3>Promotion and disclosure on Instagram</h3><p>{len(ig_promo):,} Instagram items look promotional, and {labeled:,} of them carry Instagram's paid-partnership label. "
                       "A missing label isn't proof of an undisclosed ad: many are creators promoting their own products, and the classifier only sees the caption.</p>")
        out.append('<h3>Most nutritious and junkiest</h3><div class="private">Private: titles and accounts.</div><div class="cols">')
        best = sorted(graded, key=lambda i: (-(i["info"] or 0), i.get("click") or 0))[:12]
        out.append("<div><h3>Most nutritious</h3>" + table([[f'<span class="pill">{i["info"]}</span>', e(i["title"][:120]), e(i["source"])] for i in best], ["Info", "Title or caption", "Account"]) + "</div>")
        worst_j = sorted(junk, key=lambda i: -max(i.get("click") or 0, i.get("rage") or 0))[:12]
        out.append("<div><h3>Junk food</h3>" + table([[f'<span class="pill">{max(i.get("click") or 0, i["rage"])}</span>', e(i["title"][:120]), e(i["source"])] for i in worst_j], ["Bait", "Title or caption", "Account"]) + "</div>")
        out.append("</div></section>")

    # Weekly trend
    weeks = sorted({(i["when"] - timedelta(days=i["when"].weekday())).date() for i in classified})
    if len(weeks) > 1:
        out.append("<section><h2>Week by week</h2>"
                   '<p class="muted">Instagram\'s posts and videos files only cover the last week, so part of the shift in late November comes from what the export includes, not from what you watched.</p>' + legend())
        for w in weeks:
            its = [i for i in classified if (i["when"] - timedelta(days=i["when"].weekday())).date() == w]
            c, t = mix(its)
            partial = " (partial)" if w + timedelta(days=6) > end.date() or w < start.date() else ""
            out.append(stacked_bar(c, t, f"Week of {w:%b} {w.day}{partial}", f"{t:,} items"))
        out.append("</section>")

    # Rage bait
    out.append("<section><h2>Rage bait</h2>"
               '<p class="muted">How many items scored at each level, from 0 (neutral) to 10 (pure outrage bait). Scores come from five labeled levels mapped onto 0 to 10.</p><div class="cols">')
    for plat in ["YouTube", "Instagram"]:
        vals = [i["rage"] for i in by_platform.get(plat, []) if i["cat"] in CATEGORIES]
        if vals:
            out.append(f"<div><h3>{plat} · average {statistics.mean(vals):.1f}, "
                       f"{100 * sum(v >= 6 for v in vals) / len(vals):.0f}% at 6+</h3>{histogram(vals, plat)}</div>")
    out.append("</div>")
    rc = defaultdict(list)
    for i in classified:
        rc[i["cat"]].append(i["rage"])
    def avg(cat, k):
        vals = [i[k] for i in classified if i["cat"] == cat and i.get(k) is not None]
        return f"{statistics.mean(vals):.1f}" if vals else ""
    out.append("<h3>Averages by category</h3>" + table(
        [[e(cat), f"{len(rc[cat]):,}", avg(cat, "info"), avg(cat, "click"), f"{statistics.mean(rc[cat]):.1f}",
          f"{100 * sum((i.get('promo') or 0) >= 0.5 for i in classified if i['cat'] == cat) / len(rc[cat]):.0f}%"]
         for cat in CATEGORIES if rc[cat]], ["Category", "Items", "Information value", "Clickbait", "Rage bait", "Promotional"]))
    out.append('<h3>Highest-scoring items</h3><div class="private">Private: titles and accounts.</div>')
    worst = sorted(high, key=lambda i: (-i["rage"], -(i["conf"] or 0)))[:25]
    out.append(table([[f'<span class="pill">{i["rage"]}</span>', e(i["title"][:160]), e(i["source"]), e(i["kind"]), e(i["cat"])] for i in worst],
                     ["Score", "Title or caption", "Account", "Source", "Category"]))
    out.append("</section>")

    # Top sources per category
    out.append('<section><h2>Who fills each category</h2><div class="private">Private: the accounts and channels you see most.</div><div class="cols">')
    for cat in CATEGORIES:
        src = Counter(i["source"] for i in classified if i["cat"] == cat and i["source"])
        if src:
            out.append(f"<div><h3>{cat}</h3>" + table([[e(s), f"{n:,}"] for s, n in src.most_common(8)], ["Account or channel", "Items"]) + "</div>")
    out.append("</div></section>")

    # Hour of day
    hours = defaultdict(Counter)
    for i in classified:
        hours[i["when"].hour][i["cat"]] += 1
    out.append("<section><h2>When you see it</h2>" + legend())
    for h in range(24):
        c = hours.get(h, Counter())
        out.append(stacked_bar(c, sum(c.values()), f"{h:02d}:00", f"{sum(c.values()):,} items"))
    out.append("</section>")

    # Method
    out.append(f"""<section><h2>How this was made</h2>
<ul>
<li><b>Sources:</b> Instagram's record of posts, videos and "stories" viewed, and YouTube's watch history, both limited to {start:%b} {start.day} to {end:%b} {end.day}. Instagram's posts and videos files covered only {stats['ig_posts_days']} days even though a month was requested.</li>
<li><b>Instagram "stories" look like Reels.</b> {stats['ig_story_caption_pct']:.0f}% have captions and most come from accounts you don't follow, which fits the Reels feed better than Stories. This is an inference; Meta doesn't say.</li>
<li><b>Skipped:</b> Instagram's Threads file, which duplicates your posts; {len(ig_ads):,} Instagram ads and {len(yt_ads):,} YouTube ads; {stats['yt_removed']:,} removed YouTube videos; {sum(1 for i in items if i['cat'] == NO_TEXT):,} items with no text; {sum(1 for i in items if i['cat'] == FAILED):,} items the classifier couldn't handle.</li>
<li><b>Classifier:</b> OpenAI Decisions API (gpt-6-luna). For each item it picks one of seven categories, rates rage bait, clickbait and information value on five labeled levels each (mapped to 0-10), and estimates whether the item is promotional. It sees only the caption or the video title and channel name, not the video itself, so short or vague captions are guesses. Information value is the weakest of the scores: a plain title can hide a deep video, so it rates the packaging's promise of substance.</li>
<li><b>Counts are exposures, not attention.</b> The exports log that something appeared, not how long you watched.</li>
</ul></section>""")
    out.append(f'<div id="tip" role="tooltip"></div><script>{TIP_JS}</script></main></body></html>')
    return "\n".join(out)


# ---------------------------------------------------------------- main

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instagram")
    ap.add_argument("--youtube")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--out", default="diet_report.html")
    ap.add_argument("--cache", default=str(HERE / "private" / "classification_cache.jsonl"))
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    items, ig_ads, yt_ads, yt_removed = [], [], [], 0
    if args.instagram:
        its, ig_ads = instagram_items(str(Path(args.instagram).expanduser()))
        items += its
    if args.youtube:
        its, yt_ads, yt_removed = youtube_items(Path(args.youtube).expanduser())
        items += its
    if not items:
        sys.exit("No items found.")

    end = max(i["when"] for i in items if i["platform"] == "Instagram") if args.instagram else max(i["when"] for i in items)
    start = end - timedelta(days=args.days)
    items = [i for i in items if start <= i["when"] <= end]
    ig_ads = [a for a in ig_ads if start <= a <= end]
    yt_ads = [a for a in yt_ads if start <= a <= end]

    texts = sorted({i["text"] for i in items if i["text"]})
    cache_path = Path(args.cache).expanduser()
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache = load_cache(cache_path)
    todo = [t for t in texts if key(t) not in cache]

    print(f"Window: {start:%Y-%m-%d} to {end:%Y-%m-%d}")
    for kind, n in sorted(Counter(i["kind"] for i in items).items()):
        print(f"  {kind}: {n:,} items")
    print(f"  ads skipped: Instagram {len(ig_ads):,}, YouTube {len(yt_ads):,}; removed YouTube videos skipped: {yt_removed:,}")
    print(f"  items with no text: {sum(1 for i in items if not i['text']):,}")
    print(f"Unique texts: {len(texts):,}; already classified: {len(texts) - len(todo):,}; to classify: {len(todo):,}")
    est_tokens = len(todo) * 950
    print(f"Estimated cost: ~{est_tokens / 1e6:.1f}M input tokens, about ${est_tokens / 1e6 * 0.10:.2f} at $0.10 per million")
    if args.dry_run:
        return

    if todo:
        try:
            failed = asyncio.run(classify_all(todo, cache, cache_path))
            print(f"Classification finished, {failed} failed")
        except Exception as ex:  # stop cleanly on billing errors; cache keeps progress
            print(f"Stopped: {ex}")

    for i in items:
        label_of(i, cache)

    posts = [i for i in items if i["kind"] in ("Instagram posts", "Instagram videos")]
    stories = [i for i in items if i["kind"] == "Instagram reels & stories"]
    stats = {
        "ig_posts_days": len({i["when"].date() for i in posts}),
        "ig_story_caption_pct": 100 * sum(1 for i in stories if i["text"]) / len(stories) if stories else 0,
        "yt_removed": yt_removed,
    }
    Path(args.out).expanduser().write_text(build_report(items, ig_ads, yt_ads, (start, end), stats), encoding="utf-8")

    classified = [i for i in items if i["cat"] in CATEGORIES]
    print("\nSummary (counts only):")
    for plat in ("YouTube", "Instagram"):
        its = [i for i in classified if i["platform"] == plat]
        if its:
            c = Counter(i["cat"] for i in its)
            mixs = ", ".join(f"{k} {100 * v / len(its):.0f}%" for k, v in c.most_common())
            print(f"  {plat}: {len(its):,} classified. {mixs}. Rage bait avg {statistics.mean(i['rage'] for i in its):.1f}, "
                  f"{100 * sum(i['rage'] >= 6 for i in its) / len(its):.0f}% at 6+")
            g = [i for i in its if i.get("grade")]
            if g:
                gc = Counter(i["grade"] for i in g)
                print(f"    info value avg {statistics.mean(i['info'] for i in g):.1f}; clickbait 6+ {100 * sum((i.get('click') or 0) >= 6 for i in its) / len(its):.0f}%; "
                      f"promotional {100 * sum((i.get('promo') or 0) >= 0.5 for i in its) / len(its):.0f}%; junk {100 * sum(is_junk(i) for i in its) / len(its):.0f}%; "
                      "grades " + " ".join(f"{k} {100 * gc.get(k, 0) / len(g):.0f}%" for k in GRADES))
    print(f"\nReport written to {Path(args.out).expanduser().resolve()} (contains titles and account names; keep it private)")


if __name__ == "__main__":
    main()
