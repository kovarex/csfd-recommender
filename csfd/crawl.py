"""Scrapes ČSFD user ratings into MariaDB. Meant to run from cron; every run continues where the last one stopped.

Users are processed in this order: users added by hand or interrupted earlier, then every user ID from 1 upwards.
"""

import argparse
import configparser
import faulthandler
import logging
import os
import resource
import signal
import sys
import threading
import traceback
import time
from concurrent.futures import ThreadPoolExecutor

from . import db, export, genres
from .fetch import Blocked, ChallengeNotSolved, FetchError, NotFound, ScrapeDoFetcher, film_url, profile_url, ratings_url
from .parse import FilmPage, NotRatingsPage, parse_fanclub, parse_film_page, parse_ratings_page

DEFAULT_CONFIG = os.path.expanduser("~/csfd-config.ini")
log = logging.getLogger("csfd")


def cpu_seconds():
    usage = resource.getrusage(resource.RUSAGE_SELF)
    return usage.ru_utime + usage.ru_stime


class StopCrawl(Exception):
    pass


class Crawler:
    def __init__(self, config, fetcher, connect=None):
        self.config = config
        self.fetcher = fetcher
        self.connect = connect or (lambda: db.connect(config))
        crawl = config["crawl"] if config.has_section("crawl") else {}
        self.workers = int(crawl.get("workers", 3))
        self.min_credits = int(crawl.get("min_credits", 1000))
        # Enumeration stops after this many user IDs in a row that don't exist.
        self.max_missing_streak = int(crawl.get("max_missing_streak", 20000))
        self.claim_lock = threading.Lock()
        self.stats_lock = threading.Lock()
        self.stats = {"users": 0, "ratings": 0}
        self.stop_reason = None
        self.nothing_left = False
        self.deadline = None
        # NFS scheduled tasks may use 120 s of CPU per process (ulimit -t), then the process is killed by SIGXCPU and
        # NFS mails "return code -1"; the run stops by itself a little before that.
        limit = resource.getrlimit(resource.RLIMIT_CPU)[0]
        self.cpu_limit = None if limit == resource.RLIM_INFINITY else limit - int(crawl.get("cpu_reserve", 20))

    def run(self, minutes):
        self.deadline = time.monotonic() + minutes * 60
        main = self.connect()
        db.create_schema(main)
        with main.cursor() as cursor:
            # Only one crawl at a time, in case cron starts a run while the previous one is still going.
            cursor.execute("SELECT GET_LOCK('csfd_crawl', 0)")
            if not cursor.fetchone()[0]:
                log.info("Another crawl is running, exiting.")
                main.close()
                return None
        db.reset_interrupted(main)
        db.close_killed_runs(main)
        run_id = db.start_run(main)
        self.main = main
        self.run_id = run_id
        self.progress_saved = time.monotonic()
        try:
            with ThreadPoolExecutor(self.workers) as pool:
                for future in [pool.submit(self.worker) for _ in range(self.workers)]:
                    future.result()
        finally:
            reason = self.stop_reason or ("nothing left to scrape" if self.nothing_left else "time limit")
            if getattr(self.fetcher, "rendering", False):
                reason += " (rendered in a browser)"
            with self.stats_lock:
                db.update_run(main, run_id, self.stats, self.fetcher, reason)
            log.info("Stopped (%s): %s users, %s ratings, %s requests, %s credits used, %s left", reason,
                     self.stats["users"], self.stats["ratings"], self.fetcher.requests,
                     self.fetcher.credits_used, self.fetcher.credits_remaining)
            main.close()
        return reason

    def save_progress(self):
        """Every minute, so the web shows a running run's progress and a killed run keeps its counters. The main
        connection is shared with claim(), hence its lock; the main thread only waits for the workers."""
        if time.monotonic() - self.progress_saved < 60:
            return
        with self.claim_lock, self.stats_lock:
            if time.monotonic() - self.progress_saved < 60:
                return
            self.progress_saved = time.monotonic()
            db.update_run(self.main, self.run_id, self.stats, self.fetcher)

    def should_stop(self):
        self.save_progress()
        if self.stop_reason:
            return True
        if time.monotonic() > self.deadline:
            return True
        if self.cpu_limit is not None and cpu_seconds() > self.cpu_limit:
            self.stop_reason = "CPU time limit"
            return True
        remaining = self.fetcher.credits_remaining
        if remaining is not None and remaining < self.min_credits:
            self.stop_reason = f"credits below {self.min_credits}"
            return True
        return False

    def claim(self):
        """Next (user_id, pages_done, priority) to scrape, or None when there is nothing left."""
        with self.claim_lock:
            row = db.claim_waiting_user(self.main)
            if row:
                return row
            # The next ID can belong to a user who is already in the table (scraped first as a priority user, or
            # missing); then the one after it is tried, instead of reporting that nothing is left.
            while not row:
                next_id = int(db.get_state(self.main, "next_user_id", 1))
                missing_streak = int(db.get_state(self.main, "missing_streak", 0))
                if missing_streak >= self.max_missing_streak:
                    return None
                db.set_state(self.main, "next_user_id", next_id + 1)
                db.add_users(self.main, [next_id])
                row = db.claim_waiting_user(self.main)
            return row

    def worker(self):
        connection = self.connect()
        try:
            while not self.should_stop():
                claimed = self.claim()
                if not claimed:
                    # Only this worker ends: the others finish the users they are scraping.
                    self.nothing_left = True
                    return
                self.scrape_user(connection, *claimed)
        except Exception as e:
            self.stop_reason = self.stop_reason or f"error: {e}"
            log.exception("Worker failed")
        finally:
            connection.close()

    def scrape_user(self, connection, user_id, pages_done, priority=0):
        page_number = pages_done + 1
        try:
            while True:
                if self.should_stop():
                    db.release_user(connection, user_id)
                    return
                page = parse_ratings_page(self.fetcher.get(ratings_url(user_id, page_number)))
                changed = db.save_page(connection, user_id, page, page_number)
                with self.stats_lock:
                    self.stats["ratings"] += len(page.ratings)
                if page_number >= page.page_count or not page.ratings:
                    break
                if priority == db.REFRESH and not changed:
                    break  # The older pages were stored the last time.
                page_number += 1
        except NotFound:
            db.finish_user(connection, user_id, db.MISSING)
            if not priority:
                self.count_missing(+1)
            return
        except Blocked as e:
            db.release_user(connection, user_id)
            self.stop_reason = f"blocked by ČSFD at {e}"
            return
        except ChallengeNotSolved as e:
            log.warning("User %s: %s still shows the bot challenge, will retry later", user_id, e)
            db.release_user(connection, user_id)
            return
        except (FetchError, NotRatingsPage) as e:
            log.warning("User %s failed: %s", user_id, e)
            db.finish_user(connection, user_id, db.FAILED, str(e))
            return
        except BaseException:
            db.release_user(connection, user_id)
            raise
        db.finish_user(connection, user_id, db.DONE)
        # Only users found by going through the IDs end a streak of missing ones: the daily refresh of the priority
        # users ended it too, so every day another 20,000 IDs past the last ČSFD user were tried (1 credit each).
        if not priority:
            self.count_missing(None)
        with self.stats_lock:
            self.stats["users"] += 1

    def count_missing(self, delta):
        with self.claim_lock:
            streak = int(db.get_state(self.main, "missing_streak", 0))
            db.set_state(self.main, "missing_streak", streak + 1 if delta else 0)


