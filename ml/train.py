"""Trains a matrix factorisation model on the exported ratings (alternating least squares, on the processor).

A rating is predicted as  mean + user bias + film bias + user vector · film vector.  The vectors are each user's and
film's "taste"; users who rate alike end up with similar vectors. Part of the ratings is held out to measure the error
(RMSE in stars) on ratings the model never saw. Each iteration computes the best user vectors for the current film
vectors and then the best film vectors for those; about 8 iterations are enough.

    python3 -m ml.train --data ~/csfd-data --out model.npz
"""

import argparse
import math
import os
import time

# Numba runs the threads; each of them solves its own small systems. Has to be set before numpy is imported.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import numba
import numpy as np

from .data import load_ratings

BIAS_PRIOR = 0.5  # Pulls the bias of users and films with a few ratings towards zero, the average (also in fold_in).


@numba.njit(parallel=True, fastmath=True)
def solve_rows(starts, columns, stars, vectors, biases, mean, reg, reg_power, bias_reg, out_vectors, out_biases):
    """The best vector and bias of every row (user or film) for the given vectors and biases of the columns: least
    squares with the regularisation reg · (number of the row's ratings)^reg_power."""
    k = vectors.shape[1]
    rows = len(starts) - 1
    step = 7919  # A prime, so that every thread gets rows from everywhere, not one the most rated films.
    while rows % step == 0:
        step += 1
    for position in numba.prange(rows):
        row = (position * step) % rows
        start, end = starts[row], starts[row + 1]
        count = end - start
        if count == 0:
            continue
        a = np.zeros((k + 1, k + 1), np.float32)
        b = np.zeros(k + 1, np.float32)
        block = min(1024, count)
        x = np.empty((block, k + 1), np.float32)
        target = np.empty(block, np.float32)
        for first in range(start, end, block):
            last = min(first + block, end)
            for i in range(first, last):
                column = columns[i]
                x[i - first, :k] = vectors[column]
                x[i - first, k] = 1
                target[i - first] = stars[i] - mean - biases[column]
            part = x[:last - first]
            a += part.T @ part
            b += part.T @ target[:last - first]
        size = count ** reg_power
        for i in range(k):
            a[i, i] += reg * size
        a[k, k] += bias_reg * size + BIAS_PRIOR
        solution = np.linalg.solve(a.astype(np.float64), b.astype(np.float64))
        out_vectors[row] = solution[:k]
        out_biases[row] = solution[k]


@numba.njit(parallel=True)
def predictions(users, films, user_vectors, user_bias, film_vectors, film_bias, mean):
    out = np.empty(len(users), np.float32)
    for i in numba.prange(len(users)):
        prediction = mean + user_bias[users[i]] + film_bias[films[i]]
        for j in range(user_vectors.shape[1]):
            prediction += user_vectors[users[i], j] * film_vectors[films[i], j]
        out[i] = prediction
    return out


def rmse(predicted, stars):
    return math.sqrt(((np.clip(predicted, 0, 5) - stars) ** 2).mean()) if len(stars) else 0.0


def grouped(rows, columns, stars, count):
    """The ratings sorted by row: where each row starts, and the columns and stars in that order."""
    order = np.argsort(rows, kind="stable")
    return np.r_[0, np.cumsum(np.bincount(rows, minlength=count))], columns[order], stars[order]


def index(values):
    """Maps IDs to 0..n-1; returns the sorted unique IDs and each value's index."""
    ids, positions = np.unique(values, return_inverse=True)
    return ids, positions.astype(np.int32)


def filter_ratings(users, films, min_user_ratings, min_film_ratings):
    """Which ratings to keep: of users and films with enough ratings. Works on indexes with bincount rather than on
    a DataFrame, which needed over 10 GB for 140 M ratings."""
    keep = np.ones(len(users), bool)
    # A few rounds, because dropping films can push users under the limit and the other way round.
    for _ in range(3):
        film_counts = np.bincount(films[keep], minlength=films.max() + 1)
        user_counts = np.bincount(users[keep], minlength=users.max() + 1)
        keep &= film_counts[films] >= min_film_ratings
        keep &= user_counts[users] >= min_user_ratings
    return keep


