#!/bin/sh
# Publishes a trained web-model.bin on GitHub, in the branch "model"; the server downloads it within its next run
# (csfd/download_model.py). The branch has a single commit, replaced every time, so old models don't pile up.
# Usage: ./publish-model.sh web-model.bin [commit message]
set -e
MESSAGE=${2:-Trained model}
MODEL=$(realpath "$1")
cd "$(dirname "$0")"
REMOTE=$(git remote get-url origin)
NAME=$(git log -1 --format=%an)
EMAIL=$(git log -1 --format=%ae)
WORK=$(mktemp -d)
trap 'rm -rf "${WORK:?}"' EXIT
cp "$MODEL" "$WORK/web-model.bin"
cd "$WORK"
python3 -c 'import hashlib; print(hashlib.sha256(open("web-model.bin", "rb").read()).hexdigest())' > web-model.sha256
echo 'The trained model the web uses, written by `publish-model.sh` from the branch `master`. Computed from public ČSFD ratings.' > README.md
git init -q -b model
git add .
git -c user.name="$NAME" -c user.email="$EMAIL" commit -q -m "$MESSAGE"
git push -q --force "$REMOTE" model:model
echo "Published $(cat web-model.sha256)"
