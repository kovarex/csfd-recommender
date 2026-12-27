"""Visits the main pages of the web, so it has their results ready (web/cache.php) before anyone opens them.

Usage: python3 -m csfd.warm_pages priority-users.txt [address of the web]
"""
import sys
import time
import urllib.request

SITE = "https://csfd-recommender.com/"


def addresses(user_ids):
    yield from ("", "?view=users", "?view=films")
    for user_id in user_ids:
        yield f"predictions.php?user={user_id}"
        yield f"?view=recommend&id={user_id}"


def main(users_file, site=SITE):
    with open(users_file, encoding="utf-8") as f:
        user_ids = [line.split("#")[0].strip() for line in f]
    started = time.time()
    slowest = (0, "")
    for address in addresses(filter(None, user_ids)):
        page_started = time.time()
        try:
            with urllib.request.urlopen(site + address, timeout=60) as response:
                response.read()
        except OSError as error:
            print(f"Page {address or '(overview)'} not ready: {error}")
        slowest = max(slowest, (time.time() - page_started, address or "(overview)"))
    print(f"Pages ready in {time.time() - started:.1f} s, the slowest {slowest[1]} in {slowest[0]:.1f} s.")


if __name__ == "__main__":
    main(*sys.argv[1:])
