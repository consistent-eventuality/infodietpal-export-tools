#!/usr/bin/env python3
"""Information Nutrition Label: the product view of your diet report.

One page that leads with a verdict, explains the three most surprising facts,
separates what you follow from what was pushed at you, and ends in specific
actions. Uses the classifications already cached by diet_report.py, so it makes
no API calls of its own.

Usage:
    ~/code/.venv/bin/python -I diet_product.py --instagram ZIP --youtube WATCH_HISTORY_HTML \
        --subscriptions SUBSCRIPTIONS_CSV --out ~/Desktop/info_nutrition_label.html [--redact]

--redact replaces account names and titles with placeholders, for sharing a
screenshot of the layout. The terminal prints counts only.
"""
import argparse
import csv
import html
import json
import random
import statistics
import sys
from collections import Counter, defaultdict
from datetime import timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import diet_report as dr  # noqa: E402
import instagram_report as ig  # noqa: E402

GROUPS = ["High quality", "Okay", "Low quality"]
GROUP_HELP = {
    "High quality": "Real information or a usable skill (information value 4+), without bait.",
    "Okay": "Entertainment, social posts, headlines and quick tips. Not much information, but no bait or hard sell.",
    "Low quality": "Clickbait or rage bait with little information behind it, or a sales pitch.",
}
# Ordered quality, so a diverging pair with a neutral middle, not categorical hues.
GROUP_VAR = {"High quality": "--hi", "Okay": "--mid", "Low quality": "--lo"}
DEFAULT_TARGETS = {"High quality": 25, "Okay": 65, "Low quality": 10}
TARGET_KIND = {"High quality": "at least", "Okay": "about", "Low quality": "at most"}
SESSION_GAP = timedelta(minutes=15)


def food_group(i):
    if i.get("info") is None:
        return None
    bait = max(i.get("click") or 0, i.get("rage") or 0)
    if bait >= 6 and i["info"] <= 3:
        i["low_why"] = "bait"
        return "Low quality"
    if (i.get("promo") or 0) >= 0.6 and i["info"] < 4:
        i["low_why"] = "selling"
        return "Low quality"
    if i["info"] >= 4:
        return "High quality"
    return "Okay"


def e(s):
    return html.escape(str(s if s is not None else ""))


def pct(n, d):
    return 100 * n / d if d else 0


def load(args):
    ig_items, ig_ads = dr.instagram_items(str(Path(args.instagram).expanduser()))
    yt_items, yt_ads, _ = dr.youtube_items(Path(args.youtube).expanduser())
    end = max(i["when"] for i in ig_items)
    start = end - timedelta(days=args.days)
    items = [i for i in ig_items + yt_items if start <= i["when"] <= end]
    ads = [a for a in ig_ads + yt_ads if start <= a <= end]

    cache = dr.load_cache(Path(args.cache).expanduser())
    for i in items:
        dr.label_of(i, cache)
        i["group"] = food_group(i)

    following = set()
    ex = ig.Export(str(Path(args.instagram).expanduser()))
    for r in ig.records(ex.load("followers_and_following/following.json")):
        u = ig.username_from(r["title"]) or ig.username_from(r["f"].get("value")) or ig.username_from(r["f"].get("href"))
        if u:
            following.add(u)
    subs = set()
    if args.subscriptions:
        with open(Path(args.subscriptions).expanduser(), newline="", encoding="utf-8") as f:
            subs = {row.get("Channel Id", "").strip() for row in csv.DictReader(f)}
    for i in items:
        if i["platform"] == "Instagram":
            i["followed"] = bool(i["source"]) and i["source"].lower() in following
        else:
            i["followed"] = bool(i.get("source_id")) and i["source_id"] in subs
    return items, ads, (start, end), len(following), len(subs)


def redact(items):
    names = {}
    for i in items:
        if i["source"]:
            names.setdefault(i["source"], f"account {len(names) + 1}")
            i["source"] = names[i["source"]]
        i["title"] = "[title hidden]"


# ---------------------------------------------------------------- analysis

