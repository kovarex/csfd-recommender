<?php
// The predicted ratings of every film the model knows for one user, as JSON for the browser extension (extension/).
//   predictions.php?user=63015      a ČSFD user ID, the address of a ČSFD profile, or a user name
// {"user": {"id", "name", "ratings"}, "model": {"trained_at", "ratings", "rmse"},
//  "films": {"<film ID>": predicted stars x 10}, "rated": {"<film ID>": stars}}
// The extension keeps the answer for a day, so the pages it is shown on are never sent here.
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

$model = load_model(model_path(), false);
if (!$model)
  answer(503, ['error' => 'Model ještě není nahraný.']);
$ratings = user_ratings($id);
$taste = fold_in($model, $ratings);
if (!$taste || $taste['films'] < 10)
  answer(422, ['error' => 'Uživatel má málo hodnocení, je potřeba aspoň 10 filmů, které model zná.']);

$films = [];
foreach (score_films($model, $taste) as $i => [$predicted])
  $films[$model['film_ids'][$i]] = (int)round(clip_stars($predicted) * 10);
answer(200, [
  'user' => ['id' => $id, 'name' => $user['name'] ?? "Uživatel $id", 'ratings' => count($ratings)],
  'model' => ['trained_at' => $model['trained_at'], 'ratings' => $model['ratings'], 'rmse' => $model['validation_rmse']],
  'films' => (object)$films,
  'rated' => (object)$ratings,
]);
