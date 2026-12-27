<?php
// The trained model (written by ml/publish.py, uploaded by update-model.sh) and the same maths as ml/recommend.py:
// a user's taste vector is computed from their ratings against the film vectors, then every film is scored.
// Vectors stay in the file's binary string (see ml/publish.py; version 1 of the file had floats) and are unpacked one row at a time, which keeps PHP's memory low.

function model_path(): string
{
  return config()['web']['model'] ?? '/home/protected/csfd-model.bin';
}

/**
 * The model of the given films only (those it knows): a page never needs more, and reading only their vectors keeps the
 * memory low (the whole file has about 90 MB). null when no model is uploaded.
 */
function load_model(string $path, array $filmIds): ?array
{
  $file = @fopen($path, 'rb');
  if ($file === false)
    return null;
  $model = json_decode(fgets($file), true);
  $start = ftell($file);
  $films = $model['films'];
  $rowBytes = vector_bytes($model);
  $ids = stream_get_contents($file, 4 * $films);  // Ascending.
  $rows = [];
  if (count($filmIds) < 5000)
    foreach ($filmIds as $filmId)
    {
      $low = 0;
      $high = $films - 1;
      while ($low < $high)
      {
        $middle = ($low + $high) >> 1;
        if (unpack('V', $ids, 4 * $middle)[1] < $filmId)
          $low = $middle + 1;
        else
          $high = $middle;
      }
      if ($films && unpack('V', $ids, 4 * $low)[1] === $filmId)
        $rows[$filmId] = $low;
    }
  else
  {
    $index = array_flip(unpack('V*', $ids));  // film ID => row, counted from 1
    foreach ($filmIds as $filmId)
      if (isset($index[$filmId]))
        $rows[$filmId] = $index[$filmId] - 1;
    unset($index);
  }
  asort($rows);
  $model['film_ids'] = array_keys($rows);
  $rows = array_values($rows);
  $model['film_index'] = array_flip($model['film_ids']);
  $bias = stream_get_contents($file, 4 * $films);
  $counts = stream_get_contents($file, 4 * $films);
  $average = stream_get_contents($file, 4 * $films);
  $model['film_bias'] = $model['film_counts'] = $model['film_average'] = [];
  $model['film_vectors'] = '';
  $parts = $model['parts'] ?? 1;
  $partBias = $start + 17 * $films;  // After the averages and flags (1 byte each).
  $vectors = $partBias + ($parts > 1 ? 4 * $parts * $films : 0);
  $model['part_film_bias'] = '';
  foreach ($rows as $row)
  {
    $model['film_bias'][] = unpack('g', $bias, 4 * $row)[1];
    $model['film_counts'][] = unpack('V', $counts, 4 * $row)[1];
    $model['film_average'][] = unpack('g', $average, 4 * $row)[1];
    if ($parts > 1)
    {
      fseek($file, $partBias + 4 * $parts * $row);
      $model['part_film_bias'] .= fread($file, 4 * $parts);
    }
    fseek($file, $vectors + $rowBytes * $row);
    $model['film_vectors'] .= fread($file, $rowBytes);
  }
  fclose($file);
  return $model;
}

function vector_bytes(array $model, ?int $numbers = null): int
{
  $numbers ??= $model['factors'];
  return $model['version'] >= 2 ? 4 + $numbers : 4 * $numbers;
}

/** Row $i of a block of vectors as [its scale, its numbers counted from 1]; the vector is their product. */
function vector_row(array $model, string $block, int $i, ?int $numbers = null): array
{
  $k = $numbers ?? $model['factors'];
  $offset = vector_bytes($model, $k) * $i;
  return $model['version'] >= 2
    ? [unpack('g', $block, $offset)[1], unpack("c$k", $block, $offset + 4)]
    : [1.0, unpack("g$k", $block, $offset)];
}

/**
 * Least-squares taste vector and bias from [film ID => stars]; null when none of the films is in the model. The vector
 * joins the vectors of the model's parts (ml.train --parts) divided by their number, like fold_in in ml/recommend.py.
 */
