"""Fetch the latest Spotify figures from kworb.net and write the quiz data files.

Runs nightly in GitHub Actions. If anything looks wrong (site down, layout changed,
too few rows), it exits with an error and leaves the existing data untouched.

Genres come from three places, in this order of priority:
  1. meta/song-meta.csv (songs) and meta/artist-genres.csv (artists): hand-made tags.
  2. meta/auto-genres.json: genres looked up on Deezer (the commonest genre across
     each artist's albums), stored against the artist's Spotify ID.
     Each run looks up artists it hasn't seen yet, biggest first, within a time budget,
     so the first run or two fill it in and later runs only check newcomers.
  3. Otherwise blank (the quiz leaves those out of genre rounds).
"""
import csv
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "site" / "data"
META = ROOT / "meta"
CACHE = META / "auto-genres.json"
UA = "music-quiz-nightly/1.1 (+https://github.com/tommyg-beep/Music-Quiz)"
MAX_ARTISTS = 5000  # effectively "everything kworb lists"
MAX_SONGS = 5000
LOOKUP_BUDGET_S = float(os.environ.get("GENRE_BUDGET_MIN", "50")) * 60
ARTIST_SONGS = DATA / "artist-songs.json"
ARTIST_PAGES_TOP = int(os.environ.get("ARTIST_PAGES_TOP", "1000"))  # artists whose own song lists we keep
ARTIST_PAGES_REFRESH = 250  # existing song lists refreshed per night (oldest first)
ARTIST_PAGES_BUDGET_S = float(os.environ.get("ARTIST_PAGES_BUDGET_MIN", "25")) * 60
RETRY_BLANK_AFTER_DAYS = 90
DZ = "https://api.deezer.com/"
SPOTIFY_ID = re.compile(r"artist/([0-9A-Za-z]{22})")


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, text/html"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode("utf-8", "replace")


class Rows(HTMLParser):
    """Collects table rows as lists of (cell text, links in the cell)."""

    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell, self.links = [], None, None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell, self.links = [], []
        elif tag == "a" and self.cell is not None:
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self.row is not None and self.cell is not None:
            self.row.append((" ".join("".join(self.cell).split()), self.links))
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
    """Yield (text cell, first big number after it, links in the text cell) for each data row."""
    p = Rows()
    p.feed(html)
    for row in p.rows:
        for i, (c, links) in enumerate(row):
            if c and not NUM.match(c) and re.search(r"[^\W\d_]", c):
                for later, _ in row[i + 1:]:
                    if NUM.match(later):
                        v = int(later.replace(",", ""))
                        if v >= 1000:
                            yield c, v, links
                        break
                break


def spotify_id(links):
    for h in links:
        m = SPOTIFY_ID.search(h)
        if m:
            return m.group(1)
    return ""


def norm(s):
    s = s.lower()
    s = re.sub(r"\(.*?\)|\[.*?\]", " ", s)
    s = re.split(r" - |\bfeat\.|\bft\.", s)[0]
    return re.sub(r"[^0-9a-z\u00c0-\u024f]+", "", s)


# ---- Genre buckets -------------------------------------------------------------
# Each genre name goes to the first bucket with a matching keyword.
RULES = [
    ("india", ["filmi", "bollywood", "indian", "tamil", "telugu", "punjabi", "bhangra", "hindi", "desi", "kannada", "malayalam", "sufi", "ghazal"]),
    ("latin", ["latin", "reggaeton", "urbano", "bachata", "salsa", "cumbia", "corrido", "regional mexican", "banda", "norteño", "norteno",
               "dembow", "sertanejo", "mpb", "funk carioca", "brazilian", "mariachi", "ranchera", "tango", "merengue", "música mexicana", "sierreño"]),
    ("country", ["country", "americana", "bluegrass"]),
    ("hiphop", ["hip hop", "hip-hop", "rap", "trap", "drill", "r&b", "rnb", "rhythm and blues", "grime", "soul"]),
    ("pop", ["dance-pop", "dance pop", "electropop", "synth-pop", "synthpop", "k-pop", "j-pop", "teen pop", "afrobeats", "afropop", "afro pop"]),
    ("dance", ["electronic", "edm", "house", "techno", "trance", "dubstep", "electro", "drum and bass", "eurodance", "big room", "dance"]),
    ("rock", ["rock", "indie", "alternative", "metal", "punk", "grunge", "emo", "britpop", "shoegaze", "folk", "singer-songwriter"]),
    ("classic", ["christmas", "vocal jazz", "swing", "crooner", "easy listening", "traditional pop", "big band", "jazz"]),
    ("pop", ["pop"]),
]