def analyze(items, ads, window):
    start, end = window
    g = [i for i in items if i["group"]]
    a = {"n": len(items), "graded": len(g), "ads": len(ads), "days": (end - start).days or 1}
    a["groups"] = Counter(i["group"] for i in g)
    a["low_why"] = Counter(i["low_why"] for i in g if i["group"] == "Low quality")
    a["by_platform"] = {p: [i for i in g if i["platform"] == p] for p in ("Instagram", "YouTube")}
    a["followed"] = {p: ([i for i in its if i["followed"]], [i for i in its if not i["followed"]])
                     for p, its in a["by_platform"].items()}

    # Sessions across both platforms: a gap of 15+ minutes starts a new one.
    times = sorted(i["when"] for i in items)
    sessions, cur = [], [times[0]] if times else []
    for t in times[1:]:
        if t - cur[-1] > SESSION_GAP:
            sessions.append(cur)
            cur = [t]
        else:
            cur.append(t)
    if cur:
        sessions.append(cur)
    a["sessions"] = sessions
    a["late"] = [s for s in sessions if s[0].hour < 5]

    # Per-platform sessions, for binge structure and drift within a session
    a["binge"] = {}
    for plat, its in a["by_platform"].items():
        its = sorted(its, key=lambda i: i["when"])
        ps, cur = [], []
        for i in its:
            if cur and i["when"] - cur[-1]["when"] > SESSION_GAP:
                ps.append(cur)
                cur = []
            cur.append(i)
        if cur:
            ps.append(cur)
        in_long = sum(len(x) for x in ps if len(x) >= 100)
        early = [i for x in ps for i in x[:10]]
        late_items = [i for x in ps for i in x[100:]]
        low = lambda xs: pct(sum(i["group"] == "Low quality" for i in xs), len(xs))
        a["binge"][plat] = {"sessions": len(ps), "long_share": pct(in_long, len(its)),
                            "low_early": low(early), "low_late": low(late_items), "late_n": len(late_items)}

    # Concentration
    a["top_share"] = {}
    for p, its in a["by_platform"].items():
        src = Counter(i["source"] for i in its if i["source"])
        a["top_share"][p] = (pct(sum(n for _, n in src.most_common(10)), len(its)), len(src))

    # Levers
    def ranked(pred, key_group=None, min_items=3):
        by = defaultdict(list)
        for i in g:
            if i["source"] and pred(i):
                by[(i["platform"], i["source"])].append(i)
        rows = []
        for (plat, src), its in by.items():
            if len(its) < min_items:
                continue
            bad = sum(1 for i in its if i["group"] == "Low quality") if key_group == "bad" else None
            good = sum(1 for i in its if i["group"] == "High quality") if key_group == "good" else None
            rows.append({"platform": plat, "source": src, "n": len(its), "bad": bad, "good": good,
                         "top": Counter(i["group"] for i in its).most_common(1)[0][0],
                         "cats": Counter(i["cat"] for i in its).most_common(1)[0][0]})
        return rows

    a["mute"] = sorted([r for r in ranked(lambda i: i["followed"], "bad") if r["bad"] >= 2 and r["bad"] / r["n"] >= 0.3],
                       key=lambda r: (-r["bad"], -r["n"]))[:6]
    a["pushed"] = sorted(ranked(lambda i: not i["followed"]), key=lambda r: -r["n"])[:6]
    a["keep"] = sorted([r for r in ranked(lambda i: True, "good", 2) if r["good"] >= 2], key=lambda r: (-r["good"], -r["n"]))[:6]

    ig_promo = [i for i in a["by_platform"]["Instagram"] if (i.get("promo") or 0) >= 0.5]
    a["ig_promo"] = (len(ig_promo), sum(1 for i in ig_promo if i.get("paid_label")))
    return a


def insights(a):
    """Candidate facts, each with a rough surprise weight; the top three lead the page."""
    out = []
    G = a["graded"]
    for plat, (f, n) in a["followed"].items():
        if len(f) >= 20 and len(n) >= 20:
            pf = pct(sum(i["group"] == "High quality" for i in f), len(f))
            pn = pct(sum(i["group"] == "High quality" for i in n), len(n))
            word = "subscriptions" if plat == "YouTube" else "accounts you follow"
            if pf >= 2 * pn and pf - pn >= 10:
                out.append((92, f"On {plat}, <b>{pf:.0f}%</b> of what came from your {word} was high quality, against <b>{pn:.0f}%</b> of everything else.",
                            f"Based on {len(f):,} items from your {word}, so treat it as a signal, not a verdict. What you pick is better than what's picked for you."))
            bf = pct(sum(i["group"] == "Low quality" for i in f), len(f))
            bn = pct(sum(i["group"] == "Low quality" for i in n), len(n))
            if bf >= bn + 8:
                out.append((88, f"On {plat}, <b>{bf:.0f}%</b> of what came from your {word} was low quality, against <b>{bn:.0f}%</b> of what was recommended.",
                            f"Based on {len(f):,} items. Some accounts you follow are selling to you; the mute list below names them."))
    n_promo, labeled = a["ig_promo"]
    if n_promo:
        out.append((min(95, 40 + pct(n_promo - labeled, n_promo) / 2),
                    f"<b>{n_promo:,}</b> Instagram items were selling something. Only <b>{labeled:,}</b> carried a paid-partnership label.",
                    "Many are creators promoting their own products, which needs no label, so this isn't proof of hidden ads."))
    okay = pct(a["groups"]["Okay"], G)
    out.append((okay * 0.6, f"<b>{okay:.0f}%</b> of your feed was okay: entertainment and light posts, with little information but no bait.",
                "That isn't bad on its own. The question is whether it's the share you'd choose."))
    low = pct(a["groups"]["Low quality"], G)
    bait, selling = pct(a["low_why"]["bait"], G), pct(a["low_why"]["selling"], G)
    out.append((70 if low >= 15 else 30, f"<b>{low:.0f}%</b> of your feed was low quality: {bait:.0f}% clickbait or rage bait, {selling:.0f}% sales pitches.",
                "More of it is selling than baiting." if selling > bait else "Most of it is bait, which is the part worth cutting first."))
    for plat, b in a["binge"].items():
        if b["long_share"] >= 40:
            drift = ""
            if b["late_n"] >= 200 and b["low_late"] - b["low_early"] >= 3:
                drift = (f" Past the hundredth item, low-quality posts rise from {b['low_early']:.0f}% to {b['low_late']:.0f}% of what you see,"
                         " a small but steady slide.")
            out.append((90, f"<b>{b['long_share']:.0f}%</b> of your {plat} feed was seen in sessions of 100 items or more.",
                        "Most of it isn't quick check-ins. It's long, unbroken scrolls." + drift))
    late = len(a["late"])
    if late:
        out.append((min(70, late * 4), f"You had <b>{late}</b> viewing sessions that started between midnight and 5am.",
                    "Sessions are runs of viewing with no gap longer than 15 minutes."))
    for p, (share, n_src) in a["top_share"].items():
        if n_src > 20 and share >= 25:
            out.append((share * 0.7, f"Ten accounts made up <b>{share:.0f}%</b> of your {p} feed.",
                        f"The rest was spread across {n_src - 10:,} other accounts."))
    return sorted(out, key=lambda x: -x[0])[:3]


