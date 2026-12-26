<?php
// One user's predicted ratings of the films on a ČSFD page, as JSON for the browser extension (extension/).
//   predictions.php?user=63015&films=2294,306
// The user is a ČSFD user ID, the address of a ČSFD profile or a user name. Without films only the user is returned.
// {"user": {"id", "name", "ratings"}, "films": {"<film ID>": predicted stars}, "rated": {"<film ID>": stars}}
require __DIR__ . '/lib.php';
require __DIR__ . '/model.php';

require_password();
// Compressed when the browser takes it. (ob_gzhandler would clash with a server that has this turned on already.)
ini_set('zlib.output_compression', '1');
header('Content-Type: application/json; charset=utf-8');
header('Access-Control-Allow-Origin: *');

function answer(int $status, array $data): void
{
  http_response_code($status);
  echo json_encode($data, JSON_UNESCAPED_UNICODE);
  exit;
}

$wanted = is_string($_GET['user'] ?? null) ? trim($_GET['user']) : '';
if ($wanted === '')
  answer(400, ['error' => 'Chybí uživatel.']);
if (preg_match('~^(?:.*/uzivatel/)?(\d+)(?:-[^/]*)?(?:/.*)?$~', $wanted, $m))
  $users = query('SELECT id, name, rating_count FROM users WHERE id=?', [$m[1]]);
else
  $users = [];
if (!$users)
  $users = query('SELECT id, name, rating_count FROM users WHERE name=? ORDER BY rating_count DESC LIMIT 1', [$wanted]);
if (!$users)
  answer(404, ['error' => "Uživatel „{$wanted}“ v databázi není."]);
$user = $users[0];
$id = (int)$user['id'];

$ratings = user_ratings($id);
if (!is_string($_GET['films'] ?? ''))
  answer(400, ['error' => 'Neplatné filmy.']);
$asked = array_slice(array_map('intval', array_filter(explode(',', $_GET['films'] ?? ''), 'ctype_digit')), 0, 1000);

$model = load_model_films(model_path(), array_unique([...array_keys($ratings), ...$asked]));
if (!$model)
  answer(503, ['error' => 'Model ještě není nahraný.']);
$taste = fold_in($model, $ratings);
if (!$taste || $taste['films'] < 10)
  answer(422, ['error' => 'Uživatel má málo hodnocení, je potřeba aspoň 10 filmů, které model zná.']);

$asked = array_flip($asked);
$films = [];
foreach (score_films($model, $taste) as $i => [$predicted])
  if (isset($asked[$model['film_ids'][$i]]))
    $films[$model['film_ids'][$i]] = round(clip_stars($predicted), 2);
answer(200, [
  'user' => ['id' => $id, 'name' => $user['name'] ?? "Uživatel $id", 'ratings' => count($ratings)],
  'films' => (object)$films,
  'rated' => (object)array_intersect_key($ratings, $asked),
]);
