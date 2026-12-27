<?php
// One user's predicted ratings of the films on a ČSFD page, as JSON for the browser extension (extension/).
//   predictions.php?user=63015&films=2294,306
// The user is a ČSFD user ID, the address of a ČSFD profile or a user name. Without films only the user is returned.
// {"user": {"id", "name", "ratings"}, "films": {"<film ID>": predicted stars}, "rated": {"<film ID>": stars}}
require __DIR__ . '/lib.php';
require __DIR__ . '/cache.php';
require __DIR__ . '/model.php';

ini_set('zlib.output_compression', '0');  // finish_page() compresses.
ob_start();
require_password();
header('Content-Type: application/json; charset=utf-8');
header('Access-Control-Allow-Origin: *');

function answer(int $status, array $data): void
{
  http_response_code($status);
  echo json_encode($data, JSON_UNESCAPED_UNICODE);
  finish_page();
  exit;
}

function find_user(string $name): ?int
{
  return value('SELECT id FROM users WHERE name=? ORDER BY rating_count DESC LIMIT 1', [$name]);
}

$wanted = is_string($_GET['user'] ?? null) ? trim($_GET['user']) : '';
if ($wanted === '')
  answer(400, ['error' => 'Chybí uživatel.']);
if (!is_string($_GET['films'] ?? ''))
  answer(400, ['error' => 'Neplatné filmy.']);
$profile = preg_match('~^(?:.*/uzivatel/)?(\d+)(?:-[^/]*)?(?:/.*)?$~', $wanted, $m) ? user_profile((int)$m[1]) : null;
if (!$profile)
{
  $id = cached(['user', $wanted], 86400, fn() => find_user($wanted)) ?? find_user($wanted);
  $profile = $id ? user_profile($id) : null;
}
if (!$profile)
  answer(404, ['error' => "Uživatel „{$wanted}“ v databázi není."]);
if (!is_file(model_path()))
  answer(503, ['error' => 'Model ještě není nahraný.']);
if (!$profile['taste'] || $profile['taste']['films'] < 10)
  answer(422, ['error' => 'Uživatel má málo hodnocení, je potřeba aspoň 10 filmů, které model zná.']);

$asked = array_slice(array_map('intval', array_filter(explode(',', $_GET['films'] ?? ''), 'ctype_digit')), 0, 1000);
$films = [];
if ($asked)
{
  $model = load_model(model_path(), array_unique($asked));
  foreach (score_films($model, $profile['taste']) as $i => [$predicted])
    $films[$model['film_ids'][$i]] = round(clip_stars($predicted), 2);
}
answer(200, [
  'user' => ['id' => $profile['id'], 'name' => $profile['name'], 'ratings' => count($profile['ratings'])],
  'films' => (object)$films,
  'rated' => (object)array_intersect_key($profile['ratings'], array_flip($asked)),
]);
