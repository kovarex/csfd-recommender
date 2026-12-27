"""Writes the trained model in the binary format the web pages read (web/model.php).

The web computes each user's taste vector from their ratings in the database, like ml.recommend, so it only needs
the films' vectors and, for the "similar users" list, the vectors of users with enough ratings. Rarely rated films
are left out: they would rarely be recommended and they make the file and the page slower.

    python3 -m ml.publish --data ~/csfd-data --model model.npz --out web-model.bin

Every vector is written as a float32 scale and an int8 for each number (number = int8 · scale), a quarter of the size of
floats.

Format: one line of JSON (the header, ending with a newline), then little-endian arrays in this order:
film_ids uint32[films], film_bias float32[films], film_counts uint32[films], film_average float32[films] (the
prediction for an average viewer), film_flags uint8[films] (1 = may be recommended, i.e. not a season, episode or
music video), part_film_bias float32[films][parts] (only with more parts, see ml.train --parts),
film_vectors {float32 scale, int8[factors]}[films], user_ids uint32[users], user_counts uint32[users],
user_vectors {float32 scale, int8[user_factors]}[users] (only the first part's, enough to find similar users).
"""

import argparse
import json
import os
import time

import numpy as np

from .data import load_films, load_ratings
from .recommend import DEFAULT_EXCLUDED_KINDS


def compact(vectors):
    """Rows of a float32 scale and int8 numbers, as one structured array."""
    scale = np.maximum(np.abs(vectors).max(1), 1e-9) / 127
    rows = np.empty(len(vectors), np.dtype([("scale", "<f4"), ("numbers", "i1", (vectors.shape[1],))]))
    rows["scale"] = scale
    rows["numbers"] = np.rint(vectors / scale[:, None])
    return rows


def publish(model, films, user_counts, out, min_film_ratings, min_user_ratings, trained_at):
    keep = model["film_counts"] >= min_film_ratings
    average = (model["mean"] + model["user_bias"].mean() + model["film_bias"]
               + model["film_vectors"] @ model["user_vectors"].mean(0))
    kinds = films["kind"].reindex(model["film_ids"]).fillna("").to_numpy()
    flags = ~np.isin(kinds, DEFAULT_EXCLUDED_KINDS.split(","))
    counts = user_counts.reindex(model["user_ids"]).fillna(0).to_numpy()
    keep_users = counts >= min_user_ratings
    parts, factors = int(model.get("parts", 1)), int(model["film_vectors"].shape[1])
    header = {
        "version": 3 if parts > 1 else 2,
        "factors": factors,
        "parts": parts,
        "user_factors": factors // parts,
        "films": int(keep.sum()),
        "users": int(keep_users.sum()),
        "mean": float(model["mean"]),
        # The web computes tastes by fold-in, so it gets the fold-in regularisation.
        "reg": float(model["fold_in_reg"] if "fold_in_reg" in model else model["reg"]),
        "reg_power": float(model.get("reg_power", 1)),
        "bias_reg": float(model.get("bias_reg", 1e-3)),
        "bias_prior": 0.5 if "reg_power" in model else 0.0,
        "validation_rmse": float(model["validation_rmse"]),
        "ratings": int(model["film_counts"].sum()),
        "trained_at": int(trained_at),
    }
    with open(out + ".tmp", "wb") as f:
        f.write(json.dumps(header).encode() + b"\n")
        for array, dtype in (
                (model["film_ids"][keep], "<u4"),
                (model["film_bias"][keep], "<f4"),
                (model["film_counts"][keep], "<u4"),
                (average[keep], "<f4"),
                (flags[keep], "u1"),
                *([(model["part_film_bias"][keep], "<f4")] if parts > 1 else []),
                (compact(model["film_vectors"][keep]), None),
                (model["user_ids"][keep_users], "<u4"),
                (counts[keep_users], "<u4"),
                (compact(model["user_vectors"][keep_users, :factors // parts]), None)):
            f.write(np.ascontiguousarray(array, dtype=dtype).tobytes())
    os.replace(out + ".tmp", out)
    return header


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--data", default=os.path.expanduser("~/csfd-data"))
    parser.add_argument("--model", default="model.npz")
    parser.add_argument("--out", default="web-model.bin")
    parser.add_argument("--min-film-ratings", type=int, default=30)
    parser.add_argument("--min-user-ratings", type=int, default=200, help="users offered as similar or opposite")
    args = parser.parse_args()

    model = dict(np.load(args.model))
    user_counts = load_ratings(args.data)["user_id"].value_counts()
    header = publish(model, load_films(args.data), user_counts, args.out, args.min_film_ratings,
                     args.min_user_ratings, os.path.getmtime(args.model) if os.path.exists(args.model) else time.time())
    print(f"Wrote {args.out}: {header['films']:,} films, {header['users']:,} users, "
          f"{os.path.getsize(args.out) / 1e6:.1f} MB")


if __name__ == "__main__":
    main()