def verdict(a):
    G = a["graded"]
    high = pct(a["groups"]["High quality"], G)
    low = pct(a["groups"]["Low quality"], G)
    gap = None
    for plat, (f, n) in a["followed"].items():
        if len(f) >= 50 and len(n) >= 50:  # the headline needs more evidence than a fact card
            pf = pct(sum(i["group"] == "High quality" for i in f), len(f))
            pn = pct(sum(i["group"] == "High quality" for i in n), len(n))
            if pf >= 2 * pn and pf - pn >= 10:
                gap = plat
    first = f"{high:.0f}% high quality, {low:.0f}% low quality"
    if gap:
        return f"{first}, and what the algorithm picks is far worse than what you pick.", high
    binge = max(a["binge"].items(), key=lambda kv: kv[1]["long_share"])
    if binge[1]["long_share"] >= 50:
        return f"{first}, and {binge[1]['long_share']:.0f}% of your {binge[0]} came in scrolls of 100+ items.", high
    return f"{first}.", high


# ---------------------------------------------------------------- rendering

CSS = """
:root{--bg:#f4f4f1;--card:#ffffff;--ink:#121212;--ink2:#55544f;--line:#dedcd5;--rule:#121212;--accent:#2a78d6;
--hi:#2a78d6;--mid:#8a8980;--lo:#e34948;--ok:#0b7a3b;--over:#b3261e;color-scheme:light}
@media (prefers-color-scheme:dark){:root:not([data-theme="light"]){--bg:#111110;--card:#1a1a19;--ink:#f0efec;--ink2:#b9b8ae;--line:#2f2f2c;--rule:#f0efec;--accent:#3987e5;
--hi:#3987e5;--mid:#6b6a64;--lo:#e66767;--ok:#4cc27a;--over:#ff8a80;color-scheme:dark}}
:root[data-theme="dark"]{--bg:#111110;--card:#1a1a19;--ink:#f0efec;--ink2:#b9b8ae;--line:#2f2f2c;--rule:#f0efec;--accent:#3987e5;
--hi:#3987e5;--mid:#6b6a64;--lo:#e66767;--ok:#4cc27a;--over:#ff8a80;color-scheme:dark}
*{box-sizing:border-box}html,body{margin:0;background:var(--bg);color:var(--ink)}
body{font:16px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,sans-serif}
main{max-width:1040px;margin:0 auto;padding-block:40px 100px;padding-left:max(16px,env(safe-area-inset-left,0px));padding-right:max(16px,env(safe-area-inset-right,0px))}
.eyebrow{font-size:12px;letter-spacing:.08em;text-transform:uppercase;color:var(--ink2);font-weight:600}
h1{font-size:clamp(30px,4.6vw,48px);line-height:1.08;letter-spacing:-.025em;margin:8px 0 12px;text-wrap:balance;max-width:20ch}
h2{font-size:24px;letter-spacing:-.015em;margin:0 0 6px;text-wrap:balance}
h3{font-size:12px;letter-spacing:.07em;text-transform:uppercase;color:var(--ink2);margin:22px 0 8px}
p{margin:0 0 12px}.muted{color:var(--ink2)}.small{font-size:13px}
section{margin-top:56px}
.hero{display:grid;grid-template-columns:minmax(0,340px) minmax(0,1fr);gap:40px;align-items:start;margin-top:28px}
@media (max-width:800px){.hero{grid-template-columns:1fr}}
/* Nutrition label: deliberately food-label black rules */
.label{background:var(--card);border:2px solid var(--rule);padding:10px 12px 12px;font-family:"Helvetica Neue",Helvetica,Arial,sans-serif;color:var(--ink)}
.label .t{font-size:34px;font-weight:900;letter-spacing:-.02em;line-height:1;margin:0 0 4px}
.label .serv{font-size:14px;border-bottom:1px solid var(--rule);padding-bottom:6px}
.label .serv b{font-weight:800}
.label .thick{border-top:10px solid var(--rule);margin:6px 0 2px}.label .mid{border-top:5px solid var(--rule);margin:4px 0 2px}
.label .row{display:flex;justify-content:space-between;align-items:baseline;gap:10px;border-top:1px solid var(--rule);padding:3px 0;font-size:14px}
.label .row.first{border-top:0}.label .row .k{font-weight:800}.label .row .k i{display:inline-block;width:9px;height:9px;border-radius:2px;margin-right:6px}
.label .row .k span{font-weight:400}.label .dv{font-weight:800;font-variant-numeric:tabular-nums}
.label .dvh{display:flex;justify-content:flex-end;font-size:12px;font-weight:800;padding-top:2px}
.label .big{display:flex;justify-content:space-between;align-items:baseline;font-weight:900;font-size:22px}
.label .indent{padding-left:16px}.label .foot{font-size:11px;line-height:1.35;border-top:1px solid var(--rule);padding-top:5px;margin-top:4px}
.over{color:var(--over)}.ok{color:var(--ok)}
.facts{display:grid;gap:14px}
.fact{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:16px 18px}
.fact .n{font-size:12px;color:var(--ink2);font-weight:700;letter-spacing:.06em}
.fact p{font-size:19px;line-height:1.35;margin:4px 0 6px;letter-spacing:-.005em}.fact .sub{font-size:14px;color:var(--ink2);margin:0}
.panel{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:22px 24px}
.legend{display:flex;flex-wrap:wrap;gap:6px 16px;font-size:13px;color:var(--ink2);margin:8px 0 12px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px;vertical-align:-1px}
.brow{display:grid;grid-template-columns:200px minmax(0,1fr);gap:14px;align-items:center;margin:10px 0}
@media (max-width:640px){.brow{grid-template-columns:1fr;gap:4px}}
.blab{font-weight:650;font-size:14px}.blab small{display:block;font-weight:400;color:var(--ink2);font-size:12px}
.stack{display:flex;gap:2px;height:34px}.seg{min-width:3px;display:flex;align-items:center;justify-content:center;border-radius:2px;cursor:default}
.seg:first-child{border-radius:4px 2px 2px 4px}.seg:last-child{border-radius:2px 4px 4px 2px}.seg:only-child{border-radius:4px}
.seg b{font-size:12px;color:#fff;text-shadow:0 0 3px rgba(0,0,0,.5);font-variant-numeric:tabular-nums;white-space:nowrap}
.seg:hover{filter:brightness(1.1)}
.two{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,300px),1fr));gap:18px}
.stat{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:14px 0}
.stat div{border:1px solid var(--line);border-radius:12px;padding:12px 14px}.stat b{display:block;font-size:26px;letter-spacing:-.02em;font-variant-numeric:tabular-nums}
.stat span{font-size:13px;color:var(--ink2)}
.lever{border:1px solid var(--line);border-radius:14px;padding:16px 18px;background:var(--card)}
.lever h4{margin:0 0 2px;font-size:16px}.lever .how{font-size:13px;color:var(--ink2);margin-bottom:10px}
.lever ul{list-style:none;margin:0;padding:0}.lever li{display:flex;flex-direction:column;gap:2px;padding:8px 0;border-top:1px solid var(--line);font-size:14px}
.lever li:first-child{border-top:0}.lever li .who{font-weight:600;overflow-wrap:anywhere}.lever li em{font-style:normal;color:var(--ink2);font-size:12px}
.chip{display:inline-block;font-size:11px;padding:1px 7px;border-radius:99px;margin-left:6px;color:#fff;vertical-align:1px}
.targets{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px}
.targets label{display:block;border:1px solid var(--line);border-radius:12px;padding:10px 12px;font-size:13px}
.targets input{width:64px;font:inherit;font-size:18px;font-weight:700;padding:4px 6px;border:1px solid var(--line);border-radius:8px;background:var(--bg);color:var(--ink);margin-top:4px}
.rate{display:grid;gap:10px}
.ritem{border:1px solid var(--line);border-radius:12px;padding:12px 14px;display:grid;gap:8px}
.ritem .q{font-size:15px;overflow-wrap:anywhere}.ritem .meta{font-size:12px;color:var(--ink2)}
.btns{display:flex;flex-wrap:wrap;gap:6px}.btns button{font:inherit;font-size:13px;padding:5px 10px;border-radius:99px;border:1px solid var(--line);background:var(--bg);color:var(--ink);cursor:pointer}
.btns button[aria-pressed="true"]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
.meter{position:sticky;top:env(safe-area-inset-top,0px);z-index:3;background:var(--bg);padding:10px 0;border-bottom:1px solid var(--line);display:flex;gap:18px;flex-wrap:wrap;align-items:center;font-size:14px}
.meter b{font-size:20px;font-variant-numeric:tabular-nums}
.copy{font:inherit;font-size:13px;padding:6px 12px;border-radius:8px;border:1px solid var(--ink);background:var(--ink);color:var(--bg);cursor:pointer}
.share{max-width:420px;background:var(--card);border:2px solid var(--rule);border-radius:18px;padding:20px 22px}
.share .big{font-size:22px;font-weight:800;letter-spacing:-.01em;line-height:1.2;margin:6px 0 12px}
button:focus-visible,input:focus-visible,a:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
#tip{position:fixed;pointer-events:none;background:var(--ink);color:var(--bg);font-size:12px;padding:6px 9px;border-radius:7px;opacity:0;z-index:9;max-width:300px}
details summary{cursor:pointer;color:var(--accent)}a{color:var(--accent)}
@media (prefers-reduced-motion:reduce){*{transition:none!important}}
body::before{content:"";position:fixed;inset:0 0 auto;height:env(safe-area-inset-top,0px);z-index:10;background:var(--bg)}
"""


