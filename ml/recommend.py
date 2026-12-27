"""Recommends films for a ČSFD user from a trained model.

The user's taste vector is computed from their ratings against the trained film vectors ("fold-in"), so it works for
anyone whose ratings are in the export, also users added after training, and it is the same computation the web page
will do.

    python3 -m ml.recommend --data ~/csfd-data --model model.npz --user 63015
"""

import argparse
import os

import numpy as np
import pandas as pd

from .data import csfd_url, load_films, load_genres, load_ratings

# Seasons and episodes have their own ratings on ČSFD, but recommending them next to whole films isn't useful.
DEFAULT_EXCLUDED_KINDS = "série,epizoda,hudební videoklip"


def fold_in(model, film_positions, stars):
    """Least-squares taste vector and bias of a user from their ratings of the given films (indexes into the model).
    A model of several parts (ml.train --parts) gets the vector of every part, one after another, divided by the number
    of parts, so that its product with the film's vectors is the average of the parts' predictions."""
    parts = int(model.get("parts", 1))
    film_bias = model["part_film_bias"] if parts > 1 else model["film_bias"][:, None]
    vectors = np.split(model["film_vectors"][film_positions], parts, axis=1)
    solutions = [fold_in_part(model, vectors[part], film_bias[film_positions, part], stars) for part in range(parts)]
    return np.concatenate([vector for vector, _ in solutions]) / parts, np.mean([bias for _, bias in solutions])


def fold_in_part(model, q, film_bias, stars):
    a = np.hstack([q, np.ones((len(q), 1), np.float32)])
    target = stars - model["mean"] - film_bias
    # Like in training (ml.train.solve_rows), but weaker: measured on users left out of the training, half of the
    # training value guesses their hidden ratings best. Models from before December 2026 have no reg_power.
    reg = float(model["fold_in_reg"] if "fold_in_reg" in model else model["reg"])
    size = len(stars) ** float(model.get("reg_power", 1))
    regularisation = reg * size * np.eye(a.shape[1])
    regularisation[-1, -1] = float(model.get("bias_reg", 1e-3)) * size + (0.5 if "reg_power" in model else 0)
    solution = np.linalg.solve(a.T.astype(np.float64) @ a + regularisation, a.T @ target)
    return solution[:-1], solution[-1]


def taste(model, ratings, user_id):
    """Folds in a user from the export; returns their ratings, the model positions of the rated films the model
    knows, and the user's taste vector and bias."""
    mine = ratings[ratings["user_id"] == user_id]
    if mine.empty:
        raise SystemExit(f"User {user_id} has no ratings in the export.")
    film_index = {film_id: i for i, film_id in enumerate(model["film_ids"])}
    known = mine[mine["film_id"].isin(film_index)]
    positions = known["film_id"].map(film_index).to_numpy()
    vector, bias = fold_in(model, positions, known["stars"].to_numpy(np.float32))
    print(f"User {user_id}: {len(mine)} ratings, {len(known)} of them on films the model knows")
    return mine, positions, vector, bias


def cosine(vectors, vector):
    """How much each row points the same way as vector: 1 the same taste, 0 unrelated, -1 the opposite."""
    return vectors @ vector / np.maximum(np.linalg.norm(vectors, axis=1) * np.linalg.norm(vector), 1e-9)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=os.path.expanduser("~/csfd-data"))
    parser.add_argument("--model", default="model.npz")
    parser.add_argument("--user", type=int, required=True, help="numeric ČSFD user ID")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--min-ratings", type=int, default=100, help="only films with at least this many ratings")
    parser.add_argument("--exclude-kinds", default=DEFAULT_EXCLUDED_KINDS)
    parser.add_argument("--kinds", default="film,TV film,seriál",
                        help="only these kinds, comma separated, as on the web page (empty = all)")
    parser.add_argument("--docs", action="store_true", help="also documentaries, hidden by default as on the web page")
    parser.add_argument("--genre", help="only these genres, comma separated (e.g. scifi,fantasy)")
    parser.add_argument("--sort", choices=["best", "above", "below", "match", "opposite"], default="best",
                        help="best: highest predicted rating for you; above/below: where your predicted rating is most "
                             "above/below the prediction for an average viewer; match/opposite: films whose taste "
                             "vector points most the same/opposite way as yours, regardless of how good they are")
    args = parser.parse_args()

    model = dict(np.load(args.model))
    ratings = load_ratings(args.data)
    films = load_films(args.data)
    mine, positions, vector, bias = taste(model, ratings, args.user)

    predicted = model["mean"] + bias + model["film_bias"] + model["film_vectors"] @ vector
    # The model's prediction for an average viewer: the average taste vector and bias of all trained users.
    average = (model["mean"] + model["user_bias"].mean() + model["film_bias"]
               + model["film_vectors"] @ model["user_vectors"].mean(0))
    clip = lambda a: np.clip(a, 0, 5)
    difference = clip(predicted) - clip(average)
    candidates = np.ones(len(predicted), bool)
    candidates[positions] = False
    candidates &= model["film_counts"] >= args.min_ratings
    excluded = set(filter(None, args.exclude_kinds.split(",")))
    kinds = films["kind"].reindex(model["film_ids"]).to_numpy()
    candidates &= ~np.isin(kinds, list(excluded))
    if args.kinds:
        candidates &= np.isin(kinds, args.kinds.split(","))
    genres = load_genres(args.data)
    if not args.docs and "dokumentarni" not in (args.genre or "").split(","):
        candidates &= ~np.isin(model["film_ids"], genres[genres["genre"] == "dokumentarni"]["film_id"].to_numpy())
    if args.genre:
        wanted = genres[genres["genre"].isin(args.genre.split(","))]["film_id"]
        in_genre = np.isin(model["film_ids"], wanted.to_numpy())
        print(f"{in_genre.sum():,} films the model knows are {args.genre} (genres from Wikidata)")
        candidates &= in_genre

    match = cosine(model["film_vectors"], vector)
    score = {"best": predicted, "above": difference, "below": -difference, "match": match, "opposite": -match}[args.sort]
    best = np.argsort(-np.where(candidates, score, -np.inf))[:args.top]
    print("ty  průměr  rozdíl  shoda")
    for i in best:
        film = films.loc[model["film_ids"][i]]
        year = f" ({film['year']})" if not pd.isna(film["year"]) else ""
        print(f"{clip(predicted[i]):4.2f}  {clip(average[i]):4.2f}  {difference[i]:+5.2f}  {match[i]:+5.2f}"
              f"  {film['title']}{year}"
              f"  [{film['kind']}, {model['film_counts'][i]} hodnocení]"
              f"  {csfd_url(model['film_ids'][i], film['slug'], film['parent_id'])}")


if __name__ == "__main__":
    main()