def load_config(path):
    config = configparser.ConfigParser()
    if not config.read(path, encoding="utf-8"):
        raise SystemExit(f"Config file {path} not found (see config.example.ini).")
    return config


class TimeLimit(Exception):
    pass


def stopped_by_time_limit(signum, frame):
    # The deepest line of our own code, not the line in pymysql that was waiting for the database.
    stack = traceback.extract_stack(frame)
    place = next((f for f in reversed(stack) if os.path.dirname(f.filename) == os.path.dirname(__file__)), stack[-1])
    raise TimeLimit(f"stopped by the time limit in {os.path.basename(place.filename)}:{place.lineno} {place.line}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default=os.environ.get("CSFD_CONFIG", DEFAULT_CONFIG))
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="scrape until the time limit, credit limit or the end")
    run.add_argument("--minutes", type=float, default=50)
    run.add_argument("--rate", type=float, help="requests per second (overrides the config)")
    run.add_argument("--workers", type=int, help="parallel downloads (overrides the config)")
    add = sub.add_parser("add", help="queue users (numeric IDs) to be scraped first, e.g. yourself")
    add.add_argument("user_ids", type=int, nargs="+")
    prioritize = sub.add_parser("prioritize", help="scrape the users listed in a file first, unless already scraped")
    prioritize.add_argument("file", help="one numeric ČSFD user ID per line, # starts a comment")
    prioritize.add_argument("--rescrape-hours", type=float,
                            help="also scrape again listed users scraped longer ago than this")
    prioritize.add_argument("--fans-max-age-hours", type=float,
                            help="also prioritize the listed users' fan clubs, read from their profiles when the last "
                                 "reading is older than this")
    prioritize.add_argument("--full-days", type=float, default=7,
                            help="every this many days, scrape the listed users and their fans again from scratch, "
                                 "which also catches ratings changed far back in the list or deleted")
    sub.add_parser("stats", help="show what is in the database")
    publish_log = sub.add_parser("publish-log", help="copy the end of the crawl log next to the published export, "
                                                     "so it can be read without SSH")
    publish_log.add_argument("log", help="the log file")
    publish_log.add_argument("--lines", type=int, default=400)
    publish_log.add_argument("--public-dir", default="/home/public")
    note_error = sub.add_parser("note-error", help="save an error of a step for the overview page (run-crawl.sh "
                                                   "uses it when a step was killed)")
    note_error.add_argument("step")
    note_error.add_argument("message")
    genres_parser = sub.add_parser("genres", help="download film genres from Wikidata into the film_genres table")
    genres_parser.add_argument("--max-age-hours", type=float, default=0,
                               help="only download when the last download is older than this")
    export_parser = sub.add_parser("export", help="write ratings, films and users to gzipped CSV for training")
    export_parser.add_argument("--dir", default=os.path.expanduser("~/exports"))
    publish_export = sub.add_parser("publish-export", help="export the database for download over HTTP in parts, "
                                                           "continuing on every run until it is complete")
    publish_export.add_argument("--public-dir", default="/home/public",
                                help="web root; the export goes to data/<hash of the scrape.do token>/current/")
    publish_export.add_argument("--max-age-hours", type=float, default=168, help="start a new export after this")
    publish_export.add_argument("--seconds", type=float, default=150, help="stop starting files after this")
    series_stats = sub.add_parser("series-stats", help="rebuild how differently viewers rate each series' episodes")
    series_stats.add_argument("--max-age-hours", type=float, default=0,
                              help="only rebuild when the last rebuild is older than this")
    series_stats.add_argument("--seconds", type=float, default=0,
                              help="read for this long, then continue in the next run (0 = all at once)")
    film_genres = sub.add_parser("film-genres", help="read genres from the ČSFD pages of films that have none read yet")
    film_genres.add_argument("--pages", type=int, default=300, help="film pages to read in this run")
    film_genres.add_argument("--min-ratings", type=int, default=100)
    film_genres.add_argument("--rate", type=float, help="requests per second (overrides the config)")
    film_genres.add_argument("--workers", type=int, default=8)
    film_genres.add_argument("--seconds", type=float, default=0, help="stop reading new pages after this long")
    film_stats = sub.add_parser("film-stats", help="rebuild per-film rating counts and averages for the web pages")
    film_stats.add_argument("--max-age-hours", type=float, default=0,
                            help="only rebuild when the last rebuild is older than this")
    film_stats.add_argument("--seconds", type=float, default=0,
                            help="read for this long, then continue in the next run (0 = all at once)")
    film_stats.add_argument("--retry-hours", type=float, default=0,
                            help="after a rebuild that didn't finish, wait this long before trying again")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # A step killed by NFS left no trace in the log ("exited with no output and return code -1"); a crash or the CPU
    # time limit (SIGXCPU) now writes where every thread was before the process ends.
    faulthandler.enable(all_threads=True)
    if hasattr(signal, "SIGXCPU"):
        faulthandler.register(signal.SIGXCPU, all_threads=True, chain=True)
    config = load_config(args.config)
    if args.command in ("publish-log", "note-error"):
        run_command(args, config)
        return
    if args.command != "run":
        # The time limit in run-crawl.sh stops a step with SIGTERM, which would end Python without the error report
        # below; as an exception it is reported with the place it stopped at.
        signal.signal(signal.SIGTERM, stopped_by_time_limit)
        # Cleared when the command ends; left behind when NFS kills it, so the overview can say it didn't finish.
        try:
            db.set_state(db.connect(config), f"running_{args.command}", int(time.time()))
        except Exception:
            log.exception("Could not save the start")
    try:
        run_command(args, config)
    except Exception as e:
        # The log is only on NFS, so the error goes to the database too, where the overview page shows it.
        log.exception("%s failed", args.command)
        try:
            db.set_state(db.connect(config), f"error_{args.command}", f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}: {e}"[:255])
        except Exception:
            log.exception("Could not save the error")
        raise
    else:
        try:
            db.clear_state(db.connect(config), f"error_{args.command}")
        except Exception:
            log.exception("Could not clear the error")
    finally:
        try:
            db.clear_state(db.connect(config), f"running_{args.command}")
        except Exception:
            log.exception("Could not clear the start")