def group_bar(its, label, sub=""):
    c = Counter(i["group"] for i in its if i["group"])
    t = sum(c.values())
    if not t:
        return ""
    segs = "".join(
        f'<span class="seg" style="flex:{c[g]};background:var({GROUP_VAR[g]})" data-tip="{e(label)} · {g}: {c[g]:,} ({pct(c[g], t):.1f}%)">'
        f'<b>{f"{pct(c[g], t):.0f}%" if pct(c[g], t) >= 7 else ""}</b></span>' for g in GROUPS if c[g])
    return f'<div class="brow"><div class="blab">{e(label)}<small>{e(sub)}</small></div><div class="stack">{segs}</div></div>'


def legend():
    return '<div class="legend">' + "".join(f'<span><i style="background:var({GROUP_VAR[g]})"></i>{g}</span>' for g in GROUPS) + "</div>"


def label_html(a, window):
    start, end = window
    G = a["graded"]
    rows = []
    for g in GROUPS:
        share = pct(a["groups"][g], G)
        rows.append(f'<div class="row" data-group="{g}"><div class="k"><i style="background:var({GROUP_VAR[g]})"></i>{g} <span>{share:.0f}%</span></div>'
                    f'<div class="dv" data-share="{share:.2f}"></div></div>')
        if g == "Low quality":
            for why, name in (("bait", "From clickbait or rage bait"), ("selling", "From sales pitches")):
                rows.append(f'<div class="row indent"><div class="k"><span>{name}</span></div><div>{pct(a["low_why"][why], G):.0f}%</div></div>')
    click = [i for i in a["by_platform"]["Instagram"] + a["by_platform"]["YouTube"] if (i.get("click") or 0) >= 6]
    rage = [i for i in a["by_platform"]["Instagram"] + a["by_platform"]["YouTube"] if (i.get("rage") or 0) >= 6]
    return f"""<div class="label" aria-label="Information nutrition label">
<div class="t">Nutrition Facts</div>
<div class="serv"><b>Serving size</b> 1 month, {start:%b} {start.day} to {end:%b} {end.day}<br><b>{a['n'] / a['days']:.0f} items</b> per day</div>
<div class="thick"></div>
<div class="big"><span>Items shown</span><span>{a['n']:,}</span></div>
<div class="mid"></div>
<div class="dvh">% of your target*</div>
{''.join(rows)}
<div class="mid"></div>
<div class="row first"><div class="k">Clickbait <span>(added sugar)</span></div><div>{pct(len(click), G):.0f}%</div></div>
<div class="row"><div class="k">Rage bait <span>(sodium)</span></div><div>{pct(len(rage), G):.0f}%</div></div>
<div class="row"><div class="k">Ads <span>(not counted above)</span></div><div>{a['ads']:,}</div></div>
<div class="foot">* Compares each quality level's share with the targets you set below. Levels marked "at most" turn red when you go over. Scores come from captions and titles, not the videos themselves.</div>
</div>"""


