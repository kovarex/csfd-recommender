"""Says what the server is busy with: its processes and who visits the web. Goes to the log on every run of run-crawl.sh.

No addresses of visitors are written, only how many there are and how the programs call themselves.
Usage: python3 -m csfd.server_report
"""
import collections
import glob
import os
import re
import resource
import subprocess
import time
from datetime import datetime, timedelta, timezone

LINE = re.compile(r'(\S+) \S+ \S+ \[([^\]]+)\] "(?:\S+ )?(\S*)[^"]*" (\d{3}) \S+(?: "[^"]*" "([^"]*)")?')
TAIL = 8_000_000  # bytes of the access log


def processes():
    try:
        rows = subprocess.run(["ps", "-axo", "user,rss,etime,time,command"], capture_output=True, text=True,
                              timeout=20).stdout.splitlines()[1:]
    except (OSError, subprocess.SubprocessError) as error:
        return [f"processes unknown: {error}"]
    groups = collections.defaultdict(list)
    for row in rows:
        fields = row.split(None, 4)
        if len(fields) == 5:
            groups[fields[0], " ".join(fields[4].split()[:3])[:70]].append(fields)
    lines = [f"{len(rows)} processes, limit {resource.getrlimit(resource.RLIMIT_NPROC)[0]}, "
             f"load {' '.join(f'{x:.1f}' for x in os.getloadavg())}"]
    for (user, name), found in sorted(groups.items(), key=lambda item: -len(item[1]))[:12]:
        lines.append(f"  {len(found)}x {user} {name}: {sum(int(f[1]) for f in found) // 1024} MB, "
                     f"longest {max((f[2] for f in found), key=lambda t: (len(t), t))}")
    return lines


def kind(path):
    """The page without the ids: ?view=user&id=123 -> ?view=user."""
    view = re.search(r"[?&]view=([a-z-]+)", path)
    if view:
        return "?view=" + view[1]
    return re.sub(r"/data/[^/]+", "/data/...", path.split("?")[0])[:40]


def visits(path, hours=1):
    with open(path, "rb") as f:
        f.seek(max(0, os.path.getsize(path) - TAIL))
        text = f.read().decode("utf-8", "replace")
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    agents, pages, statuses, addresses, per_hour = (collections.Counter() for _ in range(5))
    for line in text.splitlines():
        found = LINE.match(line)
        if not found:
            continue
        try:
            at = datetime.strptime(found[2], "%d/%b/%Y:%H:%M:%S %z")
        except ValueError:
            continue
        per_hour[at.astimezone(timezone.utc).strftime("%d %Hh")] += 1
        if at >= since:
            agents[(found[5] or "-")[:110]] += 1
            pages[kind(found[3])] += 1
            statuses[found[4]] += 1
            addresses[found[1]] += 1
    lines = [f"{os.path.basename(path)} ({os.path.getsize(path) // 1024} kB), visits an hour (UTC): "
             + ", ".join(f"{hour} {count}" for hour, count in list(per_hour.items())[-30:])]
    lines.append(f"  last {hours} h: {sum(pages.values())} requests from {len(addresses)} addresses, the busiest one "
                 f"{max(addresses.values(), default=0)}; answers {dict(statuses)}; pages {dict(pages.most_common(8))}")
    lines += [f"  {count}x {agent}" for agent, count in agents.most_common(8)]
    return lines


def main():
    started = time.time()
    lines = processes()
    logs = [p for p in glob.glob("/home/logs/*access*") + glob.glob("/home/logs/*error*") if not p.endswith(".gz")]
    lines.append("log files: " + (", ".join(f"{p} {os.path.getsize(p) // 1024} kB" for p in logs) or "none in /home/logs"))
    for path in logs:
        try:
            if "access" in path:
                lines += visits(path)
            else:
                with open(path, "rb") as f:
                    f.seek(max(0, os.path.getsize(path) - 4000))
                    ends = f.read().decode("utf-8", "replace").splitlines()[-5:]
                lines += ["  " + re.sub(r"\[client [^\]]*\]|\b\d+\.\d+\.\d+\.\d+\b", "", end)[:220] for end in ends]
        except OSError as error:
            lines.append(f"{path} not readable: {error}")
    print("Server report: " + "\n".join(lines) + f"\nServer report took {time.time() - started:.1f} s.")


if __name__ == "__main__":
    main()