def state_dir(config):
    """Where unfinished stats rebuilds keep what they have read ([crawl] state_dir, by default ~/csfd-state)."""
    return os.path.expanduser(config.get("crawl", "state_dir", fallback=db.DEFAULT_STATE_DIR))


def make_fetcher(config):
    crawl = config["crawl"] if config.has_section("crawl") else {}
    return ScrapeDoFetcher(config["scrape_do"]["token"], rate=float(crawl.get("rate", 2)),
                           render=crawl.get("render", "auto"))


def read_film_pages(connection, fetcher, film_ids, workers, seconds=0):
    """Reads the films' ČSFD pages in parallel and stores their genres and ČSFD's rating, until `seconds` have passed
    (0 = no limit).
    Returns how many pages were stored."""
    deadline = time.monotonic() + seconds if seconds else None
    def fetch(film_id):
        try:
            return film_id, parse_film_page(fetcher.get(film_url(film_id)))
        except NotFound:
            return film_id, FilmPage([], None, None)
        except Blocked:
            raise
        except (FetchError, NotRatingsPage) as e:
            log.warning("Genres of film %s not read: %s", film_id, e)
            return film_id, None

    stored = 0
    with ThreadPoolExecutor(workers) as pool:
        # A few pages at a time, so a block or the time limit doesn't leave hundreds of queued requests to finish.
        for start in range(0, len(film_ids), 2 * workers):
            if deadline and time.monotonic() > deadline:
                break
            pages = [(film_id, page) for film_id, page in pool.map(fetch, film_ids[start:start + 2 * workers])
                     if page is not None]
            db.save_film_pages(connection, pages)
            stored += len(pages)
    return stored


