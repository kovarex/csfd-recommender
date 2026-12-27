<?php
// Shared helpers for the database browser.

const STATUS_NAMES = [0 => 'čeká', 1 => 'stahuje se', 2 => 'hotovo', 3 => 'neexistuje', 4 => 'chyba'];
const PAGE_SIZE = 100;
// Genre keys in the film_genres table (csfd/genres.py) and their names.
const GENRE_NAMES = ['scifi' => 'sci-fi', 'fantasy' => 'fantasy', 'horor' => 'horor', 'thriller' => 'thriller',
  'krimi' => 'krimi', 'akcni' => 'akční', 'dobrodruzny' => 'dobrodružný', 'komedie' => 'komedie', 'drama' => 'drama',
  'romanticky' => 'romantický', 'animovany' => 'animovaný', 'anime' => 'anime', 'dokumentarni' => 'dokumentární',
  'valecny' => 'válečný', 'western' => 'western', 'historicky' => 'historický', 'zivotopisny' => 'životopisný',
  'muzikal' => 'muzikál', 'rodinny' => 'rodinný', 'mysteriozni' => 'mysteriózní', 'antologie' => 'antologie'];
// Columns of ČSFD's rating (read from the film's ČSFD page, see crawl film-genres) and ours (from the scraped ratings),
// side by side: ours differs, since only part of ČSFD's users is scraped. Filled by rating_cells in index.php.
const RATING_HEADERS = '<th class="num">ČSFD</th><th class="num">Naše</th>';
// Not a ČSFD kind: the episodes of series that are anthologies (see allowed_films in index.php).
const ANTHOLOGY_EPISODE = 'antologická epizoda';
// A series counts as an anthology when Wikidata says so (genre "antologie") and the same viewer rates its episodes
// differently enough (series_stats.spread, over at least ANTHOLOGY_MIN_USERS viewers). Wikidata also calls season
// anthologies like True Detective or The White Lotus anthologies, where a season is one story; their spread was
// 0.44-0.60, against 0.65-0.86 for Love, Death & Robots, Black Mirror, Inside No. 9 or The Twilight Zone (21 Oct 2026).
const ANTHOLOGY_MIN_SPREAD = 0.62;
const ANTHOLOGY_MIN_USERS = 20;
// Anthologies Wikidata doesn't mark: ČSFD IDs.
const EXTRA_ANTHOLOGIES = [1193901 /* Kabinet kuriozit Guillerma del Tora */];
// Series Wikidata marks as anthologies that tell one story: ČSFD IDs.
const NOT_ANTHOLOGIES = [484253 /* Proč? 13x proto */];
// Kinds the recommendations show unless others are chosen. Concerts, nature series and the like are rated mostly by
// their fans, so their high averages say little about anyone else, and they crowded the top of the list.
const DEFAULT_RECOMMEND_KINDS = ['film', 'TV film', 'seriál', ANTHOLOGY_EPISODE];
// Lists on the recommendations page: key => [tab label, explanation].
const RECOMMEND_LISTS = [
  'best' => ['Nejlepší pro tebe', 'Filmy s nejvyšším odhadem hodnocení.'],
  'above' => ['Perly', 'Kde je odhad pro tebe nejvíc nad odhadem pro průměrného diváka.'],
  'below' => ['Osobní odpady', 'Kde je odhad pro tebe nejvíc pod odhadem pro průměrného diváka.'],
  'opposite' => ['Nejdál od vkusu', 'Filmy, jejichž „chuť“ jde nejvíc proti tvé, bez ohledu na to, jak jsou dobré.'],
  'match' => ['Nejblíž vkusu', 'Filmy, jejichž „chuť“ je nejblíž tvé, bez ohledu na to, jak jsou dobré.'],
  'users' => ['Podobní uživatelé', 'Uživatelé s nejpodobnějším a nejodlišnějším vkusem (aspoň 200 hodnocení).'],
];

function config(): array
{
  static $config = null;
  if ($config === null)
  {
    $path = getenv('CSFD_WEB_CONFIG') ?: '/home/protected/csfd-web.ini';
    $config = @parse_ini_file($path, true, INI_SCANNER_RAW);
    if ($config === false)
      fail("Config $path not found. It is created by deploy-web.sh.");
  }
  return $config;
}