def lever_list(rows, how_ig, how_yt, metric, chip=True):
    if not rows:
        return '<p class="muted small">Nothing stood out here.</p>'
    li = []
    for r in rows:
        how = how_ig if r["platform"] == "Instagram" else how_yt
        tag = f'<span class="chip" style="background:var({GROUP_VAR[r["top"]]})">mostly {r["top"].lower()}</span>' if chip else ""
        li.append(f'<li><span class="who">{e(r["source"])}{tag}</span>'
                  f'<em>{r["platform"]} · {metric(r)} · {how}</em></li>')
    return "<ul>" + "".join(li) + "</ul>"


def build(items, ads, window, n_following, n_subs, a, seed=11):
    start, end = window
    verdict_text, _ = verdict(a)
    facts = insights(a)
    G = a["graded"]

    # Calibration sample: 20 random classified items with text
    rng = random.Random(seed)
    pool = [i for i in items if i["group"] and i["title"]]
    sample = rng.sample(pool, min(20, len(pool)))
    rate_items = [{"t": i["title"][:220], "src": i["source"], "p": i["platform"], "cat": i["cat"], "grp": i["group"],
                   "info": i["info"]} for i in sample]

    sess = a["sessions"]
    sizes = [len(s) for s in sess]
    longest = max(sess, key=len) if sess else []
    span = (longest[-1] - longest[0]).total_seconds() / 60 if longest else 0

    igf, ign = a["followed"]["Instagram"]
    ytf, ytn = a["followed"]["YouTube"]

    data = json.dumps({"targets": DEFAULT_TARGETS, "kind": TARGET_KIND, "items": rate_items}).replace("</", "<\\/")
    fact_html = "".join(f'<div class="fact"><div class="n">{k + 1:02d}</div><p>{t}</p><p class="sub">{e(sub)}</p></div>'
                        for k, (_, t, sub) in enumerate(facts))

    share_card = f"""<div class="share" id="share">
<div class="eyebrow">My information diet · {start:%b %Y}</div>
<div class="big">{e(verdict_text)}</div>
{group_bar([i for i in items if i['group']], 'Everything', f'{G:,} items')}
<div class="stat" style="margin:10px 0 0"><div><b>{a['n'] / a['days']:.0f}</b><span>items a day</span></div>
<div><b>{a['binge']['Instagram']['long_share']:.0f}%</b><span>of my Instagram seen in 100+ item scrolls</span></div></div>
<p class="small muted" style="margin:10px 0 0">Made from my own Instagram and YouTube data exports · InfoDietPal</p></div>"""

    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<meta name="referrer" content="no-referrer"><title>Information Nutrition Label</title><style>{CSS}</style></head><body><main>
