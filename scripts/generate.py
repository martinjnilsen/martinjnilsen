#!/usr/bin/env python3
"""Refresh the profile README: animated stat SVGs plus the latest blog posts.

Standard library only. Configured through environment variables:
  GH_TOKEN     token that can read the account and org (private repos included)
  GH_LOGIN     the account, e.g. martinjnilsen
  GH_ORG       the org whose work is counted separately, e.g. mjnlab
  FEED_URL     RSS feed for the "latest writing" block
  IGNORE_LANGS comma-separated languages to leave out of langs.svg
  VERBOSE      "true" prints a diagnostics table (counts only, no repo names)
"""
import json
import os
import re
import sys
import urllib.request
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from xml.sax.saxutils import escape

ROOT = Path(__file__).resolve().parent.parent
ASSETS = ROOT / "assets"
README = ROOT / "README.md"
W = 620
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()

CSS = (
    ".e{fill:#1f2328}.t{fill:#1f2328}.m{fill:#59636e}.b{fill:#eff2f5}"
    ".c0{fill:#c8d1da}.c1{fill:#4ac26b}.c2{fill:#2da44e}.c3{fill:#1a7f37}.c4{fill:#0f5323}"
    "@media(prefers-color-scheme:dark){.e{fill:#f0f6fc}.t{fill:#c9d1d9}.m{fill:#8b949e}"
    ".b{fill:#151b23}.c0{fill:#30363d}.c1{fill:#0e4429}.c2{fill:#006d32}.c3{fill:#26a641}"
    ".c4{fill:#39d353}}"
)

QUERY = """
query($login: String!, $from: DateTime!, $to: DateTime!) {
  viewer { login }
  user(login: $login) {
    contributionsCollection(from: $from, to: $to) {
      totalCommitContributions
      restrictedContributionsCount
      totalRepositoriesWithContributedCommits
      contributionCalendar {
        totalContributions
        weeks { contributionDays { contributionCount date weekday } }
      }
    }
    WINDOWS
    repositories(first: 100, isFork: false,
                 ownerAffiliations: [OWNER, ORGANIZATION_MEMBER]) {
      nodes {
        owner { login }
        languages(first: 10, orderBy: {field: SIZE, direction: DESC}) {
          edges { size node { name } }
        }
      }
    }
  }
}
"""


# The split counts days with commits per owner. GitHub returns one contribution
# per repo per day, capped per request, so the year is asked for in 30-day windows.
WINDOW = """w{i}: contributionsCollection(from: "{a}", to: "{b}") {{
      commitContributionsByRepository(maxRepositories: 100) {{
        repository {{ owner {{ login }} isPrivate }}
        contributions(first: 31) {{ totalCount nodes {{ occurredAt }} }}
      }}
    }}"""


# ---------------------------------------------------------------- data

