# Guess the Numbers — music quiz

A quiz game built on real Spotify numbers: guess artists' monthly listeners, play higher-or-lower on listeners and song streams, put songs in chart order, pick the top 5 in a genre, and guess release years. You can also look up any of the top ~2,500 artists to see their monthly listeners and most-streamed songs, and start a quiz on just that artist.

**Play it:** https://tommyg-beep.github.io/Music-Quiz/

## How it works

- `site/` is the website, hosted on GitHub Pages.
- Every night at about 04:23 UTC, the workflow in `.github/workflows/update-and-deploy.yml` runs `scripts/update_data.py`. It fetches the top 500 artists by monthly listeners and the top 500 most-streamed songs from [kworb.net](https://kworb.net/spotify/), writes them to `site/data/`, and redeploys the site.
- If kworb is down or its pages change, the update step fails safely: the site keeps the last good figures, and the failed run shows up on the **Actions** tab.

## Artist song lists

For the artist search and artist quizzes, the script also keeps each of the top 1,000 artists' own most-streamed songs (from kworb's artist pages) in `site/data/artist-songs.json`: up to 10 songs where they're the lead artist, plus up to 3 where they're featured. The first run fills these in; after that it refreshes the 250 oldest lists each night, pausing a second between pages to go easy on kworb. Artists outside the top 1,000 show only their songs from the overall most-streamed list.

## Updating by hand

Go to **Actions** → **Update Spotify figures and deploy** → **Run workflow**.

## Genres

Genres come from Deezer's public API: each night the script looks up any artist it hasn't seen before, takes the commonest genre across their albums, and stores the answer in `meta/auto-genres.json`. A song takes its main artist's genre. Hand-made tags in the files below always win, so you can correct anything Deezer gets wrong.

The "Genre top 5" round only uses a genre when nearly every artist or song ranked above its fifth entry has a known genre, so an untagged entry can't secretly belong in the answer.

## Editing genres and release years

Spotify figures update automatically, but genres and release years come from two files you can edit on GitHub:

- `meta/artist-genres.csv` — artist name and genre (`pop`, `hiphop`, `rock`, `dance`, `latin`, `country`, `classic`, `india`).
- `meta/song-meta.csv` — main artist, song title, release year and genre. Only songs listed here appear in "Guess the release year" rounds and genre filters.
- `meta/exclude.txt` — names to leave out (soundtracks, white-noise tracks and so on).
