"""Fetch the latest Spotify figures from kworb.net and write the quiz data files.

Runs nightly in GitHub Actions. If anything looks wrong (site down, layout changed,
too few rows), it exits with an error and leaves the existing data untouched.
"""
import csv
import json
import re
import sys
import urllib.request
from datetime import date
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "site" / "data"
META = ROOT / "meta"
UA = "music-quiz-nightly/1.0 (+https://github.com/tommyg-beep/music-quiz)"
MAX_ARTISTS = 500
MAX_SONGS = 500


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


class Rows(HTMLParser):
    """Collects table rows as lists of cell texts."""

    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.row is not None and self.cell is not None:
            self.row.append(" ".join("".join(self.cell).split()))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            if self.row:
                self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


NUM = re.compile(r"^\d{1,3}(,\d{3})+$|^\d+$")


def rows_with_value(html):
    """Yield (text cell, first big number after it) for each data row."""
    p = Rows()
    p.feed(html)
    for row in p.rows:
        for i, c in enumerate(row):
            if c and not NUM.match(c) and re.search(r"[^\W\d_]", c):
                for later in row[i + 1:]:
                    if NUM.match(later):
                        v = int(later.replace(",", ""))
                        if v >= 1000:
                            yield c, v
                        break
                break


def norm(s):
    s = s.lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.split(r" - |\bfeat\.|\bft\.", s)[0]
    return re.sub(r"[^0-9a-z\u00c0-\u024f]+", "", s)


def main():
    exclude = {norm(x) for x in (META / "exclude.txt").read_text("utf8").splitlines() if x.strip()}
    genres = {norm(r["artist"]): r["genre"] for r in csv.DictReader(open(META / "artist-genres.csv", encoding="utf8"))}
    meta = list(csv.DictReader(open(META / "song-meta.csv", encoding="utf8")))
    by_pair = {(norm(m["artist"]), norm(m["title"])): m for m in meta}
    titles = {}
    for m in meta:
        titles.setdefault(norm(m["title"]), []).append(m)

    artists, seen = [], set()
    for name, v in rows_with_value(fetch("https://kworb.net/spotify/listeners.html")):
        k = norm(name)
        if not k or k in exclude or k in seen:
            continue
        seen.add(k)
        artists.append({"n": name, "v": v, "g": genres.get(k, "")})
        if len(artists) >= MAX_ARTISTS:
            break

    songs, seen = [], set()
    for text, v in rows_with_value(fetch("https://kworb.net/spotify/songs.html")):
        if " - " not in text:
            continue
        a, t = text.split(" - ", 1)
        ka, kt = norm(a), norm(t)
        if ka in exclude or "whitenoise" in kt or (ka, kt) in seen:
            continue
        seen.add((ka, kt))
        m = by_pair.get((ka, kt)) or (titles[kt][0] if len(titles.get(kt, [])) == 1 else None)
        songs.append({"a": a, "t": t, "v": v, "y": int(m["year"]) if m else 0, "g": m["genre"] if m else ""})
        if len(songs) >= MAX_SONGS:
            break

    # Sanity checks: refuse to overwrite good data with something broken.
    problems = []
    if len(artists) < 200:
        problems.append(f"only {len(artists)} artists parsed")
    if len(songs) < 200:
        problems.append(f"only {len(songs)} songs parsed")
    if artists and artists[0]["v"] < 30_000_000:
        problems.append(f"top artist has only {artists[0]['v']} listeners")
    if songs and songs[0]["v"] < 1_000_000_000:
        problems.append(f"top song has only {songs[0]['v']} streams")
    if problems:
        print("Not updating:", "; ".join(problems), file=sys.stderr)
        sys.exit(1)

    today = date.today().isoformat()
    for name, key, rows in (("artists", "artists", artists), ("songs", "songs", songs)):
        (DATA / f"{name}.json").write_text(
            json.dumps({"updated": today, "source": "kworb.net", key: rows}, ensure_ascii=False, separators=(",", ":")),
            "utf8",
        )
    dated = sum(1 for s in songs if s["y"])
    print(f"Updated {len(artists)} artists and {len(songs)} songs ({dated} with release year).")
    print("Top artist:", artists[0]["n"], artists[0]["v"], "| Top song:", songs[0]["a"], "-", songs[0]["t"], songs[0]["v"])


if __name__ == "__main__":
    main()
