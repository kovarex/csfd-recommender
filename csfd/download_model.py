"""Puts the model published on GitHub (the branch "model": web-model.bin and web-model.sha256) in place for the web.

    python3 -m csfd.download_model /home/protected/csfd-model.bin

Run by run-crawl.sh every time: only the short checksum is read unless a new model was published. The checksum of the last
downloaded one is kept next to the model, so a model uploaded by update-model.sh stays until a newer one is published."""

import hashlib
import os
import sys
import urllib.request

PUBLISHED = "https://raw.githubusercontent.com/kovarex/csfd-recommender/model/"


def download_model(target, source=PUBLISHED):
    """Returns True when a new model was put in place."""
    with urllib.request.urlopen(source + "web-model.sha256", timeout=30) as response:
        wanted = response.read(200).decode().split()[0]
    done_path = target + ".sha256"
    if os.path.exists(done_path):
        with open(done_path) as f:
            if f.read().strip() == wanted:
                return False
    checksum = hashlib.sha256()
    with urllib.request.urlopen(source + "web-model.bin", timeout=30) as response, open(target + ".tmp", "wb") as f:
        while block := response.read(1 << 20):
            checksum.update(block)
            f.write(block)
    if checksum.hexdigest() != wanted:
        os.remove(target + ".tmp")
        raise ValueError("the model doesn't match its checksum (being published right now?), left for the next run")
    os.chmod(target + ".tmp", 0o644)
    if os.path.exists(target):  # Kept for going back: mv csfd-model.bin.previous csfd-model.bin
        os.replace(target, target + ".previous")
    os.replace(target + ".tmp", target)
    with open(done_path, "w") as f:
        f.write(wanted + "\n")
    return True


if __name__ == "__main__":
    try:
        if download_model(sys.argv[1]):
            print("New model downloaded.")
    except (OSError, ValueError) as e:
        print(f"Model not checked: {e}")