function db(): mysqli
{
  static $db = null;
  if ($db === null)
  {
    $c = config()['mysql'];
    mysqli_report(MYSQLI_REPORT_ERROR | MYSQLI_REPORT_STRICT);
    $db = new mysqli($c['host'] ?? 'localhost', $c['user'], $c['password'], $c['database'], (int)($c['port'] ?? 3306));
    $db->set_charset('utf8mb4');
  }
  return $db;
}

function query(string $sql, array $params = []): array
{
  $started = microtime(true);
  $statement = db()->prepare($sql);
  if ($params)
    $statement->bind_param(str_repeat('s', count($params)), ...array_map('strval', $params));
  $statement->execute();
  $result = $statement->get_result();
  $rows = $result ? $result->fetch_all(MYSQLI_ASSOC) : [];
  $GLOBALS['query_seconds'] = ($GLOBALS['query_seconds'] ?? 0) + microtime(true) - $started;
  return $rows;
}

/** [ID => true] from the query's first column, row by row: fetch_all takes about 400 B for each of 100 000s of rows. */
function id_set(string $sql, array $params = []): array
{
  $started = microtime(true);
  $statement = db()->prepare($sql);
  if ($params)
    $statement->bind_param(str_repeat('s', count($params)), ...array_map('strval', $params));
  $statement->execute();
  $statement->bind_result($id);
  $ids = [];
  while ($statement->fetch())
    $ids[(int)$id] = true;
  $statement->close();
  $GLOBALS['query_seconds'] = ($GLOBALS['query_seconds'] ?? 0) + microtime(true) - $started;
  return $ids;
}

function value(string $sql, array $params = [])
{
  $rows = query($sql, $params);
  return $rows ? reset($rows[0]) : null;
}

function require_password(): void
{
  // Optional: with no password configured the pages are public (the user's choice, 18 Oct 2026).
  $password = config()['web']['password'] ?? '';
  if ($password === '' || hash_equals($password, $_SERVER['PHP_AUTH_PW'] ?? ''))
    return;
  header('WWW-Authenticate: Basic realm="ČSFD recommender"');
  http_response_code(401);
  exit('Přihlášení je potřeba.');
}

function fail(string $message): void
{
  http_response_code(500);
  exit(htmlspecialchars($message));
}

function h($text): string
{
  return htmlspecialchars((string)$text, ENT_QUOTES);
}

function n($number): string
{
  return number_format((float)$number, 0, ',', "\u{00a0}");
}

/** 0 = odpad, otherwise 0.5-5 in half stars (ČSFD has half stars since November 2026). */
function stars(float $stars): string
{
  if ($stars <= 0)
    return 'odpad';
  $whole = (int)floor($stars);
  $half = $stars - $whole >= 0.5;
  return str_repeat('★', $whole) . ($half ? '½' : '') . str_repeat('☆', 5 - $whole - ($half ? 1 : 0));
}

// A rating in SQL: whole stars plus the half column.
const STARS_SQL = '(stars + half / 2)';

/** [film ID => stars] of everything the user has rated. */
function user_ratings(int $userId): array
{
  $ratings = [];
  foreach (query('SELECT film_id, ' . STARS_SQL . ' AS stars FROM ratings WHERE user_id=?', [$userId]) as $r)
    $ratings[(int)$r['film_id']] = (float)$r['stars'];
  return $ratings;
}

function url(array $params): string
{
  return '?' . http_build_query(array_filter($params, fn($v) => $v !== null && $v !== ''));
}

function page_number(): int
{
  return max(1, (int)($_GET['p'] ?? 1));
}

function pager(int $total): string
{
  $pages = max(1, (int)ceil($total / PAGE_SIZE));
  $current = min(page_number(), $pages);
  if ($pages == 1)
    return '';
  $links = [];
  foreach ([1, $current - 1, $current + 1, $pages] as $p)
    if ($p >= 1 && $p <= $pages && $p != $current)
      $links[$p] = '<a href="' . h(url(['p' => $p] + $_GET)) . '">' . $p . '</a>';
  ksort($links);
  return '<p class="pager">Stránka ' . $current . ' z ' . n($pages) . ' &nbsp; ' . implode(' ', $links) . '</p>';
}

