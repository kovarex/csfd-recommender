# ČSFD recommender

Movie recommendations from [ČSFD](https://www.csfd.cz) ratings: give it your ratings and it suggests films
that people who rate like you liked.

Status: the scraper downloads users' public rating pages through [scrape.do](https://scrape.do) into MariaDB;
the first model (matrix factorisation, trained on a desktop PC from a CSV export) is in `ml/`. A web page for
recommendations comes next.

## How the scraper works

- Every user's ratings live at `https://www.csfd.cz/uzivatel/<id>/hodnoceni/`, 50 per page.
- `python3 -m csfd.crawl run` goes through users added by hand first, then every user ID from 1 upwards.
  Users listed in `priority-users.txt` and their fan clubs (users who added them to favourites, read from the
  profiles once a day) are queued first on every run unless already scraped (`crawl prioritize`), and scraped again
  daily from the newest ratings until a page brings nothing new;
  `crawl add <id>` queues a user to be scraped again from the start.
  Missing IDs (404) are recorded and skipped; enumeration stops after `max_missing_streak` missing IDs in a row.
- Progress is saved after every page, so each run continues exactly where the last one stopped.
  A run stops at its time limit, when scrape.do credits drop below `min_credits`, or when ČSFD serves an
  anti-bot challenge (so no credits are wasted).
- Only one run at a time (MySQL `GET_LOCK`), so an hourly cron job can't overlap itself.
- Every run is logged in the `crawl_runs` table (requests, credits used and left, users, ratings).

Measured 18 Oct 2026: 1 scrape.do credit per page, no challenge, ~2 pages/s with `rate = 2`
(about 100 ratings per second, 50 per credit).

## Web pages

`web/` is a small PHP browser of the database: overview (counts, crawl runs, credits), users by number of ratings,
a user's ratings, films by number of ratings or average, a film's ratings, search. `deploy-web.sh` (run by
`run-crawl.sh` every hour) copies it to `/home/public` and writes the database login for PHP to
`/home/protected/csfd-web.ini` (readable by the web server, without the scrape.do token).
The pages are public; set `[web] password` in `~/csfd-config.ini` to put them behind a password.

Genres come from Wikidata weekly (`crawl genres`) and from the films' own ČSFD pages, a few hundred of the best rated films a run (`crawl film-genres`, tables csfd_genres and film_pages); Wikidata has none for many documentaries.
Film counts and averages come from the `film_stats` table, rebuilt every 4 hours (`python3 -m csfd.crawl film-stats`).

## Database

`schema.sql` (created automatically): `users`, `films` (incl. series, seasons, episodes with `parent_id`),
`ratings` (`stars` 0 = odpad, 1–5), `crawl_state`, `crawl_runs`.

## Setup on NearlyFreeSpeech

1. Create a MariaDB database `csfd` and a user for it (a new MySQL process, or a new database on an existing one).
2. Over SSH, once:
   ```
   cd /home/private && git clone https://github.com/kovarex/csfd-recommender.git && sh csfd-recommender/setup-nfs.sh
   ```
   It installs PyMySQL, asks for the scrape.do token and the MySQL login (saved to `~/csfd-config.ini`, readable only by you),
   creates the tables and does a 1-minute test run.
3. In the NFS member UI, site → **Scheduled Tasks** → **Add a Scheduled Task**: command
   `/home/private/csfd-recommender/run-crawl.sh`, every hour.

Deploying is pull-based: every hourly run first does `git pull`, so whatever is pushed to `master` is live within an hour.
NFS ends scheduled tasks 10 minutes 10 seconds after their start (Dec 2026) and allows 120 s of CPU per process, so each task ends after 9 minutes.
The log goes to `~/logs/csfd-crawl.log`.

## Training the model

The whole cycle in one command on the PC (WSL), as often as you like: `./update-model.sh` exports the database on NFS,
downloads it to `~/csfd-data`, trains, writes `web-model.bin` (`ml.publish`: films with at least 30 ratings, users with
at least 200 for the similar users list) and uploads it to `/home/protected/csfd-model.bin`. The web page
`?view=recommend&id=<user>` (linked as „Doporučení“ from every user) then computes the user's taste from their current
ratings in the database (`web/model.php`, the same maths as `ml.recommend`, about 0.5 s for 5000 ratings) and shows
the best films, gems, personal trash, films closest to and farthest from the taste, and similar users.
The data can also come without SSH: every week NFS exports the database for download over HTTPS in parts
(`publish-export` in `run-crawl.sh`, written over runs, to `/home/public/data/<hash of the scrape.do token>/current/`
with `manifest.txt`). `./download-data.sh <address>` on the PC downloads the parts to `~/csfd-data/parts` (8 files at once, skips
what it has) and joins them into one `~/csfd-data/ratings.csv.gz`; the address is remembered, and `./update-model.sh` then uses it instead of the export over SSH.
Without SSH, `./publish-model.sh web-model.bin` puts the model in the branch `model` on GitHub, from where the server takes
it in its next run (`csfd/download_model.py`).
The steps by hand:

1. On NFS, export the database (about 100 MB per 10 million ratings) to `~/exports`:
   ```
   cd /home/private/csfd-recommender && python3 -m csfd.crawl export
   ```
2. On the PC (WSL), once: `git clone https://github.com/kovarex/csfd-recommender.git && cd csfd-recommender &&
   python3 -m venv .venv && . .venv/bin/activate && pip install -r ml/requirements.txt`. Then download the export:
   `scp 'kovarex_csfd-recommender@ssh.nyc1.nearlyfreespeech.net:/home/private/exports/*.gz' ~/csfd-data/`.
3. Train and look at the recommendations:
   ```
   python3 -m ml.train --data ~/csfd-data --out model.npz
   python3 -m ml.recommend --data ~/csfd-data --model model.npz --user 63015
   ```

Genres aren't on the ratings pages, so they come from Wikidata, which links ~330 000 items to ČSFD IDs:
`run-crawl.sh` downloads them weekly into the `film_genres` table (`python3 -m csfd.crawl genres`; 20 broad genres:
scifi, fantasy, horor, thriller, krimi, akcni, komedie, drama, …, antologie, see `csfd/genres.py`), the export includes them,
and `ml.recommend … --genre scifi` (or `scifi,fantasy`) filters by them. The web film list filters by genre too.

`ml.train` computes the vectors by alternating least squares on the processor (140 M ratings with 128 numbers per vector
take about 10 minutes on 4 cores and 10 GB of memory). It holds out 5 % of the ratings and prints the error on them (RMSE
in stars) after every iteration, next to the baseline of predicting the mean for everyone; it stops when the error stops
improving. `ml.recommend` computes the user's taste vector from their ratings against the film vectors (the same
calculation the web page will do), so it works for any user in the export. Options: `--factors`, `--reg`, `--reg-power`,
`--iterations`, `--parts` (train; `--parts 3` averages three models trained from different random starts, which guesses
single films noticeably better and is what the web uses); `--min-ratings`,
`--exclude-kinds`, `--top`, `--sort best|above|below|match|opposite` (recommend; above/below sort by how much the
prediction for you differs from the prediction for an average viewer, match/opposite by the angle between your taste
vector and the film's, which ignores how good the film is). `python3 -m ml.twins --user 63015` lists the users with the
closest and the most opposite taste vector, with the number of films you both rated and the average difference.

The pages remember results that take long (`web/cache.php`, files in PHP's temporary folder): a page shows the
remembered result at once and an old one is computed again after the page was sent. `csfd/warm_pages.py` opens the main
pages and those of the priority users on every run of the scraper. `cache=off` in `[web]` turns it off. The last line of
every page says how long it took and how much of that the database.

## Browser extension

`extension/` (Chrome, Chromium and browsers built on them, Firefox 142+) shows one user's predictions in percent on csfd.cz and csfd.sk:
next to every film title and under ČSFD's percentage on a film's page. Films the user has rated show that rating in
grey. The user is entered in the extension's window (a name, a ČSFD ID or a profile address); it and the answers about films already shown are stored in the browser, so a page seen before is marked at once.
Every page asks `web/predictions.php` for the films on it.

Installing: open `chrome://extensions`, turn on *Developer mode*, click *Load unpacked* and choose the `extension`
folder. After `git pull`, click the reload arrow on the extension's card there.

Firefox installs only extensions signed by Mozilla (an unsigned one stays until Firefox is closed). They are signed as
*unlisted*, which means they aren't in Mozilla's store, and offered on the page *Rozšíření* of the web. A new version:

1. Raise `version` in `extension/manifest.json`.
2. Sign it with a key from <https://addons.mozilla.org/developers/addon/api/key/>, given in the environment variables
   `WEB_EXT_API_KEY` and `WEB_EXT_API_SECRET`: `npx web-ext sign --channel unlisted --source-dir extension`
3. `python3 publish-extension.py <the signed .xpi>`, commit and push. Installed extensions update themselves
   (`web/odhady-updates.json`).

## Tests

Need a MariaDB database `csfd_test` (user `csfd`, password `csfd` by default, see `tests/test_crawl.py`):

```
pip install -r requirements.txt
python3 -m unittest -v
```