def read_fans(connection, fetcher, user_ids):
    """Stores the fan club of each user; a profile that can't be read keeps the fans read the last time."""
    for user_id in user_ids:
        try:
            fans = parse_fanclub(fetcher.get(profile_url(user_id)))
        except (FetchError, NotFound, NotRatingsPage) as e:
            log.warning("Fans of user %s not read: %s", user_id, e)
            continue
        db.save_fans(connection, user_id, fans)
        log.info("User %s has %s fan(s)", user_id, len(fans))


def run_command(args, config):
    if args.command == "run":
        if args.rate:
            config["crawl"]["rate"] = str(args.rate)
        if args.workers:
            config["crawl"]["workers"] = str(args.workers)
        Crawler(config, make_fetcher(config)).run(args.minutes)
    elif args.command == "add":
        connection = db.connect(config)
        db.create_schema(connection)
        for user_id in args.user_ids:
            db.requeue_user(connection, user_id)
        print(f"Queued {len(args.user_ids)} user(s).")
    elif args.command == "prioritize":
        with open(args.file, encoding="utf-8") as f:
            user_ids = [int(line.split("#")[0]) for line in f if line.split("#")[0].strip()]
        connection = db.connect(config)
        db.create_schema(connection)
        if args.fans_max_age_hours is not None:
            if time.time() - int(db.get_state(connection, "fans_at", 0)) >= args.fans_max_age_hours * 3600:
                read_fans(connection, make_fetcher(config), user_ids)
                db.set_state(connection, "fans_at", int(time.time()))
            user_ids = list(dict.fromkeys(user_ids + db.get_fans(connection, user_ids)))
        if time.time() - int(db.get_state(connection, "full_rescrape_at", 0)) >= args.full_days * 86400:
            db.rescrape_users_fully(connection, user_ids)
            db.set_state(connection, "full_rescrape_at", int(time.time()))
            print(f"Queued {len(user_ids)} user(s) for a full scrape.")
        db.prioritize_users(connection, user_ids, args.rescrape_hours)
        print(f"Prioritized {len(user_ids)} user(s).")
    elif args.command == "film-genres":
        if args.rate:
            config["crawl"]["rate"] = str(args.rate)
        connection = db.connect(config)
        db.create_schema(connection)
        film_ids = db.films_without_genres(connection, args.min_ratings, args.pages)
        stored = read_film_pages(connection, make_fetcher(config), film_ids, args.workers, args.seconds)
        print(f"Read the genres of {stored} of {len(film_ids)} film(s).")
    elif args.command == "film-stats":
        connection = db.connect(config)
        db.create_schema(connection)
        last = int(db.get_state(connection, "film_stats_at", 0))
        tried = int(db.get_state(connection, "film_stats_started_at", 0))
        # A rebuild in progress continues on every run; a new one waits for max-age (and retry-hours after a failure).
        path = db.scan_path(state_dir(config), "film-stats")
        if db.load_scan(path) or (time.time() - last >= args.max_age_hours * 3600
                                  and time.time() - tried >= args.retry_hours * 3600):
            started = time.time()
            print("Database server:", db.server_report(connection), flush=True)
            try:
                done = db.refresh_film_stats(connection, state_dir(config), args.seconds)
            except Exception:
                print("Database server after the failure:", db.server_report(db.connect(config)), flush=True)
                raise
            print(f"Film stats {'rebuilt' if done else 'read further, to be continued'} in {time.time() - started:.0f} s.")
    elif args.command == "series-stats":
        connection = db.connect(config)
        db.create_schema(connection)
        # Counted from the start of the last rebuild, which continues on every run until it is done.
        last = int(db.get_state(connection, "series_stats_attempt_at", 0))
        path = db.scan_path(state_dir(config), "series-stats")
        if db.load_scan(path) or time.time() - last >= args.max_age_hours * 3600:
            if not db.load_scan(path):
                db.set_state(connection, "series_stats_attempt_at", int(time.time()))
            started = time.time()
            done = db.refresh_series_stats(connection, state_dir(config), args.seconds)
            print(f"Series stats {'rebuilt' if done else 'read further, to be continued'} in {time.time() - started:.0f} s.")
    elif args.command == "genres":
        connection = db.connect(config)
        db.create_schema(connection)
        last = int(db.get_state(connection, "genres_at", 0))
        outdated = db.get_state(connection, "genres_version") != str(genres.VERSION)
        # A download cut off by the time limit is tried again after an hour, not on every run.
        tried = int(db.get_state(connection, "genres_attempt_at", 0))
        if (outdated or time.time() - last >= args.max_age_hours * 3600) and time.time() - tried >= 3600:
            db.set_state(connection, "genres_attempt_at", int(time.time()))
            started = time.time()
            film_genres = genres.download()
            db.save_genres(connection, film_genres)
            db.set_state(connection, "genres_version", genres.VERSION)
            print(f"Genres of {len(film_genres)} films saved in {time.time() - started:.0f} s.")
    elif args.command == "export":
        export.export(db.connect(config), args.dir)
    elif args.command == "publish-export":
        base = os.path.join(args.public_dir, "data", export.published_name(config["scrape_do"]["token"]))
        if os.path.exists(os.path.join(base, "next")) or \
                time.time() - export.published_at(base) >= args.max_age_hours * 3600:
            connection = db.connect(config)
            db.create_schema(connection)
            if export.export_step(connection, base, args.seconds):
                print(f"Export published in {base}/current.")
            else:
                print("Export continues in the next run.")
    elif args.command == "publish-log":
        base = os.path.join(args.public_dir, "data", export.published_name(config["scrape_do"]["token"]))
        with open(args.log, "rb") as f:
            # Only the end: the log grows for weeks.
            start = max(0, os.path.getsize(args.log) - 300 * args.lines)
            f.seek(start)
            lines = f.read().decode("utf-8", "replace").splitlines(keepends=True)[1 if start else 0:][-args.lines:]
        os.makedirs(base, exist_ok=True)
        with open(os.path.join(base, "log.txt.new"), "w", encoding="utf-8") as f:
            f.writelines(line.replace(config["scrape_do"]["token"], "<token>") for line in lines)
        os.replace(os.path.join(base, "log.txt.new"), os.path.join(base, "log.txt"))
    elif args.command == "note-error":
        db.set_state(db.connect(config), f"error_{args.step}",
                     f"{time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime())}: {args.message}"[:255])
    elif args.command == "stats":
        connection = db.connect(config)
        db.create_schema(connection)
        users, films, ratings, runs = db.stats(connection)
        names = {db.WAITING: "waiting", db.IN_PROGRESS: "in progress", db.DONE: "done", db.MISSING: "missing",
                 db.FAILED: "failed"}
        for status, (count, rating_count) in sorted(users.items()):
            print(f"users {names[status]}: {count}")
        print(f"films: {films}\nratings: {ratings}\nnext user id: {db.get_state(connection, 'next_user_id', 1)}")
        for run in runs:
            print("run", *run)


if __name__ == "__main__":
    main()
