<?php
// Remembers results that take long to compute: a page shows the remembered one at once, and when it is getting old, it
// is computed again after the page was sent, for the next visit. csfd/warm_pages.py visits the main pages on every
// run of the scraper, so they are ready before anyone opens them.

/** Folder of the remembered results, null when they can't be stored or are turned off by cache=off in [web]. */
function cache_folder(): ?string
{
  static $folder = false;
  if ($folder === false)
  {
    $folder = config()['web']['cache'] ?? sys_get_temp_dir() . '/csfd-cache';
    if ($folder === 'off' || (!is_dir($folder) && !@mkdir($folder, 0700, true) && !is_dir($folder)) || !is_writable($folder))
      $folder = null;
  }
  return $folder;
}

/** Changes with the code, so a new version of the pages never reads results stored by the old one. */
function code_version(): string
{
  static $version = null;
  return $version ??= md5(implode(array_map('md5_file', glob(__DIR__ . '/*.php'))));
}

/**
 * The result of $compute (anything JSON can hold) under the given key. It is used as it is for $fresh seconds, then it
 * is still returned but computed again by finish_page(); after $limit seconds it is computed again before returning.
 */
function cached(array $key, int $fresh, callable $compute, int $limit = 7 * 86400)
{
  $folder = cache_folder();
  if ($folder === null)
    return $compute();
  $file = $folder . '/' . md5(json_encode([code_version(), $key])) . '.json';
  $age = time() - (int)@filemtime($file);
  if ($age < $limit)
  {
    $stored = json_decode((string)@file_get_contents($file), true);
    if (isset($stored['at']))
    {
      if ($age >= $fresh)
        $GLOBALS['stale_results'][$file] = $compute;
      return $stored['result'];
    }
  }
  $result = $compute();
  store_result($file, $result);
  return $result;
}

function store_result(string $file, $result): void
{
  $temporary = $file . '.' . getmypid();
  if (@file_put_contents($temporary, json_encode(['at' => time(), 'result' => $result])) !== false)
    @rename($temporary, $file);
}

/** Sends the page collected since ob_start(), then computes the old results again; the visitor doesn't wait for it. */
function finish_page(): void
{
  $page = ob_get_clean();
  header('Vary: Accept-Encoding');
  if (str_contains($_SERVER['HTTP_ACCEPT_ENCODING'] ?? '', 'gzip'))
  {
    $page = gzencode($page, 5);
    header('Content-Encoding: gzip');
  }
  header('Content-Length: ' . strlen($page));  // The browser knows it has everything while the script still runs.
  ignore_user_abort(true);
  echo $page;
  if (function_exists('fastcgi_finish_request'))
    fastcgi_finish_request();
  else
    flush();
  foreach ($GLOBALS['stale_results'] ?? [] as $file => $compute)
  {
    clearstatcache();
    if (!@touch($file))  // Other visits take it as fresh now and don't compute it too.
      continue;
    store_result($file, $compute());
  }
  $folder = cache_folder();
  if ($folder !== null && mt_rand(1, 300) === 1)
    foreach (glob($folder . '/*') as $file)
      if (time() - (int)@filemtime($file) > 7 * 86400)
        @unlink($file);
}