function fold_in(array $model, array $ratings): ?array
{
  $parts = $model['parts'] ?? 1;
  $taste = ['vector' => [], 'bias' => 0.0, 'films' => 0];
  for ($part = 0; $part < $parts; $part++)
  {
    $solved = fold_in_part($model, $ratings, $part, $parts);
    if (!$solved)
      return null;
    foreach ($solved['vector'] as $x)
      $taste['vector'][] = $x / $parts;
    $taste['bias'] += $solved['bias'] / $parts;
    $taste['films'] = $solved['films'];
  }
  return $taste;
}

function fold_in_part(array $model, array $ratings, int $part, int $parts): ?array
{
  $k = intdiv($model['factors'], $parts);
  $size = $k + 1;
  $a = array_fill(0, $size * $size, 0.0);
  $b = array_fill(0, $size, 0.0);
  $n = 0;
  foreach ($ratings as $filmId => $stars)
  {
    $i = $model['film_index'][$filmId] ?? null;
    if ($i === null)
      continue;
    $n++;
    [$scale, $numbers] = vector_row($model, $model['film_vectors'], $i);
    $q = [];
    for ($j = $part * $k + 1; $j <= ($part + 1) * $k; $j++)
      $q[] = $numbers[$j] * $scale;
    $q[] = 1.0;
    $bias = $parts > 1 ? unpack('g', $model['part_film_bias'], 4 * ($parts * $i + $part))[1] : $model['film_bias'][$i];
    $target = $stars - $model['mean'] - $bias;
    for ($r = 0; $r < $size; $r++)
    {
      $qr = $q[$r];
      $b[$r] += $qr * $target;
      $row = $r * $size;
      for ($c = 0; $c <= $r; $c++)
        $a[$row + $c] += $qr * $q[$c];
    }
  }
  if ($n === 0)
    return null;
  // The fold-in regularisation (see fold_in in ml/recommend.py; ml.publish writes it as "reg").
  $weight = $n ** ($model['reg_power'] ?? 1);
  $biasReg = ($model['bias_reg'] ?? 1e-3) * $weight + ($model['bias_prior'] ?? 0);
  for ($r = 0; $r < $size; $r++)
  {
    $a[$r * $size + $r] += $r < $k ? $model['reg'] * $weight : $biasReg;
    for ($c = 0; $c < $r; $c++)
      $a[$c * $size + $r] = $a[$r * $size + $c];
  }
  $solution = solve($a, $b, $size);
  return ['vector' => array_slice($solution, 0, $k), 'bias' => $solution[$k], 'films' => $n];
}

/** Solves the linear system a·x = b (a is size × size, row by row) by Gaussian elimination. */
function solve(array $a, array $b, int $size): array
{
  for ($col = 0; $col < $size; $col++)
  {
    $pivot = $col;
    for ($r = $col + 1; $r < $size; $r++)
      if (abs($a[$r * $size + $col]) > abs($a[$pivot * $size + $col]))
        $pivot = $r;
    if ($pivot !== $col)
    {
      for ($c = 0; $c < $size; $c++)
        [$a[$col * $size + $c], $a[$pivot * $size + $c]] = [$a[$pivot * $size + $c], $a[$col * $size + $c]];
      [$b[$col], $b[$pivot]] = [$b[$pivot], $b[$col]];
    }
    $diagonal = $a[$col * $size + $col];
    for ($r = $col + 1; $r < $size; $r++)
    {
      $factor = $a[$r * $size + $col] / $diagonal;
      if ($factor == 0.0)
        continue;
      for ($c = $col; $c < $size; $c++)
        $a[$r * $size + $c] -= $factor * $a[$col * $size + $c];
      $b[$r] -= $factor * $b[$col];
    }
  }
  $x = array_fill(0, $size, 0.0);
  for ($r = $size - 1; $r >= 0; $r--)
  {
    $sum = $b[$r];
    for ($c = $r + 1; $c < $size; $c++)
      $sum -= $a[$r * $size + $c] * $x[$c];
    $x[$r] = $sum / $a[$r * $size + $r];
  }
  return $x;
}