def bucket_for_tag(name):
    name = name.lower()
    for b, words in RULES:
        if any(w in name for w in words):
            return b
    return None


def bucket(genres, tags):
    score, order = {}, []
    for items, mult in ((genres or [], 2), (tags or [], 1)):
        for t in items:
            b = bucket_for_tag(t.get("name", ""))
            c = int(t.get("count", 0) or 0)
            w = (c if c > 0 else (1 if c == 0 else 0)) * mult
            if not b or not w:
                continue
            if b not in score:
                order.append(b)
            score[b] = score.get(b, 0) + w
    if not score:
        return ""
    return max(order, key=lambda b: (score[b], -order.index(b)))


_dz_last = [0.0]
_dz_genres = {}


def dz_get(path, params=None):
    """Call Deezer's public API, keeping under its limit of 50 requests per 5 seconds."""
    url = DZ + path + ("?" + urllib.parse.urlencode(params) if params else "")
    for attempt in range(4):
        wait = 0.15 - (time.time() - _dz_last[0])
        if wait > 0:
            time.sleep(wait)
        _dz_last[0] = time.time()
        try:
            d = json.loads(fetch(url))
        except urllib.error.HTTPError as e:
            if e.code in (429, 503):
                time.sleep(5 * (attempt + 1))
                continue
            raise
        if isinstance(d, dict) and d.get("error"):
            if d["error"].get("code") == 4:  # quota exceeded: wait and retry
                time.sleep(5 * (attempt + 1))
                continue
            return None
        return d
    raise RuntimeError("Deezer is not answering")


def lookup(sid, name):
    """Return (Deezer artist id, genre bucket): the commonest genre across the artist's albums."""
    if not _dz_genres:
        for g in (dz_get("genre") or {}).get("data", []):
            _dz_genres[g["id"]] = g["name"]
    s = dz_get("search/artist", {"q": name, "limit": 10}) or {}
    cands = [a for a in s.get("data", []) if norm(a.get("name", "")) == norm(name)]
    if not cands:
        return "", ""
    a = max(cands, key=lambda a: a.get("nb_fan", 0))
    albums = (dz_get(f"artist/{a['id']}/albums", {"limit": 50}) or {}).get("data", [])
    score = {}
    for al in albums:
        b = bucket_for_tag(_dz_genres.get(al.get("genre_id"), ""))
        if b:
            score[b] = score.get(b, 0) + 1
    return str(a["id"]), (max(score, key=score.get) if score else "")


def artist_top_songs(sid):
    """An artist's songs from kworb: up to 10 as lead artist plus up to 3 features, as [title, streams, featured]."""
    p = Rows()
    p.feed(fetch(f"https://kworb.net/spotify/artist/{sid}_songs.html"))
    out = []
    for row in p.rows:
        if len(row) < 2 or not any("/track/" in h for h in row[0][1]) or not NUM.match(row[1][0]):
            continue
        t = row[0][0]
        feat = t.startswith("*")
        out.append([t.lstrip("* ").strip(), int(row[1][0].replace(",", "")), 1 if feat else 0])
    out.sort(key=lambda x: -x[1])
    return sorted([x for x in out if not x[2]][:10] + [x for x in out if x[2]][:3], key=lambda x: -x[1])


def update_artist_songs(artists, today):
    data = json.loads(ARTIST_SONGS.read_text("utf8")) if ARTIST_SONGS.exists() else {}
    names = {x["n"] for x in artists}
    data = {k: v for k, v in data.items() if k in names}
    top = [x for x in artists[:ARTIST_PAGES_TOP] if x["id"]]
    missing = [x for x in top if x["n"] not in data]
    oldest = sorted((x for x in top if x["n"] in data), key=lambda x: data[x["n"]].get("d", ""))[:ARTIST_PAGES_REFRESH]
    start, done, empty = time.time(), 0, 0
    for x in missing + oldest:
        if time.time() - start > ARTIST_PAGES_BUDGET_S:
            break
        time.sleep(1.0)  # be gentle with kworb
        try:
            s = artist_top_songs(x["id"])
        except Exception as e:
            print(f"Stopping artist song lists: {e}", file=sys.stderr)
            break
        done += 1
        if not s:
            empty += 1
            if done >= 5 and empty == done:
                print("Stopping artist song lists: pages have no songs (layout changed?)", file=sys.stderr)
                break
            continue
        data[x["n"]] = {"d": today.isoformat(), "s": s}
    ARTIST_SONGS.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), "utf8")
    print(f"Artist song lists: fetched {done} this run; {len(data)} artists stored; "
          f"{len([x for x in top if x['n'] not in data])} of the top {len(top)} still to fetch.")


