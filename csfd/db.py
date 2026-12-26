"""MariaDB access."""

import functools
import json
import logging
import os
import pickle
import sys
import time

import pymysql

WAITING, IN_PROGRESS, DONE, MISSING, FAILED = range(5)
# users.priority: queued by hand or as a priority user (scraped whole), and scraped again to pick up new ratings, which
# stops at the first page that brings nothing new (ČSFD lists ratings newest first).
PRIORITY, REFRESH = 1, 2

# MySQL server has gone away, lost connection during query, can't connect.
LOST_CONNECTION_ERRORS = (2003, 2006, 2013)
# Deadlock and lock wait timeout: parallel workers upserting the same films. Every write is an idempotent upsert,
# so the statement can simply be repeated.
LOCK_ERRORS = (1205, 1213)
RECONNECT_ATTEMPTS = 5

log = logging.getLogger("csfd")

SCHEMA_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "schema.sql")


def connect(config):
    """Connects to the configured database, creating it first if it doesn't exist yet."""
    section = config["mysql"]
    settings = dict(
        host=section.get("host", "localhost"),
        port=section.getint("port", 3306),
        user=section["user"],
        password=section["password"],
        charset="utf8mb4",
        autocommit=True,
    )
    name = section["database"]
    with pymysql.connect(**settings) as server:
        with server.cursor() as cursor:
            cursor.execute("CREATE DATABASE IF NOT EXISTS `%s` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                           % name.replace("`", "``"))
    return pymysql.connect(database=name, **settings)


def reconnecting(function):
    """Retries a database call after a deadlock, or after reconnecting when the server dropped the connection (both
    seen on NFS)."""

    @functools.wraps(function)
    def wrapper(connection, *args, **kwargs):
        for attempt in range(RECONNECT_ATTEMPTS):
            try:
                return function(connection, *args, **kwargs)
            except (pymysql.err.OperationalError, pymysql.err.InterfaceError) as e:
                code = e.args[0] if e.args else None
                if code in LOCK_ERRORS and attempt < RECONNECT_ATTEMPTS - 1:
                    log.info("Database lock conflict (%s), retrying", e)
                    time.sleep(0.2 * (attempt + 1))
                    continue
                lost = isinstance(e, pymysql.err.InterfaceError) or code in LOST_CONNECTION_ERRORS
                if not lost or attempt == RECONNECT_ATTEMPTS - 1:
                    raise
                log.warning("Database connection lost (%s), reconnecting", e)
                time.sleep(2 ** attempt)
                try:
                    connection.ping(reconnect=True)
                except pymysql.err.Error:
                    pass

    return wrapper


@reconnecting
def create_schema(connection):
    with open(SCHEMA_PATH, encoding="utf-8") as f:
        statements = [s.strip() for s in f.read().split(";")]
    with connection.cursor() as cursor:
        for statement in statements:
            lines = [line for line in statement.splitlines() if not line.strip().startswith("--")]
            if "".join(lines).strip():
                cursor.execute("\n".join(lines))
    ensure_indexes(connection)


# Indexes added after the first deployment; create_schema adds them to existing databases.
EXTRA_INDEXES = [
    ("users", "rating_count", "ALTER TABLE users ADD KEY rating_count (rating_count)"),
    ("users", "name", "ALTER TABLE users ADD KEY name (name)"),
    ("films", "parent_id", "ALTER TABLE films ADD KEY parent_id (parent_id)"),
    ("film_stats", "kind_count", ["ALTER TABLE film_stats ADD COLUMN kind VARCHAR(40) NOT NULL DEFAULT '', "
                                  "ADD KEY kind_count (kind, rating_count), ADD KEY kind_average (kind, average), "
                                  "ADD KEY average (average)",
                                  "UPDATE film_stats s JOIN films f ON f.id = s.film_id SET s.kind = f.kind"]),
]


# Columns added after the first deployment: (table, column, statements). Both are cheap (MariaDB adds nullable
# columns instantly); the film pages read before 26 Oct 2026 are read again for ČSFD's rating.
ADDED_COLUMNS = [
    ("film_pages", "csfd_percent", ["ALTER TABLE film_pages ADD COLUMN csfd_percent TINYINT UNSIGNED NULL, "
                                    "ADD COLUMN csfd_count INT UNSIGNED NULL", "DELETE FROM film_pages"]),
    ("film_stats", "csfd_percent", ["ALTER TABLE film_stats ADD COLUMN csfd_percent TINYINT UNSIGNED NULL, "
                                    "ADD COLUMN csfd_count INT UNSIGNED NULL"]),
    # Half stars (ČSFD since November 2026): a rating is stars + half / 2. INSTANT, so it fails at once rather than
    # copying 140 M ratings.
    ("ratings", "half", ["ALTER TABLE ratings ADD COLUMN half TINYINT UNSIGNED NOT NULL DEFAULT 0, ALGORITHM=INSTANT"]),
]


# Columns widened after the first deployment: (table, column, length, ALTER statement).
WIDENED_COLUMNS = [
    ("films", "slug", 1000, "ALTER TABLE films MODIFY slug VARCHAR(1000) NOT NULL"),
]


@reconnecting
def ensure_indexes(connection):
    with connection.cursor() as cursor:
        for table, column, length, ddl in WIDENED_COLUMNS:
            cursor.execute("SELECT character_maximum_length FROM information_schema.columns WHERE "
                           "table_schema=DATABASE() AND table_name=%s AND column_name=%s", (table, column))
            row = cursor.fetchone()
            if row and row[0] < length:
                cursor.execute(ddl)
        for table, column, statements in ADDED_COLUMNS:
            cursor.execute("SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE() "
                           "AND table_name=%s AND column_name=%s", (table, column))
            if not cursor.fetchone():
                for statement in statements:
                    cursor.execute(statement)
        for table, name, ddl in EXTRA_INDEXES:
            cursor.execute("SELECT 1 FROM information_schema.statistics WHERE table_schema=DATABASE() "
                           "AND table_name=%s AND index_name=%s LIMIT 1", (table, name))
            if not cursor.fetchone():
                for statement in [ddl] if isinstance(ddl, str) else ddl:
                    cursor.execute(statement)


# Users and films per query when rebuilding film_stats. The NFS database drops long-running queries, and one GROUP BY
# over all ratings got too long once there were ~11 M of them.
FILM_STATS_USER_STEP = 5000
FILM_STATS_FILM_STEP = 20000


@reconnecting
def run_statement(connection, sql, params=None):
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        return cursor.fetchall()


@reconnecting
def write_rows(connection, sql, rows):
    """Writes the rows in one transaction. The sql is a REPLACE: a repeated call after a lost connection is harmless."""
    connection.begin()
    with connection.cursor() as cursor:
        cursor.executemany(sql, rows)
    connection.commit()


def server_report(connection):
    """How long the database server has been running (a short time after a lost connection: it restarted) and its
    limits, for the log: there is no other way to see them without SSH."""
    names = ("Uptime", "Aborted_clients", "version", "innodb_buffer_pool_size", "max_allowed_packet", "wait_timeout",
             "net_read_timeout", "max_statement_time")
    wanted = ", ".join(f"'{name}'" for name in names)
    rows = (run_statement(connection, f"SHOW GLOBAL STATUS WHERE variable_name IN ({wanted})")
            + run_statement(connection, f"SHOW GLOBAL VARIABLES WHERE variable_name IN ({wanted})"))
    return ", ".join(f"{name} {value}" for name, value in rows)


# film_stats' secondary indexes (as in schema.sql), built after the rows are written.
# The count keys also hold the average, so the film list by average above a minimum count (FORCE INDEX in
# web/index.php) reads the index alone: looking up 7 500 rows took 10 s on NFS.
FILM_STATS_KEYS = {"rating_count": "rating_count, average", "average": "average",
                   "kind_count": "kind, rating_count, average", "kind_average": "kind, average"}


def kill_leftover_film_stats_queries(connection):
    """A rebuild killed by NFS can leave its statement running in the database, holding film_stats_new; the next
    rebuild would then wait for it until it is killed too."""
    for (thread,) in run_statement(
            connection, "SELECT id FROM information_schema.processlist WHERE id <> CONNECTION_ID() "
                        "AND user = SUBSTRING_INDEX(CURRENT_USER(), '@', 1) AND info LIKE '%%film\\_stats\\_new%%'"):
        log.warning("Killing a leftover film stats query (thread %s)", thread)
        try:
            run_statement(connection, f"KILL QUERY {int(thread)}")
        except pymysql.err.Error as e:
            log.warning("Could not kill it: %s", e)


# Where a rebuild that reads every rating keeps what it has read so far, so a rebuild that doesn't fit one scheduled
# task continues in the next one. A rebuild older than this starts over: too many ratings changed meanwhile.
DEFAULT_STATE_DIR = os.path.expanduser("~/csfd-state")
SCAN_MAX_AGE = 24 * 3600
# The writing of film_stats starts only with this much of the time budget left (at 60 M ratings the reading alone
# took longer than the 7 minute limit; writing 400 k rows with the indexes takes 1-2 minutes on NFS).
FILM_STATS_WRITE_SECONDS = 150


def scan_path(state_dir, name):
    return os.path.join(state_dir or DEFAULT_STATE_DIR, f"{name}.pickle")


def load_scan(path):
    """The saved state of an unfinished rebuild, or None (none, unreadable or too old)."""
    try:
        with open(path, "rb") as f:
            scan = pickle.load(f)
    except (OSError, pickle.UnpicklingError, EOFError):
        return None
    return scan if time.time() - scan.get("started_at", 0) < SCAN_MAX_AGE else None


def save_scan(path, scan):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "wb") as f:
        pickle.dump(scan, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(path + ".tmp", path)


def drop_scan(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


def new_scan(connection, **data):
    (low, high), = run_statement(connection, "SELECT MIN(user_id), MAX(user_id) FROM ratings")
    return {"started_at": time.time(), "next": low or 0, "high": high if high is not None else -1, **data}


def scan_ratings(connection, scan, path, columns, consume, deadline, progress):
    """Reads ratings user range by user range from scan["next"] up to scan["high"], handing each range's rows to
    consume, until the deadline (None = none). Every range read is saved (a few at a time), so a run stopped by the
    time limit loses only the last few. Returns True when everything was read."""
    # Plain reads of a primary key range: with a GROUP BY per range (probably a temporary table each time) the
    # rebuild was killed after 4 minutes on 16 M ratings on NFS, while reading every rating was fast.
    number = 0
    while scan["next"] <= scan["high"]:
        if deadline is not None and time.time() > deadline:
            save_scan(path, scan)
            return False
        start = scan["next"]
        consume(run_statement(connection, f"SELECT {columns} FROM ratings WHERE user_id BETWEEN %s AND %s",
                              (start, start + FILM_STATS_USER_STEP - 1)))
        scan["next"] = start + FILM_STATS_USER_STEP
        number += 1
        if number % 10 == 0:
            save_scan(path, scan)
            progress(f"read users up to {min(scan['next'], scan['high']):,} of {scan['high']:,}")
    save_scan(path, scan)
    return True


def refresh_film_stats(connection, state_dir=None, seconds=0):
    """Rebuilds film_stats from ratings and swaps it in atomically. Sums are read in short queries and added up here,
    so the database only writes the final rows. With seconds, stops reading when they're up and continues in the
    next call; returns True once film_stats was replaced."""
    started = time.time()
    deadline = started + seconds if seconds else None
    progress = lambda phase: set_state(connection, "film_stats_progress", f"{phase} ({time.time() - started:.0f} s)")
    kill_leftover_film_stats_queries(connection)
    path = scan_path(state_dir, "film-stats")
    scan = load_scan(path)
    if scan is None:
        set_state(connection, "film_stats_started_at", int(time.time()))
        scan = new_scan(connection, counts={}, sums={})
    counts, sums = scan["counts"], scan["sums"]
    # Read whole by an earlier run: this one has the step's time for the writing, whatever `seconds` says. (With the
    # 80 s of run-crawl.sh, less than FILM_STATS_WRITE_SECONDS, the writing never started, 18 to 26 Dec 2026.)
    read_before = scan["next"] > scan["high"]

    def consume(rows):
        for film_id, halves in rows:
            counts[film_id] = counts.get(film_id, 0) + 1
            sums[film_id] = sums.get(film_id, 0) + halves / 2

    if (not scan_ratings(connection, scan, path, "film_id, stars * 2 + half", consume, deadline, progress)
            or deadline is not None and not read_before and deadline - time.time() < FILM_STATS_WRITE_SECONDS):
        progress(f"read users up to {min(scan['next'], scan['high']):,} of {scan['high']:,}, continuing in the next run")
        return False
    progress("read all ratings, reading kinds and titles")
    # Only the rated films' kinds and titles are kept (each kind string once): all films' may not fit the task's memory.
    kinds, titles = {}, {}
    (low, high), = run_statement(connection, "SELECT MIN(id), MAX(id) FROM films")
    for start in range(low or 0, (high or -1) + 1, FILM_STATS_FILM_STEP):
        for film_id, kind, title in run_statement(
                connection, "SELECT id, kind, title FROM films WHERE id BETWEEN %s AND %s",
                (start, start + FILM_STATS_FILM_STEP - 1)):
            if film_id in counts:
                kinds[film_id] = sys.intern(kind or "")
                titles[film_id] = title
    csfd = {film_id: (percent, count) for film_id, percent, count in run_statement(
        connection, "SELECT film_id, csfd_percent, csfd_count FROM film_pages WHERE csfd_percent IS NOT NULL")}
    rows = [(film_id, count, round(sums[film_id] / count, 3), kinds.get(film_id, ""), titles.get(film_id, ""),
             *csfd.get(film_id, (None, None)))
            for film_id, count in sorted(counts.items())]

    def execute(sql):
        # Fails instead of waiting for a lock until NFS kills the task (set again each time: a reconnect resets it).
        run_statement(connection, "SET SESSION lock_wait_timeout = 60")
        return run_statement(connection, sql)

    progress("creating film_stats_new")
    execute("DROP TABLE IF EXISTS film_stats_new")
    execute("CREATE TABLE IF NOT EXISTS film_stats_new LIKE film_stats")
    # Writing 150 k rows into the table with its four secondary indexes was stopped by the 5 minute limit on NFS. The
    # rows go in by primary key and the indexes are built afterwards, in one pass. Every 10 000 rows are saved, so a
    # lost connection (the end of several rebuilds in December 2026) repeats only the last ones.
    keys = [row[0] for row in execute(
        "SELECT DISTINCT index_name FROM information_schema.statistics WHERE table_schema=DATABASE() "
        "AND table_name='film_stats_new' AND index_name <> 'PRIMARY'")]
    changes = [f"DROP KEY {key}" for key in keys]
    if not execute("SELECT 1 FROM information_schema.columns WHERE table_schema=DATABASE() "
                   "AND table_name='film_stats_new' AND column_name='title'"):
        # Added 26 Oct 2026; the swap below brings it to an existing database.
        changes.append("ADD COLUMN title VARCHAR(300) NOT NULL DEFAULT ''")
    if changes:
        execute("ALTER TABLE film_stats_new " + ", ".join(changes))
    for start in range(0, len(rows), 10000):
        progress(f"writing rows {start:,}/{len(rows):,}")
        write_rows(connection, "REPLACE INTO film_stats_new (film_id, rating_count, average, kind, title, csfd_percent, "
                               "csfd_count) VALUES (%s, %s, %s, %s, %s, %s, %s)", rows[start:start + 10000])
    progress("building indexes")
    execute("ALTER TABLE film_stats_new " + ", ".join(f"ADD KEY {key} ({columns})"
                                                      for key, columns in FILM_STATS_KEYS.items()))
    # The web's title search: LIKE over the films table took over a minute on NFS.
    progress("building the search index")
    execute("ALTER TABLE film_stats_new ADD FULLTEXT KEY title (title)")
    progress("swapping tables")
    execute("RENAME TABLE film_stats TO film_stats_old, film_stats_new TO film_stats")
    execute("DROP TABLE film_stats_old")

    # The kinds for the film list's filter, so the page doesn't count them on every load.
    per_kind = {}
    for _, _, _, kind, *_ in rows:
        per_kind[kind] = per_kind.get(kind, 0) + 1
    top = sorted(per_kind, key=lambda kind: (-per_kind[kind], kind))[:15]
    while len(json.dumps(top, ensure_ascii=False)) > 255:  # crawl_state.value is VARCHAR(255)
        top.pop()
    set_state(connection, "film_kinds", json.dumps(top, ensure_ascii=False))
    set_state(connection, "film_stats_at", int(time.time()))
    set_state(connection, "film_stats_progress", f"done, the last part in {time.time() - started:.0f} s")
    drop_scan(path)
    return True


def refresh_series_stats(connection, state_dir=None, seconds=0):
    """Rebuilds series_stats from the episode ratings. Ratings are read in short queries per range of users and the
    episodes picked out here: joining films in the query made MariaDB scan all episode ratings for every range.
    With seconds, continues in the next call like refresh_film_stats; returns True once series_stats was replaced."""
    started = time.time()
    deadline = started + seconds if seconds else None
    path = scan_path(state_dir, "series-stats")
    scan = load_scan(path)
    if scan is None:
        episode_series, season_series = {}, {}
        (low, high), = run_statement(connection, "SELECT MIN(id), MAX(id) FROM films")
        for start in range(low or 0, (high or -1) + 1, FILM_STATS_FILM_STEP):
            for film_id, parent_id, kind in run_statement(
                    connection, "SELECT id, parent_id, kind FROM films WHERE kind IN ('série', 'epizoda') "
                                "AND parent_id IS NOT NULL AND id BETWEEN %s AND %s",
                    (start, start + FILM_STATS_FILM_STEP - 1)):
                (season_series if kind == "série" else episode_series)[film_id] = parent_id
        episode_series = {episode: season_series.get(parent, parent) for episode, parent in episode_series.items()}
        scan = new_scan(connection, episode_series=episode_series, spread_sums={}, users={}, episodes={})
    episode_series, spread_sums, users, episodes = (scan["episode_series"], scan["spread_sums"], scan["users"],
                                                    scan["episodes"])

    def consume(rows):
        per_user = {}  # (user, series) -> [count, sum, sum of squares]; a range holds all of its users' ratings.
        for user_id, film_id, halves in rows:
            series = episode_series.get(film_id)
            if series is None:
                continue
            stars = halves / 2
            episodes.setdefault(series, set()).add(film_id)
            sums = per_user.setdefault((user_id, series), [0, 0, 0])
            sums[0] += 1
            sums[1] += stars
            sums[2] += stars * stars
        for (_, series), (count, total, squares) in per_user.items():
            if count >= 3:
                spread_sums[series] = spread_sums.get(series, 0.0) + max(0.0, squares / count - (total / count) ** 2) ** 0.5
                users[series] = users.get(series, 0) + 1

    progress = lambda phase: set_state(connection, "series_stats_progress", f"{phase} ({time.time() - started:.0f} s)")
    if not scan_ratings(connection, scan, path, "user_id, film_id, stars * 2 + half", consume, deadline, progress):
        progress(f"read users up to {min(scan['next'], scan['high']):,} of {scan['high']:,}, continuing in the next run")
        return False
    rows = [(series, users[series], len(episodes[series]), round(spread_sums[series] / users[series], 3))
            for series in sorted(users)]
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION lock_wait_timeout = 60")
        cursor.execute("DROP TABLE IF EXISTS series_stats_new")
        cursor.execute("CREATE TABLE series_stats_new LIKE series_stats")
        for start in range(0, len(rows), 10000):
            cursor.executemany("INSERT INTO series_stats_new (series_id, users, episodes, spread) VALUES (%s, %s, %s, %s)",
                               rows[start:start + 10000])
        cursor.execute("RENAME TABLE series_stats TO series_stats_old, series_stats_new TO series_stats")
        cursor.execute("DROP TABLE series_stats_old")
    set_state(connection, "series_stats_at", int(time.time()))
    set_state(connection, "series_stats_progress", "done")
    drop_scan(path)
    return True


@reconnecting
def save_genres(connection, film_genres):
    """Replaces film_genres with {film ID: set of genres}, swapping the new table in atomically."""
    rows = [(film, genre) for film, genres in film_genres.items() for genre in genres]
    with connection.cursor() as cursor:
        cursor.execute("SET SESSION lock_wait_timeout = 60")
        cursor.execute("DROP TABLE IF EXISTS film_genres_new")
        cursor.execute("CREATE TABLE film_genres_new LIKE film_genres")
        # Like film_stats: inserting into the table with its secondary index was stopped by the time limit on NFS.
        cursor.execute("ALTER TABLE film_genres_new DROP KEY genre")
        connection.begin()
        for start in range(0, len(rows), 10000):
            cursor.executemany("INSERT INTO film_genres_new (film_id, genre) VALUES (%s, %s)", rows[start:start + 10000])
        connection.commit()
        cursor.execute("ALTER TABLE film_genres_new ADD KEY genre (genre, film_id)")
        # ČSFD's own genres win where its page was read; "antologie" stays, since ČSFD has no such genre.
        cursor.execute("DELETE n FROM film_genres_new n JOIN film_pages p ON p.film_id = n.film_id "
                       "WHERE n.genre <> 'antologie'")
        cursor.execute("INSERT IGNORE INTO film_genres_new (film_id, genre) SELECT film_id, genre FROM csfd_genres")
        # Left behind by a run killed between the two statements, it made every later download fail.
        cursor.execute("DROP TABLE IF EXISTS film_genres_old")
        cursor.execute("RENAME TABLE film_genres TO film_genres_old, film_genres_new TO film_genres")
        cursor.execute("DROP TABLE film_genres_old")
    set_state(connection, "genres_at", int(time.time()))


@reconnecting
def films_without_genres(connection, min_ratings, limit):
    """Films with at least min_ratings ratings whose ČSFD page wasn't read yet, the best rated first: those are the
    ones the recommendations show at the top."""
    # Two plain reads and the difference in Python: the LEFT JOIN, sorted by the average, ran past the step's two
    # minutes on NFS once most films had their page read (Dec 2026).
    read = {row[0] for row in run_statement(connection, "SELECT film_id FROM film_pages")}
    films = run_statement(connection, "SELECT film_id, average FROM film_stats WHERE rating_count >= %s",
                          (min_ratings,))
    films = sorted((row for row in films if row[0] not in read), key=lambda row: (-row[1], row[0]))
    return [row[0] for row in films[:limit]]


@reconnecting
def save_film_pages(connection, pages):
    """Stores [(film ID, parse.FilmPage)] read from the films' ČSFD pages, in one transaction (single writes are slow
    on NFS). In film_genres, which the web reads, the genres replace Wikidata's (except "antologie", which ČSFD
    doesn't have); ČSFD's rating goes to film_pages and film_stats."""
    if not pages:
        return
    ids = [film_id for film_id, _ in pages]
    rows = [(film_id, genre) for film_id, page in pages for genre in page.genres]
    marks = ",".join(["%s"] * len(ids))
    connection.begin()
    try:
        with connection.cursor() as cursor:
            cursor.execute(f"DELETE FROM csfd_genres WHERE film_id IN ({marks})", ids)
            cursor.execute(f"DELETE FROM film_genres WHERE film_id IN ({marks}) AND genre <> 'antologie'", ids)
            if rows:
                cursor.executemany("INSERT INTO csfd_genres (film_id, genre) VALUES (%s, %s)", rows)
                cursor.executemany("INSERT IGNORE INTO film_genres (film_id, genre) VALUES (%s, %s)", rows)
            cursor.executemany("INSERT INTO film_pages (film_id, fetched_at, csfd_percent, csfd_count) "
                               "VALUES (%s, NOW(), %s, %s) ON DUPLICATE KEY UPDATE fetched_at=VALUES(fetched_at), "
                               "csfd_percent=VALUES(csfd_percent), csfd_count=VALUES(csfd_count)",
                               [(film_id, page.percent, page.rating_count) for film_id, page in pages])
            cursor.executemany("UPDATE film_stats SET csfd_percent=%s, csfd_count=%s WHERE film_id=%s",
                               [(page.percent, page.rating_count, film_id) for film_id, page in pages])
        connection.commit()
    except BaseException:
        connection.rollback()
        raise


@reconnecting
def get_state(connection, name, default=None):
    with connection.cursor() as cursor:
        cursor.execute("SELECT value FROM crawl_state WHERE name=%s", (name,))
        row = cursor.fetchone()
    return row[0] if row else default


@reconnecting
def clear_state(connection, name):
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM crawl_state WHERE name=%s", (name,))


@reconnecting
def set_state(connection, name, value):
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO crawl_state (name, value) VALUES (%s, %s) ON DUPLICATE KEY UPDATE value=VALUES(value)",
            (name, str(value)),
        )


@reconnecting
def add_users(connection, user_ids):
    with connection.cursor() as cursor:
        cursor.executemany("INSERT IGNORE INTO users (id) VALUES (%s)", [(i,) for i in user_ids])


@reconnecting
def prioritize_users(connection, user_ids, rescrape_hours=None):
    """Moves users to the front of the queue unless they are already scraped; with rescrape_hours, also users
    scraped longer ago than that, so their new ratings show up. Safe to repeat on every run."""
    with connection.cursor() as cursor:
        # Constants in the text: executemany can't take parameters after VALUES (...).
        cursor.executemany(f"INSERT INTO users (id, priority) VALUES (%s, {PRIORITY}) ON DUPLICATE KEY UPDATE "
                           f"priority = IF(status = {DONE} OR priority = {REFRESH}, priority, {PRIORITY})",
                           [(user_id,) for user_id in user_ids])
        if rescrape_hours is not None and user_ids:
            cursor.execute(f"UPDATE users SET status=%s, pages_done=0, priority=%s, error=NULL "
                           f"WHERE id IN ({','.join(['%s'] * len(user_ids))}) AND status=%s "
                           f"AND scraped_at < NOW() - INTERVAL %s HOUR",
                           (WAITING, REFRESH, *user_ids, DONE, rescrape_hours))


@reconnecting
def rescrape_users_fully(connection, user_ids):
    """Forgets the users' stored ratings and queues them for a scrape of every page, so ratings changed further back
    in the list or deleted on ČSFD are caught too (a refresh reads only up to the first unchanged page)."""
    if not user_ids:
        return
    marks = ','.join(['%s'] * len(user_ids))
    with connection.cursor() as cursor:
        cursor.execute(f"DELETE FROM ratings WHERE user_id IN ({marks})", user_ids)
        cursor.execute(f"UPDATE users SET status=%s, pages_done=0, priority={PRIORITY}, error=NULL WHERE id IN ({marks})",
                       (WAITING, *user_ids))


@reconnecting
def save_fans(connection, user_id, fan_ids):
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM fans WHERE user_id=%s", (user_id,))
        cursor.executemany("INSERT INTO fans (user_id, fan_id) VALUES (%s, %s)", [(user_id, fan) for fan in fan_ids])


@reconnecting
def get_fans(connection, user_ids):
    if not user_ids:
        return []
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT DISTINCT fan_id FROM fans WHERE user_id IN ({','.join(['%s'] * len(user_ids))}) "
                       f"ORDER BY fan_id", user_ids)
        return [row[0] for row in cursor.fetchall()]


@reconnecting
def requeue_user(connection, user_id):
    """Scrape the user again from the first page (keeps ratings already stored, updates changed ones)."""
    with connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO users (id, priority) VALUES (%s, 1) "
            "ON DUPLICATE KEY UPDATE status=%s, priority=1, pages_done=0, error=NULL",
            (user_id, WAITING),
        )


@reconnecting
def reset_interrupted(connection):
    with connection.cursor() as cursor:
        cursor.execute("UPDATE users SET status=%s WHERE status=%s", (WAITING, IN_PROGRESS))


@reconnecting
def claim_waiting_user(connection):
    with connection.cursor() as cursor:
        cursor.execute("SELECT id, pages_done, priority FROM users WHERE status=%s ORDER BY priority DESC, id LIMIT 1",
                       (WAITING,))
        row = cursor.fetchone()
        if row:
            cursor.execute("UPDATE users SET status=%s WHERE id=%s", (IN_PROGRESS, row[0]))
    return row


@reconnecting
def save_page(connection, user_id, page, page_number):
    """Stores one parsed ratings page and records it as done for the user. Returns how many of its ratings were new
    or changed."""
    changed = 0
    # Writing films in ID order makes parallel workers lock shared rows in the same order, which avoids most deadlocks.
    ratings = sorted(page.ratings, key=lambda r: r.film_id)
    with connection.cursor() as cursor:
        if ratings:
            cursor.executemany(
                "INSERT INTO films (id, parent_id, slug, title, year, kind) VALUES (%s, %s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE parent_id=VALUES(parent_id), slug=VALUES(slug), title=VALUES(title), "
                "year=VALUES(year), kind=VALUES(kind)",
                [(r.film_id, r.parent_id, r.slug[:1000], r.title[:300], r.year, r.kind[:40]) for r in ratings],
            )
            changed = cursor.executemany(
                "INSERT INTO ratings (user_id, film_id, stars, half, rated_on) VALUES (%s, %s, %s, %s, %s) "
                "ON DUPLICATE KEY UPDATE stars=VALUES(stars), half=VALUES(half), rated_on=VALUES(rated_on)",
                [(user_id, r.film_id, int(r.stars), int(r.stars * 2) % 2, r.rated_on) for r in ratings],
            )
        cursor.execute(
            "UPDATE users SET slug=COALESCE(%s, slug), name=COALESCE(%s, name), page_count=%s, pages_done=%s "
            "WHERE id=%s",
            (page.user_slug and page.user_slug[:100], page.user_name and page.user_name[:100], page.page_count, page_number,
             user_id),
        )
    return changed


@reconnecting
def finish_user(connection, user_id, status, error=None):
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE users SET status=%s, error=%s, scraped_at=NOW(), "
            "rating_count=(SELECT COUNT(*) FROM ratings WHERE user_id=%s) WHERE id=%s",
            (status, error[:255] if error else None, user_id, user_id),
        )


@reconnecting
def release_user(connection, user_id):
    """Puts an unfinished user back in the queue; the next run continues after pages_done."""
    with connection.cursor() as cursor:
        cursor.execute("UPDATE users SET status=%s WHERE id=%s", (WAITING, user_id))


@reconnecting
def start_run(connection):
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO crawl_runs (started_at) VALUES (NOW())")
        return cursor.lastrowid


@reconnecting
def close_killed_runs(connection):
    """Marks runs that never recorded their end; called while holding the crawl lock, so none of them is running."""
    with connection.cursor() as cursor:
        cursor.execute("UPDATE crawl_runs SET stop_reason='killed before it could finish' "
                       "WHERE finished_at IS NULL AND stop_reason IS NULL")


@reconnecting
def update_run(connection, run_id, stats, fetcher, stop_reason=None):
    """Saves a run's counters; with stop_reason also its end. Called every minute too, so a killed run keeps them."""
    with connection.cursor() as cursor:
        cursor.execute(
            "UPDATE crawl_runs SET requests=%s, credits_used=%s, credits_remaining=%s, users_done=%s, ratings_saved=%s"
            + (", finished_at=NOW(), stop_reason=%s" if stop_reason else "") + " WHERE id=%s",
            (fetcher.requests, fetcher.credits_used, fetcher.credits_remaining, stats["users"], stats["ratings"])
            + ((stop_reason[:255],) if stop_reason else ()) + (run_id,),
        )


@reconnecting
def stats(connection):
    with connection.cursor() as cursor:
        cursor.execute("SELECT status, COUNT(*), SUM(rating_count) FROM users GROUP BY status")
        users = {row[0]: (row[1], int(row[2] or 0)) for row in cursor.fetchall()}
        cursor.execute("SELECT COUNT(*) FROM films")
        films = cursor.fetchone()[0]
        cursor.execute("SELECT COUNT(*) FROM ratings")
        ratings = cursor.fetchone()[0]
        cursor.execute(
            "SELECT started_at, finished_at, requests, credits_used, credits_remaining, users_done, ratings_saved, "
            "stop_reason FROM crawl_runs ORDER BY id DESC LIMIT 5"
        )
        runs = cursor.fetchall()
    return users, films, ratings, runs
