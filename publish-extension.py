"""Puts an extension signed by Mozilla on the web: python3 publish-extension.py <the signed .xpi>; then commit and push."""
import hashlib
import json
import sys
import zipfile
from pathlib import Path

WEB = Path(__file__).resolve().parent / "web"
ID = "odhady@csfd-recommender.com"


def publish(signed, web=WEB):
    with zipfile.ZipFile(signed) as package:
        manifest = json.loads(package.read("manifest.json"))
        if "META-INF/mozilla.rsa" not in package.namelist():
            raise SystemExit("The file isn't signed by Mozilla.")
    gecko = manifest["browser_specific_settings"]["gecko"]
    if gecko["id"] != ID:
        raise SystemExit(f"Unexpected extension: {gecko['id']}")
    data = Path(signed).read_bytes()
    (web / "odhady.xpi").write_bytes(data)
    update = {
        "version": manifest["version"],
        "update_link": "https://csfd-recommender.com/odhady.xpi",
        "update_hash": "sha256:" + hashlib.sha256(data).hexdigest(),
        "applications": {"gecko": {"strict_min_version": gecko["strict_min_version"]}},
    }
    (web / "odhady-updates.json").write_text(json.dumps({"addons": {ID: {"updates": [update]}}}, indent=2) + "\n")
    return manifest["version"]


if __name__ == "__main__":
    print("Version", publish(sys.argv[1]), "is in web/. Commit and push.")