/** The requested sort column and direction, limited to the allowed columns. */
function sort_param(array $allowed, string $default, string $defaultDirection): array
{
  $sort = in_array($_GET['sort'] ?? '', $allowed, true) ? $_GET['sort'] : $default;
  $direction = ($_GET['dir'] ?? '') === 'asc' ? 'asc' : (($_GET['dir'] ?? '') === 'desc' ? 'desc' : $defaultDirection);
  return [$sort, $direction];
}

/** A column header that sorts by the column; clicking the current sort column flips the direction. */
function sort_header(string $label, string $key, string $firstDirection, string $class = ''): string
{
  $current = $_GET['sort'] ?? null;
  $direction = $_GET['dir'] ?? null;
  $active = $current === $key;
  $next = $active ? ($direction === 'asc' ? 'desc' : 'asc') : $firstDirection;
  $arrow = $active ? ($direction === 'asc' ? ' ▲' : ' ▼') : '';
  $link = url(['sort' => $key, 'dir' => $next, 'p' => null] + $_GET);
  return '<th class="' . $class . '"><a class="sort" href="' . h($link) . '">' . h($label) . $arrow . '</a></th>';
}

/** A time for display in Prague time. Takes a Unix timestamp, or a DATETIME written by the database with NOW(). */
function local_time($time): string
{
  static $dbOffset = null;
  if ($time === null || $time === '')
    return '–';
  if (!is_numeric($time))
  {
    // NOW() is in the database server's time zone (UTC on NFS); ask it rather than assume.
    $dbOffset ??= (int)value('SELECT TIMESTAMPDIFF(SECOND, UTC_TIMESTAMP(), NOW())');
    $time = strtotime($time . ' UTC') - $dbOffset;
  }
  return (new DateTime('@' . (int)$time))->setTimezone(new DateTimeZone('Europe/Prague'))->format('j. n. Y H:i');
}

function csfd_film_url(int $id, string $slug, $parentId): string
{
  return 'https://www.csfd.cz/film/' . ($parentId ? (int)$parentId . '/' : '') . $id . '-' . $slug . '/prehled/';
}

function film_link(array $row): string
{
  $title = h($row['title']) . ($row['year'] ? ' (' . (int)$row['year'] . ')' : '');
  return '<a href="' . h(url(['view' => 'film', 'id' => $row['film_id']])) . '">' . $title . '</a>' .
         ' <small>(<a href="' . h(csfd_film_url((int)$row['film_id'], $row['slug'], $row['parent_id'])) . '">csfd</a>)</small>';
}

// ČSFD's percentage is the average rating times 20 (odpad = 0 %); ours is computed from the scraped ratings.
function percent($average): string
{
  return round((float)$average * 20) . "\u{00a0}%";
}

function user_link(array $row): string
{
  return '<a href="' . h(url(['view' => 'user', 'id' => $row['user_id']])) . '">' . h($row['name'] ?? '#' . $row['user_id']) . '</a>';
}

// The browser extension signed by Mozilla, see publish-extension.py.
const EXTENSION = __DIR__ . '/odhady.xpi';

function header_html(string $title): void
{
  ?><!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title><?= h($title) ?> · ČSFD recommender</title>
<link rel="stylesheet" href="style.css">
</head>
<body>
<nav>
  <a href="?">Přehled</a>
  <a href="?view=users">Uživatelé</a>
  <a href="?view=films">Filmy</a>
  <?php if (is_file(EXTENSION)): ?><a href="?view=extension">Rozšíření</a><?php endif ?>

  <form><input type="hidden" name="view" value="search"><input name="q" placeholder="Hledat film nebo uživatele" value="<?= h($_GET['q'] ?? '') ?>"></form>
</nav>
<main>
<h1><?= h($title) ?></h1>
<?php
}

function footer_html(): void
{
  printf("</main>\n<!-- %.3f s, database %.3f s -->\n</body>\n</html>\n",
         microtime(true) - $_SERVER['REQUEST_TIME_FLOAT'], $GLOBALS['query_seconds'] ?? 0);
}