def print_baselines(mean, train_users, train_films, train_stars, test_users, test_films, test_stars, users, films,
                    shrink=5):
    """Errors of simple predictions to compare the model with. Averages are pulled towards the overall mean as if
    there were `shrink` extra average ratings, so a film with two ratings doesn't get an extreme average."""
    error = lambda prediction: math.sqrt(((np.clip(prediction, 0, 5) - test_stars) ** 2).mean())
    print(f"Baseline, everyone gets the overall mean {mean:.2f}: RMSE {error(np.full(len(test_stars), mean)):.4f}")
    film_bias = (np.bincount(train_films, train_stars - mean, films)
                 / (np.bincount(train_films, minlength=films) + shrink))
    print(f"Baseline, the film's average rating: RMSE {error(mean + film_bias[test_films]):.4f}")
    residual = train_stars - mean - film_bias[train_films]
    user_bias = np.bincount(train_users, residual, users) / (np.bincount(train_users, minlength=users) + shrink)
    print(f"Baseline, the film's average adjusted by how strict the user is: "
          f"RMSE {error(mean + film_bias[test_films] + user_bias[test_users]):.4f}")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=os.path.expanduser("~/csfd-data"), help="directory with the CSV export")
    parser.add_argument("--out", default="model.npz")
    parser.add_argument("--factors", type=int, default=128, help="length of the taste vectors")
    parser.add_argument("--parts", type=int, default=1,
                        help="trains so many models from different random starts and averages their predictions: "
                             "slower, but a single model's guess of one film is off by a few percent by chance")
    parser.add_argument("--iterations", type=int, default=12, help="at most; stops when the error stops improving")
    parser.add_argument("--min-gain", type=float, default=2e-4, help="smallest improvement of the error to go on")
    parser.add_argument("--reg", type=float, default=0.6, help="regularisation of the vectors")
    parser.add_argument("--reg-power", type=float, default=0.6,
                        help="it grows with the number of ratings to this power (0 = same for everyone, 1 = "
                             "proportionally)")
    parser.add_argument("--bias-reg", type=float, default=0.001, help="regularisation of the biases")
    parser.add_argument("--fold-in-reg", type=float, default=0.5,
                        help="regularisation when a user's taste is computed from their ratings (ml.recommend, the "
                             "web), as a share of --reg")
    parser.add_argument("--holdout", type=float, default=0.05, help="share of ratings held out for validation")
    parser.add_argument("--min-user-ratings", type=int, default=5)
    parser.add_argument("--min-film-ratings", type=int, default=5)
    parser.add_argument("--exclude-users", default="",
                        help="leave out these users' ratings (comma separated IDs), to test the model on them fairly "
                             "with ml.evaluate")
    parser.add_argument("--seed", type=int, default=1)
    args = parser.parse_args()

    started = time.time()
    ratings = load_ratings(args.data)
    print(f"Loaded {len(ratings):,} ratings in {time.time() - started:.0f} s")
    if args.exclude_users:
        ratings = ratings[~ratings["user_id"].isin([int(i) for i in args.exclude_users.split(",")])]
    user_ids, users = index(ratings["user_id"].to_numpy())
    film_ids, films = index(ratings["film_id"].to_numpy())
    stars = ratings["stars"].to_numpy(np.float32)
    del ratings
    keep = filter_ratings(users, films, args.min_user_ratings, args.min_film_ratings)
    users, films, stars = users[keep], films[keep], stars[keep]
    del keep
    # Indexes again over only the users and films left.
    kept_users, users = index(users)
    kept_films, films = index(films)
    user_ids, film_ids = user_ids[kept_users], film_ids[kept_films]
    print(f"Training on {len(stars):,} ratings, {len(user_ids):,} users, {len(film_ids):,} films")

    rng = np.random.default_rng(args.seed)
    held_out = rng.random(len(stars)) < args.holdout
    test = users[held_out], films[held_out], stars[held_out]
    film_counts = np.bincount(films, minlength=len(film_ids))
    users, films, stars = users[~held_out], films[~held_out], stars[~held_out]
    mean = np.float32(stars.mean())
    print_baselines(mean, users, films, stars, *test, len(user_ids), len(film_ids))
    by_user = grouped(users, films, stars, len(user_ids))
    by_film = grouped(films, users, stars, len(film_ids))
    del users, films, stars, held_out

    counts = np.diff(by_film[0])
    start_bias = np.zeros(len(film_ids), np.float32)
    rated = counts > 0
    start_bias[rated] = ((np.add.reduceat(by_film[2], by_film[0][:-1][rated]) - mean * counts[rated])
                         / (counts[rated] + 5))
    regularisation = np.float32(args.reg), args.reg_power, np.float32(args.bias_reg)
    parts, predicted = [], np.zeros(len(test[2]), np.float32)
    for part in range(1, args.parts + 1):
        user_vectors = np.zeros((len(user_ids), args.factors), np.float32)
        user_bias = np.zeros(len(user_ids), np.float32)
        film_vectors = rng.normal(0, 0.1, (len(film_ids), args.factors)).astype(np.float32)
        film_bias = start_bias.copy()
        best, best_state = float("inf"), None
        for iteration in range(1, args.iterations + 1):
            solve_rows(*by_user, film_vectors, film_bias, mean, *regularisation, user_vectors, user_bias)
            solve_rows(*by_film, user_vectors, user_bias, mean, *regularisation, film_vectors, film_bias)
            guesses = predictions(*test[:2], user_vectors, user_bias, film_vectors, film_bias, mean)
            error = rmse(guesses, test[2])
            print(f"Iteration {iteration}: validation RMSE {error:.4f} ({time.time() - started:.0f} s)", flush=True)
            if error > best - args.min_gain:
                break
            best = error
            best_state = [a.copy() for a in (user_vectors, user_bias, film_vectors, film_bias, guesses)]
        parts.append(best_state[:4])
        predicted += best_state[4]
        best = rmse(predicted / part, test[2])
        if args.parts > 1:
            print(f"Average of {part} part(s): validation RMSE {best:.4f}", flush=True)
    # Divided by the number of parts, the product of the joined vectors is the average prediction (see fold_in).
    user_vectors = np.hstack([p[0] for p in parts]) / len(parts)
    film_vectors = np.hstack([p[2] for p in parts])
    user_bias = np.mean([p[1] for p in parts], axis=0)
    part_film_bias = np.stack([p[3] for p in parts], axis=1)

    np.savez_compressed(
        args.out,
        mean=np.float32(mean),
        reg=np.float32(args.reg),
        reg_power=np.float32(args.reg_power),
        bias_reg=np.float32(args.bias_reg),
        fold_in_reg=np.float32(args.reg * args.fold_in_reg),
        user_ids=user_ids,
        user_vectors=user_vectors,
        user_bias=user_bias,
        film_ids=film_ids,
        film_vectors=film_vectors,
        film_bias=part_film_bias.mean(1),
        parts=len(parts),
        part_film_bias=part_film_bias,
        film_counts=film_counts.astype(np.int32),
        validation_rmse=np.float32(best),
    )
    print(f"Best validation RMSE {best:.4f}; saved {args.out}")


if __name__ == "__main__":
    main()
