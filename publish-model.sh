#!/bin/sh
# Publishes a trained web-model.bin on GitHub (the release "model"); the server downloads it within its next run
# (csfd/download_model.py). Needs gh signed in with write access.  Usage: ./publish-model.sh web-model.bin
set -e
REPO=repos/kovarex/csfd-recommender
MODEL=$1
RELEASE=$(gh api "$REPO/releases/tags/model" --jq .id 2>/dev/null) ||
  RELEASE=$(gh api "$REPO/releases" -f tag_name=model -f name="Trained model" -F make_latest=false \
            -f body="The model the web uses, computed from public ČSFD ratings (see ml/publish.py). Replaced by every new one." --jq .id)
SUM=$(mktemp)
python3 -c 'import hashlib, sys; print(hashlib.file_digest(open(sys.argv[1], "rb"), "sha256").hexdigest())' "$MODEL" > "$SUM"
upload() {
  OLD=$(gh api "$REPO/releases/$RELEASE/assets" --jq ".[] | select(.name == \"$2\") | .id")
  [ -z "$OLD" ] || gh api -X DELETE "$REPO/releases/assets/$OLD"
  gh api -X POST "https://uploads.github.com/$REPO/releases/$RELEASE/assets?name=$2" --input "$1" \
    -H "Content-Type: application/octet-stream" --jq '.name + " " + (.size | tostring) + " B"'
}
# The checksum last: the server takes a model only when they match.
upload "$MODEL" web-model.bin
upload "$SUM" web-model.sha256
rm "$SUM"
