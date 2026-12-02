#!/usr/bin/env python3
"""Refresh the live parts of the profile README.

Reads every non-fork repository owned by the token's user (public and private)
through GitHub's GraphQL API, then:

  * adds up language sizes across all of them and draws a monochrome bar
    (assets/languages-light.svg and assets/languages-dark.svg),
  * rewrites the README between the LANGUAGES and RECENT markers.

Private repositories only ever contribute to the language totals. Their names,
descriptions and dates are never written anywhere.

Standard library only. Usage:
    PROFILE_TOKEN=... python3 scripts/update_profile.py            # write files
    PROFILE_TOKEN=... python3 scripts/update_profile.py --dry-run  # print only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from datetime import datetime
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
CONFIG = ROOT / "config.json"
ASSETS = ROOT / "assets"

API_URL = "https://api.github.com/graphql"

QUERY = """
query($cursor: String) {
  viewer {
    login
    repositories(
      first: 100
      after: $cursor
      ownerAffiliations: OWNER
      isFork: false
      orderBy: {field: PUSHED_AT, direction: DESC}
    ) {
      pageInfo { hasNextPage endCursor }
      nodes {
        name
        url
        isPrivate
        isArchived
        pushedAt
        languages(first: 25, orderBy: {field: SIZE, direction: DESC}) {
          edges { size node { name } }
        }
      }
    }
  }
}
"""

# Monochrome ramps, strongest first. Light ramp sits on GitHub's white page,
# dark ramp on its #0d1117 page. Adjacent steps are kept far apart so the
# segments stay distinct; 2px gaps separate them as well.
PALETTE = {
    "light": {
        "segments": ["#1f2328", "#424a53", "#656d76", "#8c959f", "#afb8c1", "#ccd3da", "#e3e8ec"],
        "text": "#1f2328",
        "muted": "#59636e",
    },
    "dark": {
        "segments": ["#f0f6fc", "#c9d1d9", "#a1a9b2", "#7d8590", "#5a626b", "#3f464f", "#2b3139"],
        "text": "#e6edf3",
        "muted": "#9198a1",
    },
}

FONT = "ui-monospace, SFMono-Regular, 'SF Mono', Menlo, Consolas, 'Liberation Mono', monospace"


# --------------------------------------------------------------------------- data


def load_config() -> dict:
    defaults = {
        "top_languages": 4,
        "exclude_languages": [],
        "exclude_repos": [],
        "recent_count": 4,
        "include_archived_in_recent": False,
    }
    if CONFIG.exists():
        defaults.update(json.loads(CONFIG.read_text(encoding="utf-8")))
        # Repos that must not be named in this public repo (e.g. private ones) come
        # # from the EXCLUDE_REPOS secret as a comma-separated list. Never printed.
    hidden = [n.strip() for n in os.environ.get("EXCLUDE_REPOS", "").split(",") if n.strip()]
    defaults["exclude_repos"] = list(defaults["exclude_repos"]) + hidden
    return defaults


def graphql(token: str, cursor: str | None) -> dict:
    body = json.dumps({"query": QUERY, "variables": {"cursor": cursor}}).encode()
    req = urllib.request.Request(
        API_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "profile-readme-updater",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.load(resp)
    except urllib.error.HTTPError as err:
        detail = err.read().decode(errors="replace")[:300]
        sys.exit(f"GitHub API returned HTTP {err.code}: {detail}")
    except urllib.error.URLError as err:
        sys.exit(f"Could not reach the GitHub API: {err.reason}")
    if payload.get("errors"):
        sys.exit("GitHub API error: " + "; ".join(e.get("message", "?") for e in payload["errors"]))
    return payload["data"]["viewer"]


def fetch_repos(token: str) -> tuple[str, list[dict]]:
    repos, cursor, login = [], None, ""
    while True:
        viewer = graphql(token, cursor)
        login = viewer["login"]
        page = viewer["repositories"]
        repos.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            return login, repos
        cursor = page["pageInfo"]["endCursor"]


def language_totals(repos: list[dict], cfg: dict, login: str) -> list[tuple[str, int]]:
    skip_repos = {r.lower() for r in cfg["exclude_repos"]} | {login.lower()}
    skip_langs = {l.lower() for l in cfg["exclude_languages"]}
    totals: dict[str, int] = {}
    for repo in repos:
        if repo["name"].lower() in skip_repos:
            continue
        for edge in repo["languages"]["edges"]:
            name = edge["node"]["name"]
            if name.lower() in skip_langs:
                continue
            totals[name] = totals.get(name, 0) + edge["size"]
    return sorted(totals.items(), key=lambda kv: kv[1], reverse=True)


def bucket(totals: list[tuple[str, int]], top_n: int) -> list[tuple[str, float]]:
    """Top N languages plus one 'Other' bucket, as percentages summing to 100."""
    grand = sum(size for _, size in totals)
    if grand == 0:
        return []
    shown = totals[:top_n]
    rest = sum(size for _, size in totals[top_n:])
    rows = [(name, 100 * size / grand) for name, size in shown]
    if rest:
        rows.append(("Other", 100 * rest / grand))
    return rows


def recent_public(repos: list[dict], cfg: dict, login: str) -> list[dict]:
    skip = {r.lower() for r in cfg["exclude_repos"]} | {login.lower()}
    picked = []
    for repo in repos:  # already ordered by pushedAt, newest first
        if repo["isPrivate"] or repo["name"].lower() in skip:
            continue
        if repo["isArchived"] and not cfg["include_archived_in_recent"]:
            continue
        picked.append(repo)
        if len(picked) == cfg["recent_count"]:
            break
    return picked


# --------------------------------------------------------------------------- render


def fmt_pct(p: float) -> str:
    return "<1%" if p < 1 else f"{p:.0f}%" if p >= 10 else f"{p:.1f}%"


def render_svg(rows: list[tuple[str, float]], mode: str) -> str:
    pal = PALETTE[mode]
    width, bar_h, gap = 800, 10, 2
    char_w = 7.8  # monospace advance at 13px is ~0.6em
    title = "Language breakdown: " + ", ".join(f"{n} {fmt_pct(p)}" for n, p in rows)

    if not rows:
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="24" '
            f'viewBox="0 0 {width} 24" role="img" aria-label="No language data yet">'
            f'<text x="0" y="16" font-family="{FONT}" font-size="13" fill="{pal["muted"]}">'
            "Language data appears after the first run.</text></svg>\n"
        )

    # Bar segments. Every segment keeps a minimum width so small ones stay visible.
    usable = width - gap * (len(rows) - 1)
    widths = [max(4.0, usable * p / 100) for _, p in rows]
    scale = usable / sum(widths)
    widths = [w * scale for w in widths]

    shapes, x = [], 0.0
    for i, w in enumerate(widths):
        color = pal["segments"][min(i, len(pal["segments"]) - 1)]
        shapes.append(f'<rect x="{x:.2f}" y="0" width="{w:.2f}" height="{bar_h}" fill="{color}"/>')
        x += w + gap

    # Legend, wrapped onto new lines when it runs out of width.
    legend, lx, ly, line_h = [], 0.0, bar_h + 26, 22
    for i, (name, pct) in enumerate(rows):
        color = pal["segments"][min(i, len(pal["segments"]) - 1)]
        label_w = len(name) * char_w
        pct_txt = fmt_pct(pct)
        item_w = 10 + 8 + label_w + 8 + len(pct_txt) * char_w
        if lx > 0 and lx + item_w > width:
            lx, ly = 0.0, ly + line_h
        legend.append(f'<rect x="{lx:.1f}" y="{ly - 9}" width="10" height="10" rx="2" fill="{color}"/>')
        legend.append(
            f'<text x="{lx + 18:.1f}" y="{ly}" fill="{pal["text"]}">{escape(name)}'
            f'<tspan dx="8" fill="{pal["muted"]}">{pct_txt}</tspan></text>'
        )
        lx += item_w + 28

    height = ly + 8
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{escape(title)}">\n'
        f"  <title>{escape(title)}</title>\n"
        f'  <clipPath id="bar"><rect width="{width}" height="{bar_h}" rx="{bar_h / 2}"/></clipPath>\n'
        f'  <g clip-path="url(#bar)">{"".join(shapes)}</g>\n'
        f'  <g font-family="{FONT}" font-size="13">{"".join(legend)}</g>\n'
        "</svg>\n"
    )


def join_words(words: list[str]) -> str:
    if len(words) <= 1:
        return "".join(words)
    return ", ".join(words[:-1]) + " and " + words[-1]


def languages_block(rows: list[tuple[str, float]]) -> str:
    alt = "Language breakdown: " + ", ".join(f"{n} {fmt_pct(p)}" for n, p in rows) if rows else "Language breakdown"
    picture = (
        "<picture>\n"
        '  <source media="(prefers-color-scheme: dark)" srcset="assets/languages-dark.svg">\n'
        f'  <img src="assets/languages-light.svg" alt="{escape(alt)}" width="800">\n'
        "</picture>"
    )
    named = [n for n, _ in rows if n != "Other"][:3]
    if not named:
        return picture
    line = f"Most of my code, across public and private repositories, is in {join_words(named)}."
    return f"{picture}\n\n{line}"


def recent_block(recent: list[dict]) -> str:
    if not recent:
        return "Recently active: nothing public yet."
    parts = []
    for repo in recent:
        when = datetime.fromisoformat(repo["pushedAt"].replace("Z", "+00:00"))
        parts.append(f"[{repo['name']}]({repo['url']}) <sub>{when:%b} {when.day}</sub>")
    # No "updated on" date here on purpose: a date would change every run and
    # force a commit even when nothing else did.
    return (
        "Recently active: " + " · ".join(parts) + "\n\n"
        "<sub>This section is kept current by a GitHub Action in this repository.</sub>"
    )


def replace_between(text: str, marker: str, content: str) -> str:
    pattern = re.compile(
        rf"(<!-- {marker}:START -->)(.*?)(<!-- {marker}:END -->)", re.DOTALL
    )
    if not pattern.search(text):
        sys.exit(f"README is missing the <!-- {marker}:START --> / <!-- {marker}:END --> markers.")
    return pattern.sub(lambda m: f"{m.group(1)}\n{content}\n{m.group(3)}", text, count=1)


# --------------------------------------------------------------------------- main


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print results, write nothing")
    parser.add_argument("--from-json", type=Path, help="use saved API data instead of calling GitHub (testing)")
    args = parser.parse_args()

    cfg = load_config()
    if args.from_json:
        saved = json.loads(args.from_json.read_text(encoding="utf-8"))
        login, repos = saved["login"], saved["repos"]
    else:
        token = os.environ.get("PROFILE_TOKEN")
        if not token:
            sys.exit("PROFILE_TOKEN is not set.")
        login, repos = fetch_repos(token)

    rows = bucket(language_totals(repos, cfg, login), cfg["top_languages"])
    recent = recent_public(repos, cfg, login)

    print(f"{len(repos)} repositories read for {login}")
    for name, pct in rows:
        print(f"  {name:<20} {fmt_pct(pct):>5}")
    print("Recent:", ", ".join(r["name"] for r in recent) or "none")

    if args.dry_run:
        return

    ASSETS.mkdir(exist_ok=True)
    for mode in ("light", "dark"):
        (ASSETS / f"languages-{mode}.svg").write_text(render_svg(rows, mode), encoding="utf-8")

    text = README.read_text(encoding="utf-8")
    text = replace_between(text, "LANGUAGES", languages_block(rows))
    text = replace_between(text, "RECENT", recent_block(recent))
    README.write_text(text, encoding="utf-8")
    print("README and SVGs updated.")


if __name__ == "__main__":
    main()
