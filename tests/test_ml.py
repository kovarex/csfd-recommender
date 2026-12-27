import json
import os
import shutil
import subprocess
import tempfile
import unittest

try:
    import numpy as np
    import pandas as pd
    from ml.publish import publish
    from ml.recommend import cosine, fold_in
    from ml.train import grouped, solve_rows
except ImportError:  # The ML dependencies are only installed on the training PC.
    np = None


@unittest.skipIf(np is None, "numpy/pandas not installed")
class FoldInTest(unittest.TestCase):
    def test_recovers_the_taste_vector_of_a_user(self):
        rng = np.random.default_rng(0)
        films = rng.normal(size=(300, 4)).astype(np.float32)
        taste = np.array([1.0, -0.5, 0.3, 0.0], np.float32)
        model = {"film_vectors": films, "film_bias": np.zeros(300, np.float32), "mean": np.float32(3), "reg": 0.0001}
        positions = np.arange(200)
        stars = 3 + 0.4 + films[positions] @ taste
        vector, bias = fold_in(model, positions, stars.astype(np.float32))
        np.testing.assert_allclose(vector, taste, atol=0.01)
        self.assertAlmostEqual(float(bias), 0.4, places=2)

    def test_cosine_ignores_length(self):
        vectors = np.array([[2, 0], [0, 3], [-1, 0]], np.float32)
        np.testing.assert_allclose(cosine(vectors, np.array([5, 0], np.float32)), [1, 0, -1])


@unittest.skipIf(np is None, "numpy/pandas not installed")
class TrainTest(unittest.TestCase):
    def test_alternating_solution_guesses_hidden_ratings(self):
        rng = np.random.default_rng(2)
        users, films, k = 400, 200, 3
        truth = (3 + rng.normal(0, 0.3, (users, 1)) + rng.normal(0, 0.3, films)
                 + rng.normal(0, 0.7, (users, k)) @ rng.normal(0, 0.7, (films, k)).T).astype(np.float32)
        known = rng.random((users, films)) < 0.3
        u, f = (a.astype(np.int32) for a in np.nonzero(known))
        by_user, by_film = grouped(u, f, truth[known], users), grouped(f, u, truth[known], films)
        p, q = np.zeros((users, k), np.float32), rng.normal(0, 0.1, (films, k)).astype(np.float32)
        user_bias, film_bias = np.zeros(users, np.float32), np.zeros(films, np.float32)
        settings = np.float32(3), np.float32(0.05), 0.6, np.float32(0.001)
        for _ in range(10):
            solve_rows(*by_user, q, film_bias, *settings, p, user_bias)
            solve_rows(*by_film, p, user_bias, *settings, q, film_bias)
        error = (3 + user_bias[:, None] + film_bias + p @ q.T - truth)[~known]
        self.assertLess(np.sqrt((error ** 2).mean()), 0.15)
        # The same computation as when a user's taste is computed later.
        model = {"film_vectors": q, "film_bias": film_bias, "mean": 3, "reg": 0.05, "reg_power": 0.6, "bias_reg": 0.001}
        solve_rows(*by_user, q, film_bias, *settings, p, user_bias)
        vector, bias = fold_in(model, by_user[1][:by_user[0][1]], by_user[2][:by_user[0][1]])
        np.testing.assert_allclose(vector, p[0], atol=1e-3)
        self.assertAlmostEqual(float(bias), float(user_bias[0]), places=3)


@unittest.skipIf(np is None or not shutil.which("php"), "numpy/pandas or php not installed")
class WebModelTest(unittest.TestCase):
    def test_web_computes_the_same_taste_as_python(self):
        for parts in (1, 3):
            with self.subTest(parts=parts):
                self.compare(parts)

    def compare(self, parts):
        rng = np.random.default_rng(1)
        films, users, k = 300, 5000, 6  # More users than one block of score_users.
        model = {"film_ids": np.arange(1, films + 1), "film_vectors": rng.normal(size=(films, k)).astype(np.float32),
                 "film_bias": rng.normal(size=films).astype(np.float32), "film_counts": np.full(films, 100, np.int32),
                 "user_ids": np.arange(1, users + 1), "user_vectors": rng.normal(size=(users, k)).astype(np.float32),
                 "user_bias": np.zeros(users, np.float32), "mean": np.float32(3), "reg": np.float32(0.6),
                 "fold_in_reg": np.float32(0.3), "reg_power": np.float32(0.6), "bias_reg": np.float32(0.001),
                 "validation_rmse": np.float32(0.8)}
        if parts > 1:
            model["parts"] = parts
            model["part_film_bias"] = rng.normal(size=(films, parts)).astype(np.float32)
            model["film_bias"] = model["part_film_bias"].mean(1)
        kinds = pd.DataFrame({"kind": "film"}, index=pd.Index(model["film_ids"], name="film_id"))
        positions = rng.choice(films, 120, replace=False)
        stars = rng.integers(0, 6, 120).astype(np.float32)
        vector, bias = fold_in(model, positions, stars)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "model.bin")
            publish(model, kinds, pd.Series(300, index=model["user_ids"]), path, 1, 1, 0)
            script = (f"require '{root}/web/model.php'; "
                      "$r = []; foreach (json_decode(stream_get_contents(STDIN), true) as [$f, $s]) $r[$f] = $s; "
                      f"$t = fold_in(load_model('{path}', array_keys($r)), $r); "
                      f"echo json_encode($t + ['users' => score_users('{path}', $t, 7)]);")
            ratings = [[int(model["film_ids"][p]), int(s)] for p, s in zip(positions, stars)]
            result = json.loads(subprocess.run(["php", "-r", script], input=json.dumps(ratings), text=True,
                                               capture_output=True, check=True).stdout)
        # The file has the vectors in int8, so the web is a little less precise.
        np.testing.assert_allclose(result["vector"], vector, atol=5e-3)
        self.assertAlmostEqual(result["bias"], float(bias), delta=5e-3)
        first = k // parts
        cosines = cosine(model["user_vectors"][:, :first], vector[:first])
        self.assertEqual({int(user) for user in result["users"]}, set(range(1, users + 1)) - {7})
        for user, similarity in result["users"].items():
            self.assertAlmostEqual(similarity, cosines[int(user) - 1], delta=1e-2)


if __name__ == "__main__":
    unittest.main()