def fetch(login, token):
    now = datetime.now(timezone.utc)
    start, windows = now - timedelta(days=365), []
    while start < now:
        end = min(start + timedelta(days=30), now)
        windows.append(WINDOW.format(i=len(windows), a=start.isoformat(), b=end.isoformat()))
        start = end
    query = QUERY.replace("WINDOWS", "\n    ".join(windows))
    body = json.dumps({"query": query, "variables": {
        "login": login,
        "from": (now - timedelta(days=365)).isoformat(),
        "to": now.isoformat(),
    }}).encode()
    req = urllib.request.Request(
        "https://api.github.com/graphql", body,
        {"Authorization": f"bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.load(r)
        scopes = r.headers.get("X-OAuth-Scopes") or "none (not a classic token)"
    if data.get("errors"):
        sys.exit(f"GraphQL error: {data['errors']}")
    return data["data"]["user"], f"{data['data']['viewer']['login']} ({scopes})"


def summarise(user, login, org, ignore):
    cc = user["contributionsCollection"]
    cal = cc["contributionCalendar"]
    days = [d for w in cal["weeks"] for d in w["contributionDays"]]

    split, commits = {org: set(), "personal": set()}, {}
    for key, window in user.items():
        if not key.startswith("w"):
            continue
        for c in window["commitContributionsByRepository"]:
            owner = c["repository"]["owner"]["login"].lower()
            side = org if owner == org.lower() else "personal"
            split[side].update(n["occurredAt"][:10] for n in c["contributions"]["nodes"])
            kind = f'{side} {"private" if c["repository"]["isPrivate"] else "public"}'
            commits[kind] = commits.get(kind, 0) + c["contributions"]["totalCount"]
    split = {side: len(dates) for side, dates in split.items()}

    langs = {}
    for repo in user["repositories"]["nodes"]:
        if repo["owner"]["login"].lower() not in (login.lower(), org.lower()):
            continue
        edges = [e for e in repo["languages"]["edges"] if e["node"]["name"] not in ignore]
        size = sum(e["size"] for e in edges)
        for e in edges:  # each repo counts once, split by its own language mix
            langs[e["node"]["name"]] = langs.get(e["node"]["name"], 0) + e["size"] / size

    best = max(days, key=lambda d: d["contributionCount"])
    return {
        "total": cal["totalContributions"],
        "days": days,
        "active": sum(d["contributionCount"] > 0 for d in days),
        "best": best,
        "streaks": streaks(days),
        "split": split,
        "commits": dict(sorted(commits.items())),
        "commits_total": cc["totalCommitContributions"],
        "restricted": cc["restrictedContributionsCount"],
        "repos": cc["totalRepositoriesWithContributedCommits"],
        "langs": sorted(langs.items(), key=lambda kv: -kv[1])[:6],
    }


def streaks(days):
    """(current, longest), each as (length, first_date, last_date)."""
    runs, start = [], None
    for i, d in enumerate(days):
        if d["contributionCount"]:
            start = i if start is None else start
        elif start is not None:
            runs.append((start, i - 1))
            start = None
    if start is not None:
        runs.append((start, len(days) - 1))
    as_streak = lambda r: (r[1] - r[0] + 1, days[r[0]]["date"], days[r[1]]["date"])
    longest = as_streak(max(runs, key=lambda r: r[1] - r[0])) if runs else (0, None, None)
    # Today not having a commit yet should not break the current streak.
    alive = runs and runs[-1][1] >= len(days) - 2
    return (as_streak(runs[-1]) if alive else (0, None, None)), longest


def blog_posts(url, n=3):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (compatible; readme-refresh)"})
    with urllib.request.urlopen(req, timeout=20) as r:
        channel = ET.parse(r).getroot().find("channel")
    return [(i.findtext("title").strip(), i.findtext("link").strip(),
             parsedate_to_datetime(i.findtext("pubDate")))
            for i in channel.findall("item")[:n]]


# ---------------------------------------------------------------- drawing

def svg(h, body):
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{h}" '
            f'viewBox="0 0 {W} {h}" font-family="{MONO}"><style>{CSS}</style>{body}</svg>\n')


def text(x, y, s, cls="m", size=11, anchor="start", bold=False):
    weight = ' font-weight="600"' if bold else ""
    return (f'<text x="{x}" y="{y}" class="{cls}" font-size="{size}" '
            f'text-anchor="{anchor}"{weight}>{escape(str(s))}</text>')


def anim(attr, to, delay, dur):
    # Values start at the final state, so viewers without SMIL still see everything.
    k = round(delay / (delay + dur), 3)
    return (f'<animate attributeName="{attr}" values="0;0;{to}" keyTimes="0;{k};1" '
            f'dur="{delay + dur:.2f}s" calcMode="spline" keySplines="0 0 1 1;.2 .7 .3 1" '
            f'fill="freeze"/>')


def fade(delay, inner, dur=0.5):
    return f'<g>{anim("opacity", 1, delay, dur)}{inner}</g>'


def wipe(cid, h, delay, dur, inner):
    """Reveal `inner` from left to right."""
    return (f'<clipPath id="{cid}"><rect width="{W}" height="{h}">'
            f'{anim("width", W, delay, dur)}</rect></clipPath>'
            f'<g clip-path="url(#{cid})">{inner}</g>')


def short(iso):
    d = date.fromisoformat(iso)
    return f"{MONTHS[d.month - 1]} {d.day}"


def draw_stats(s):
    weeks = [s["days"][i:i + 7] for i in range(0, len(s["days"]), 7)]
    sums = [sum(d["contributionCount"] for d in w) for w in weeks]
    peak = max(sums) or 1
    step = W / len(sums)
    bars = "".join(
        f'<rect x="{i * step + 1:.1f}" width="{step - 2:.1f}" height="{max(2, 44 * v / peak):.1f}" '
        f'rx="1.5" class="{"c3" if v else "c0"}">{anim("height", round(max(2, 44 * v / peak), 1), 0.4 + i * 0.012, 0.6)}</rect>'
        for i, v in enumerate(sums))
    b = s["best"]
    return svg(150,
        fade(0.05, text(0, 50, f'{s["total"]:,}', "e", 52, bold=True)
                   + text(0, 72, "contributions in the last year"))
        + fade(0.2, text(W, 30, s["active"], "e", 19, "end", True)
                    + text(W, 47, "active days", anchor="end"))
        + fade(0.3, text(W, 70, b["contributionCount"], "e", 19, "end", True)
                    + text(W, 87, f'busiest day · {short(b["date"])}', anchor="end"))
        + f'<g transform="translate(0 148) scale(1 -1)">{bars}</g>')


def draw_streak(s):
    def col(x, label, st, delay, anchor):
        n, a, z = st
        span = f"{short(a)} to {short(z)}" if n else "starts with the next commit"
        return fade(delay, text(x, 26, f'{n} day{"s" * (n != 1)}', "e", 19, anchor, True)
                           + text(x, 44, label, "t", 11, anchor)
                           + text(x, 60, span, "m", 10, anchor))
    cur, best = s["streaks"]
    return svg(70, col(0, "current streak", cur, 0.1, "start")
                   + col(W, "longest streak", best, 0.25, "end"))


def draw_split(s, org):
    (a_name, a), (b_name, b) = s["split"].items()
    total = (a + b) or 1
    wa = round(W * a / total, 1)
    pct = lambda v: f"{round(100 * v / total)}% · {v} day{'s' * (v != 1)}"
    bar = (f'<clipPath id="pill"><rect width="{W}" height="10" rx="5"/></clipPath>'
           f'<g clip-path="url(#pill)"><rect width="{W}" height="10" class="c2"/>'
           f'<rect width="{wa}" height="10" class="c4"/></g>')
    return svg(70,
        f'<g transform="translate(0 6)">{wipe("s", 10, 0.2, 1.1, bar)}</g>'
        + fade(0.5, text(0, 40, f"{a_name} {pct(a)}", "t", 11)
                    + text(W, 40, f"{b_name} {pct(b)}", "t", 11, "end")
                    + text(0, 62, "days with at least one commit, last 12 months", "m", 10)))


def draw_langs(s):
    rows, total = s["langs"], sum(v for _, v in s["langs"]) or 1
    top = rows[0][1] if rows else 1
    out = ""
    for i, (name, size) in enumerate(rows):
        y, w = 8 + i * 22, round(440 * size / top, 1)
        out += fade(0.1 + i * 0.06, text(0, y + 9, name.lower(), "t", 11)
                    + text(W, y + 9, f"{100 * size / total:.1f}%", "m", 11, "end"))
        out += (f'<rect x="120" y="{y}" width="{w}" height="10" rx="2" '
                f'class="c{4 - min(i, 3)}">{anim("width", w, 0.3 + i * 0.08, 0.9)}</rect>')
    return svg(len(rows) * 22 + 6, out)


def draw_year(s):
    marks = "·-+*#"
    peak = max(d["contributionCount"] for d in s["days"]) or 1
    lvl = lambda v: 0 if not v else min(4, 1 + int(3.999 * (v / peak) ** 0.5))
    cells = [""] * len(marks)
    labels, week, cell = "", 0, W / 53
    for i, d in enumerate(s["days"]):
        week += i > 0 and d["weekday"] == 0
        x, y = round(4 + week * cell, 1), 12 + d["weekday"] * 13
        cells[lvl(d["contributionCount"])] += f'<text x="{x}" y="{y}">{marks[lvl(d["contributionCount"])]}</text>'
        if d["date"].endswith("-01"):
            labels += text(x, 112, MONTHS[int(d["date"][5:7]) - 1], "m", 10)
    grid = "".join(f'<g class="c{i}" font-size="11">{c}</g>' for i, c in enumerate(cells) if c)
    legend = text(W - 86, 134, "less", "m", 10, "end") + text(W, 134, "more", "m", 10, "end")
    legend += "".join(f'<text x="{W - 80 + i * 10}" y="134" class="c{i}" font-size="11">{m}</text>'
                      for i, m in enumerate(marks))
    return svg(140, wipe("y", 140, 0.2, 1.6, grid + labels) + fade(1.6, legend))


# ---------------------------------------------------------------- output

def write_blog(posts):
    clean = lambda t: t.replace("[", "").replace("]", "")
    block = "\n".join(f"- [{clean(t)}]({u}) <samp>({MONTHS[d.month - 1]} {d.year})</samp>"
                      for t, u, d in posts)
    md = README.read_text()
    new = re.sub(r"(<!-- BLOG:START -->\n).*?(\n?<!-- BLOG:END -->)",
                 lambda m: m[1] + block + "\n" + m[2].lstrip("\n"), md, flags=re.S)
    README.write_text(new)


def render(s, org):
    ASSETS.mkdir(exist_ok=True)
    for name, out in {
        "stats": draw_stats(s), "streak": draw_streak(s), "split": draw_split(s, org),
        "langs": draw_langs(s), "year": draw_year(s),
    }.items():
        ET.fromstring(out)  # refuse to write broken XML
        (ASSETS / f"{name}.svg").write_text(out)


def report(s, token, verbose, ignore):
    """One line by default; a table with VERBOSE. Actions logs can be public: counts only."""
    split = " / ".join(f"{k} {v}" for k, v in s["split"].items())
    print(f"{token} · {s['total']} contributions · {s['active']} active days · "
          f"split {split} days · {s['restricted']} hidden")
    if not verbose:
        return
    total = sum(v for _, v in s["langs"]) or 1
    rows = [
        ("token", token),
        ("contributions", f"{s['total']} in the last year, {s['active']} active days"),
        ("hidden from token", f"{s['restricted']} (should be 0)"),
        ("commits", f"{s['commits_total']} across {s['repos']} repos"),
        *((f"  {k}", v) for k, v in s["commits"].items()),
        ("split in days", split),
        ("streaks", f"current {s['streaks'][0][0]}, longest {s['streaks'][1][0]}"),
        ("busiest day", f"{s['best']['date']} ({s['best']['contributionCount']})"),
        ("languages", ""),
        *((f"  {n}", f"{100 * v / total:.1f}%") for n, v in s["langs"]),
        ("  ignored", ", ".join(sorted(ignore)) or "nothing"),
    ]
    width = max(len(k) for k, _ in rows)
    print("\n".join(f"  {k.ljust(width)}  {v}" for k, v in rows))


def main():
    env = os.environ
    login, org = env["GH_LOGIN"], env.get("GH_ORG", "mjnlab")
    ignore = {l.strip() for l in env.get("IGNORE_LANGS", "Jupyter Notebook").split(",") if l.strip()}
    user, token = fetch(login, env["GH_TOKEN"])
    s = summarise(user, login, org, ignore)
    report(s, token, env.get("VERBOSE", "").lower() == "true", ignore)
    render(s, org)
    if env.get("FEED_URL"):
        try:
            write_blog(blog_posts(env["FEED_URL"]))
        except Exception as e:  # a blog hiccup should not block the stats
            print(f"blog feed skipped: {e}", file=sys.stderr)


if __name__ == "__main__":
    main()