function clip_stars(float $stars): float
{
  return max(0.0, min(5.0, $stars));
}

/**
 * For every film of the model, one at a time: index => [predicted stars, cosine between the film's and the user's vector]. The cosine is 1
 * for a film that matches the taste exactly, -1 for the opposite, regardless of how good the film is.
 */
function score_films(array $model, array $taste): Generator
{
  $u = $taste['vector'];
  $k = $model['factors'];
  $norm = sqrt(array_sum(array_map(fn($x) => $x * $x, $u))) ?: 1e-9;
  $base = $model['mean'] + $taste['bias'];
  $count = count($model['film_ids']);
  for ($i = 0; $i < $count; $i++)
  {
    [$scale, $v] = vector_row($model, $model['film_vectors'], $i);
    $dot = 0.0;
    $length = 0.0;
    for ($j = 0; $j < $k; $j++)
    {
      $x = $v[$j + 1];
      $dot += $x * $u[$j];
      $length += $x * $x;
    }
    yield $i => [$base + $model['film_bias'][$i] + $dot * $scale, $dot / (sqrt($length) * $norm ?: 1e-9)];
  }
}

/** [user ID => cosine] for every user in the model file except $exceptId. The vectors (tens of MB) are read in blocks. */
function score_users(string $path, array $taste, int $exceptId): array
{
  $file = fopen($path, 'rb');
  $model = json_decode(fgets($file), true);
  $k = $model['user_factors'] ?? $model['factors'];
  $u = array_slice($taste['vector'], 0, $k);
  $norm = sqrt(array_sum(array_map(fn($x) => $x * $x, $u))) ?: 1e-9;
  $scores = [];
  $parts = $model['parts'] ?? 1;  // The films: 17 bytes, the parts' biases and a vector each.
  fseek($file, $model['films'] * (17 + ($parts > 1 ? 4 * $parts : 0) + vector_bytes($model)), SEEK_CUR);
  $ids = $model['users'] ? unpack('V*', stream_get_contents($file, 4 * $model['users'])) : [];
  fseek($file, 4 * $model['users'], SEEK_CUR);  // The users' numbers of ratings.
  $block = 4096;
  foreach ($ids as $n => $userId)  // Counted from 1.
  {
    $i = ($n - 1) % $block;
    if ($i === 0)
      $vectors = stream_get_contents($file, vector_bytes($model, $k) * min($block, $model['users'] - $n + 1));
    if ($userId === $exceptId)
      continue;
    $v = vector_row($model, $vectors, $i, $k)[1];  // The scale doesn't change the cosine.
    $dot = 0.0;
    $length = 0.0;
    for ($j = 0; $j < $k; $j++)
    {
      $x = $v[$j + 1];
      $dot += $x * $u[$j];
      $length += $x * $x;
    }
    $scores[$userId] = $dot / (sqrt($length) * $norm ?: 1e-9);
  }
  fclose($file);
  return $scores;
}

/**
 * A user's name, ratings and taste (from fold_in, null without a model or known films), remembered: new ratings are taken after 10 minutes. "version"
 * changes with the ratings and the model, for keys of results computed from the profile. null when there is no such user.
 */
function user_profile(int $id): ?array
{
  $compute = function () use ($id)
  {
    $user = query('SELECT name FROM users WHERE id=?', [$id])[0] ?? null;
    if (!$user)
      return null;
    $ratings = user_ratings($id);
    $model = load_model(model_path(), array_keys($ratings));
    return ['id' => $id, 'name' => $user['name'] ?? "Uživatel $id", 'ratings' => $ratings,
            'taste' => $model ? fold_in($model, $ratings) : null,
            'version' => md5(json_encode([$ratings, @filemtime(model_path()), @filesize(model_path())]))];
  };
  return cached(['profile', $id, @filemtime(model_path()), @filesize(model_path())], 600, $compute, 86400) ?? $compute();
}