<div class="eyebrow">Your information nutrition label · Instagram + YouTube · {start:%b} {start.day} to {end:%b} {end.day}, {end.year}</div>
<h1>{e(verdict_text)}</h1>
<p class="muted" style="max-width:62ch">We sorted all {a['n']:,} things Instagram and YouTube showed you into high quality, okay and low quality, using only their captions and titles. Here's what stood out, what was yours versus what was pushed at you, and what you can change.</p>
<div class="hero">{label_html(a, window)}<div><h3 style="margin-top:0">Three things worth knowing</h3><div class="facts">{fact_html}</div></div></div>

<section><h2>Your picks versus the algorithm's</h2>
<p class="muted" style="max-width:66ch">Recommendations are most of any modern feed, so the question isn't how much of it the algorithm picks, but how good its picks are. "Your picks" means accounts you follow ({n_following:,} on Instagram) or channels you subscribe to ({n_subs:,} on YouTube). Everything else came from recommendations, Explore, search, autoplay or shares. The exports don't say which.</p>
<div class="panel">{legend()}
{group_bar(ytf, 'YouTube, your picks', f'{len(ytf):,} items from subscriptions')}
{group_bar(ytn, "YouTube, the algorithm's", f'{len(ytn):,} items')}
{group_bar(igf, 'Instagram, your picks', f'{len(igf):,} items from accounts you follow')}
{group_bar(ign, "Instagram, the algorithm's", f'{len(ign):,} items')}
</div></section>

<section><h2>How you watched</h2>
<p class="muted" style="max-width:66ch">A session is a run of viewing with no gap over 15 minutes, across both apps. Length is measured from the first item to the last, so it's an estimate, not screen time.</p>
<div class="stat"><div><b>{len(sess):,}</b><span>sessions in {a['days']} days</span></div>
<div><b>{statistics.median(sizes) if sizes else 0:.0f}</b><span>items in a typical session</span></div>
<div><b>{len(longest):,}</b><span>items in your longest session, over {span:.0f} minutes on {longest[0]:%b} {longest[0].day if longest else ''}</span></div>
<div><b>{len(a['late'])}</b><span>sessions starting between midnight and 5am</span></div></div>
</section>