def main():
    today = date.today()
    exclude = {norm(x) for x in (META / "exclude.txt").read_text("utf8").splitlines() if x.strip()}
    manual = {norm(r["artist"]): r["genre"] for r in csv.DictReader(open(META / "artist-genres.csv", encoding="utf8"))}
    meta = {(norm(m["artist"]), norm(m["title"])): m for m in csv.DictReader(open(META / "song-meta.csv", encoding="utf8"))}
    cache = json.loads(CACHE.read_text("utf8")) if CACHE.exists() else {}

    artists, seen = [], set()
    for name, v, links in rows_with_value(fetch("https://kworb.net/spotify/listeners.html")):
        k = norm(name)
        if not k or k in exclude or k in seen:
            continue
        seen.add(k)
        artists.append({"n": name, "v": v, "id": spotify_id(links)})
        if len(artists) >= MAX_ARTISTS:
            break

    songs, seen = [], set()
    for text, v, links in rows_with_value(fetch("https://kworb.net/spotify/songs.html")):
        if " - " not in text:
            continue
        a, t = text.split(" - ", 1)
        ka, kt = norm(a), norm(t)
        if ka in exclude or "whitenoise" in kt or (ka, kt) in seen:
            continue
        seen.add((ka, kt))
        songs.append({"a": a, "t": t, "v": v, "aid": spotify_id(links)})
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

    # Look up genres for artists not seen before, biggest first.
    queue, queued = [], set()

    def add(sid, name):
        if sid and sid not in queued and norm(name) not in manual:
            queued.add(sid)
            queue.append((sid, name))

    for x in artists[:600]:
        add(x["id"], x["n"])
    for s in songs[:600]:
        add(s["aid"], s["a"])
    for x in artists[600:]:
        add(x["id"], x["n"])
    for s in songs[600:]:
        add(s["aid"], s["a"])

    stale = (today - timedelta(days=RETRY_BLANK_AFTER_DAYS)).isoformat()
    todo = [(sid, n) for sid, n in queue if sid not in cache or (not cache[sid].get("g") and cache[sid].get("d", "") < stale)]
    start, done = time.time(), 0
    for sid, name in todo:
        if time.time() - start > LOOKUP_BUDGET_S:
            break
        try:
            mbid, g = lookup(sid, name)
        except Exception as e:  # network trouble: keep what we have, try again tomorrow
            print(f"Stopping genre lookups: {e}", file=sys.stderr)
            break
        cache[sid] = {"n": name, "g": g, "dz": mbid, "d": today.isoformat()}
        done += 1
        if done % 100 == 0:
            print(f"  looked up {done} of {len(todo)} artists", flush=True)
    CACHE.write_text("{\n" + ",\n".join(f"{json.dumps(k)}:{json.dumps(cache[k], ensure_ascii=False)}" for k in sorted(cache)) + "\n}\n", "utf8")

    def artist_genre(sid, name):
        return manual.get(norm(name)) or (cache.get(sid) or {}).get("g", "")

    out_a = [{"n": x["n"], "v": x["v"], "g": artist_genre(x["id"], x["n"])} for x in artists]
    by_name = {norm(x["n"]): x["g"] for x in out_a if x["g"]}
    out_s = []
    for s in songs:
        m = meta.get((norm(s["a"]), norm(s["t"])))
        out_s.append({"a": s["a"], "t": s["t"], "v": s["v"], "y": int(m["year"]) if m else 0,
                      "g": (m["genre"] if m and m["genre"] else artist_genre(s["aid"], s["a"]) or by_name.get(norm(s["a"]), ""))})

    for name, rows in (("artists", out_a), ("songs", out_s)):
        (DATA / f"{name}.json").write_text(
            json.dumps({"updated": today.isoformat(), "source": "kworb.net", name: rows}, ensure_ascii=False, separators=(",", ":")),
            "utf8",
        )

    update_artist_songs(artists, today)

    left = len([1 for sid, n in queue if sid not in cache])
    print(f"Updated {len(out_a)} artists and {len(out_s)} songs ({sum(1 for s in out_s if s['y'])} with release year).")
    print(f"Genre lookups this run: {done}; still to look up: {left}.")
    for label, rows in (("artists", out_a), ("songs", out_s)):
        for n in (100, 500, len(rows)):
            print(f"  {label} top {n}: {sum(1 for r in rows[:n] if r['g'])} with a genre")
    print("Top artist:", out_a[0]["n"], out_a[0]["v"], "| Top song:", out_s[0]["a"], "-", out_s[0]["t"], out_s[0]["v"])


if __name__ == "__main__":
    main()