<section><h2>Your levers</h2>
<p class="muted" style="max-width:66ch">Three short lists you can act on in a few minutes. Since recommendations fill most of your feed, telling the apps what you don't want does more than pruning follows.</p>
<div class="two">
<div class="lever"><h4>Tell the app "not interested"</h4><div class="how">Accounts you don't follow that the apps showed you most.</div>
{lever_list(a['pushed'], 'tap "Not interested"', 'choose "Don\'t recommend channel"', lambda r: f"{r['n']} items")}</div>
<div class="lever"><h4>Mute or unfollow</h4><div class="how">Accounts you follow where at least 30% of posts were low quality.</div>
{lever_list(a['mute'], 'mute or unfollow', 'unsubscribe', lambda r: f"{r['bad']} of {r['n']} low quality")}</div>
<div class="lever"><h4>Keep these</h4><div class="how">Sources that most often gave you something high quality.</div>
{lever_list(a['keep'], 'keep following', 'stay subscribed', lambda r: f"{r['good']} of {r['n']} high quality", chip=False)}</div>
</div></section>

<section><h2>Set your own targets</h2>
<p class="muted" style="max-width:66ch">There's no official daily value for information. Set the share you'd want for each level and the label above updates. Your targets are saved only in this browser.</p>
<div class="targets" id="targets"></div></section>

<section><h2>Check our work</h2>
<p class="muted" style="max-width:66ch">The classifier only reads captions and titles, so it will be wrong sometimes. Rate these 20 random items to see how often. When you're done, copy the results. They contain counts only, never titles.</p>
<div class="meter"><span>Rated <b id="m-n">0</b>/{len(rate_items)}</span><span>Category right <b id="m-cat">–</b></span><span>Quality right <b id="m-grp">–</b></span>
<button class="copy" id="copy" type="button">Copy results</button><span id="copied" class="small muted" aria-live="polite"></span></div>
<div class="rate" id="rate"></div></section>

<section><h2>Share card</h2>
<p class="muted">No account names or titles. Take a screenshot to share it.</p>{share_card}</section>

<section class="small muted"><h2 style="font-size:18px;color:var(--ink)">How this was made</h2>
<p>Built on your computer from your Instagram and YouTube data exports. Only caption and title text was sent to OpenAI's Decisions API, with @usernames and links removed, to score category, information value, clickbait, rage bait and promotion. Quality levels: <b>Low quality</b> is clickbait or rage bait of 6+ with information value of 3 or less, or promotional (60%+ likely) with information value under 4. <b>High quality</b> is information value 4+ without that. <b>Okay</b> is everything else. Instagram's posts and videos files covered only the last week. Its "stories" file looks mostly like Reels. Its Threads file duplicated posts, so we skipped it. Counts are things shown to you, not time spent. For every chart and table, see the <a href="diet_report.html">full breakdown</a>.</p></section>

<div id="tip" role="tooltip"></div>
<script id="data" type="application/json">{data}</script>
<script>{JS}</script>
</main></body></html>"""]
    return "\n".join(out), rate_items


JS = r"""
const D = JSON.parse(document.getElementById('data').textContent);
const GROUPS = Object.keys(D.targets);
const store = {get(k, d){try{const v = localStorage.getItem(k); return v ? JSON.parse(v) : d}catch(e){return d}},
               set(k, v){try{localStorage.setItem(k, JSON.stringify(v))}catch(e){}}};

// Targets and % of target on the label
const targets = Object.assign({}, D.targets, store.get('idp-targets', {}));
function paintLabel(){
  document.querySelectorAll('.label .row[data-group]').forEach(row => {
    const g = row.dataset.group, cell = row.querySelector('.dv');
    const share = parseFloat(cell.dataset.share), t = Math.max(1, targets[g]);
    const p = Math.round(100 * share / t), kind = D.kind[g];
    cell.textContent = p + '%';
    cell.className = 'dv ' + ((kind === 'at most' && p > 100) || (kind === 'at least' && p < 100) ? 'over' : 'ok');
  });
}
const tbox = document.getElementById('targets');
GROUPS.forEach(g => {
  const id = 't-' + g.replace(/\s/g, '');
  const l = document.createElement('label');
  l.innerHTML = `<span>${g}, ${D.kind[g]}</span><br><input id="${id}" type="number" min="0" max="100" step="1" value="${targets[g]}"> %`;
  l.querySelector('input').addEventListener('input', ev => {
    const v = Math.max(0, Math.min(100, parseInt(ev.target.value || '0', 10)));
    targets[g] = v; store.set('idp-targets', targets); paintLabel();
  });
  tbox.appendChild(l);
});
paintLabel();

// Rating
const ratings = store.get('idp-ratings', {});
const box = document.getElementById('rate');
function esc(s){return String(s).replace(/[&<>"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]))}
D.items.forEach((it, k) => {
  const r = ratings[k] || {};
  const div = document.createElement('div'); div.className = 'ritem';
  div.innerHTML = `<div class="q">${esc(it.t)}</div><div class="meta">${esc(it.p)} · ${esc(it.src || 'unknown account')} · we said <b>${esc(it.cat)}</b>, <b>${esc(it.grp)}</b></div>
    <div class="btns" data-k="${k}" data-f="cat"><span class="small muted">Category:</span><button type="button" data-v="1">Right</button><button type="button" data-v="0">Wrong</button></div>
    <div class="btns" data-k="${k}" data-f="grp"><span class="small muted">Quality:</span><button type="button" data-v="1">Right</button><button type="button" data-v="low">Should be higher</button><button type="button" data-v="high">Should be lower</button></div>`;
  div.querySelectorAll('.btns').forEach(b => b.querySelectorAll('button').forEach(btn => btn.setAttribute('aria-pressed', String(r[b.dataset.f] === btn.dataset.v))));
  box.appendChild(div);
});
box.addEventListener('click', ev => {
  const btn = ev.target.closest('button'); if (!btn) return;
  const b = btn.parentElement, k = b.dataset.k, f = b.dataset.f;
  ratings[k] = ratings[k] || {}; ratings[k][f] = btn.dataset.v; store.set('idp-ratings', ratings);
  b.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', String(x === btn)));
  meter();
});
function summary(){
  const vals = Object.values(ratings);
  const cat = vals.filter(r => r.cat !== undefined), grp = vals.filter(r => r.grp !== undefined);
  return {rated: vals.length, of: D.items.length,
    category_right: cat.filter(r => r.cat === '1').length, category_rated: cat.length,
    group_right: grp.filter(r => r.grp === '1').length, group_rated: grp.length,
    quality_should_be_higher: grp.filter(r => r.grp === 'low').length,
    quality_should_be_lower: grp.filter(r => r.grp === 'high').length};
}
function meter(){
  const s = summary();
  document.getElementById('m-n').textContent = s.rated;
  document.getElementById('m-cat').textContent = s.category_rated ? Math.round(100 * s.category_right / s.category_rated) + '%' : '–';
  document.getElementById('m-grp').textContent = s.group_rated ? Math.round(100 * s.group_right / s.group_rated) + '%' : '–';
}
meter();
document.getElementById('copy').addEventListener('click', () => {
  const text = JSON.stringify(summary());
  const done = m => document.getElementById('copied').textContent = m;
  navigator.clipboard && navigator.clipboard.writeText(text).then(() => done('Copied.'), () => done(text)) || done(text);
});

// Tooltips
const tip = document.getElementById('tip');
document.addEventListener('mousemove', ev => {
  const t = ev.target.closest('[data-tip]');
  if (!t) { tip.style.opacity = 0; return; }
  tip.textContent = t.dataset.tip; tip.style.opacity = 1;
  tip.style.left = Math.min(ev.clientX + 14, innerWidth - tip.offsetWidth - 8) + 'px';
  tip.style.top = (ev.clientY + 16) + 'px';
});
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--instagram", required=True)
    ap.add_argument("--youtube", required=True)
    ap.add_argument("--subscriptions")
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--cache", default=str(HERE / "private" / "classification_cache.jsonl"))
    ap.add_argument("--out", default="info_nutrition_label.html")
    ap.add_argument("--redact", action="store_true")
    args = ap.parse_args()

    items, ads, window, n_following, n_subs = load(args)
    if args.redact:
        redact(items)
    a = analyze(items, ads, window)
    page, _ = build(items, ads, window, n_following, n_subs, a)
    Path(args.out).expanduser().write_text(page, encoding="utf-8")

    # Counts-only summary
    G = a["graded"]
    print("Verdict:", verdict(a)[0])
    print("Quality:", ", ".join(f"{g} {pct(a['groups'][g], G):.0f}%" for g in GROUPS))
    for p, (f, n) in a["followed"].items():
        cf, cn = Counter(i["group"] for i in f), Counter(i["group"] for i in n)
        print(f"{p}: followed {len(f):,} items (high {pct(cf['High quality'], len(f)):.0f}%, low {pct(cf['Low quality'], len(f)):.0f}%), "
              f"not followed {len(n):,} (high {pct(cn['High quality'], len(n)):.0f}%, low {pct(cn['Low quality'], len(n)):.0f}%)")
    sizes = [len(s) for s in a["sessions"]]
    print(f"Sessions: {len(sizes):,}, median {statistics.median(sizes):.0f} items, longest {max(sizes):,} items, late-night {len(a['late'])}")
    print(f"Levers: mute {len(a['mute'])}, pushed {len(a['pushed'])}, keep {len(a['keep'])}")
    print("Binge:", {p: {k: round(v) for k, v in b.items()} for p, b in a["binge"].items()})
    print("Top facts (weights):", [round(w) for w, _, _ in insights(a)])
    print(f"Written to {Path(args.out).expanduser().resolve()}" + (" (redacted)" if args.redact else " (contains names; keep private)"))


if __name__ == "__main__":
    main()
