#!/bin/sh
# Cron entry point (NFS Scheduled Task, every hour, as "me"): updates the code from GitHub, deploys the web pages,
# refreshes film stats when they are older than 4 hours and genres (from Wikidata) weekly, then scrapes. NFS ends a
# scheduled task 10 minutes 10 seconds after its start (measured 16 Dec 2026: three tasks mailed "return code -1" at
# exactly that time, the scraping still running), so the scraping ends 9 minutes after the task started by default,
# counting the steps before it (CSFD_MINUTES overrides it, e.g. when run as a daemon). Every process may also use
# only 120 s of CPU (the scraping stops itself before that).
# Speed: 5 requests/s with 8 parallel downloads (CSFD_RATE, CSFD_WORKERS).
# A step that dies (killed by NFS, crashed) is written to the log and to the overview page, and the task still ends
# with 0: the next run continues where it stopped, so NFS needn't mail "exited with no output and return code -1".
# The end of the log is copied to log.txt next to the published export (secrets/csfd-export.md), readable without SSH.
# Everything the task writes goes to the log, the shell's own messages too (such as "Killed" when a command is
# killed by NFS): NFS mails any output of a scheduled task, and problems are shown on the overview page instead.
# This comes first and starts no process: when the site has too many of them, already the first command ends the shell
# with "Cannot fork" (2 Jan 2027, a mail every 15 minutes). The trap writes it to the log and ends with 0.
LOG="$HOME/logs/csfd-crawl.log"
[ -d "$HOME/logs" ] || mkdir -p "$HOME/logs"
exec >> "$LOG" 2>&1
FINISHED=
trap 'STATUS=$?; [ -n "$FINISHED" ] || echo "task ended early with status $STATUS, the next run continues"; exit 0' EXIT
START=$(date +%s)
cd "${0%/*}" || exit 1
export PYTHONFAULTHANDLER=1
echo "$(date) task start (pid $$; limits: cpu $(ulimit -t) s, memory $(ulimit -v), data $(ulimit -d))"
timeout 40 python3 -m csfd.server_report
python3 -m csfd.crawl publish-log "$LOG"
# Only master: the branch "model" holds a model of 90 MB, taken below when it is new.
# GitHub sometimes doesn't answer: git waited 5 minutes on 18 Dec 2026.
timeout 60 git -c http.lowSpeedLimit=1000 -c http.lowSpeedTime=20 pull -q --ff-only origin master ||
  echo "$(date) git pull failed, running the current code"
# Only when requirements.txt changed: pip on every run costs CPU time and seconds.
if [ ! -f "$HOME/.csfd-requirements" ] || ! cmp -s requirements.txt "$HOME/.csfd-requirements"; then
  python3 -m pip install -q --user -r requirements.txt && cp requirements.txt "$HOME/.csfd-requirements"
fi
sh deploy-web.sh >> "$LOG" 2>&1
# A new model from GitHub, when there is one (published by publish-model.sh).
timeout 120 python3 -m csfd.download_model "${CSFD_PROTECTED:-/home/protected}/csfd-model.bin" >> "$LOG" 2>&1
# The stats rebuilds read in Python and use about a CPU second a second, so they read for 80 s a run and continue
# in the next one: with 300 s they were killed by the 120 s CPU limit (SIGXCPU) before saving what they had read.
# Each preparation step gets a time limit, so a slow one can't take the whole scheduled task from the scraping.
# A step ended by a signal (other than the time limit's SIGTERM, which timeout turns into 124) goes to the log and the
# overview page with the step's name, e.g. "film-stats".
died() {
  echo "$(date) step $1 killed by signal $2 after $3 s" >> "$LOG"
  python3 -m csfd.crawl note-error "$1" "killed by signal $2 after $3 s (no traceback: see the log)" >> "$LOG" 2>&1
}
# A step's limit is also cut to what is left of the task's 9 minutes, so NFS doesn't end the task in the middle of it.
limit() {
  STEP_START=$(date +%s)
  SECONDS_LEFT=$(( ${CSFD_MINUTES:-9} * 60 - STEP_START + START ))
  if [ "$SECONDS_LEFT" -lt 30 ]; then
    echo "$(date) step $5 skipped, no time left" >> "$LOG"
    return 0
  fi
  STEP_LIMIT=$1
  shift
  [ "$STEP_LIMIT" -gt "$SECONDS_LEFT" ] && STEP_LIMIT=$SECONDS_LEFT
  if command -v timeout >/dev/null; then timeout "$STEP_LIMIT" "$@"; else "$@"; fi
  STATUS=$?
  [ "$STATUS" -gt 128 ] && died "$4" $((STATUS - 128)) $(( $(date +%s) - STEP_START ))
  return 0
}
limit 90 python3 -m csfd.warm_pages priority-users.txt >> "$LOG" 2>&1
limit 150 python3 -m csfd.crawl prioritize priority-users.txt --rescrape-hours 24 --fans-max-age-hours 24 >> "$LOG" 2>&1
limit 420 python3 -m csfd.crawl film-stats --max-age-hours 4 --retry-hours 1 --seconds 80 >> "$LOG" 2>&1
limit 180 python3 -m csfd.crawl genres --max-age-hours 168 >> "$LOG" 2>&1
limit 180 python3 -m csfd.crawl series-stats --max-age-hours 24 --seconds 80 >> "$LOG" 2>&1
# Genres from ČSFD film pages (Wikidata lacks many, e.g. documentaries): for a minute a run, the best rated films first.
limit 120 python3 -m csfd.crawl film-genres --pages 400 --seconds 60 --rate "${CSFD_RATE:-5}" --workers "${CSFD_WORKERS:-8}" >> "$LOG" 2>&1
# The export for download (download-data.sh on the PC): weekly, written over runs in parts of two and a half minutes.
limit 240 python3 -m csfd.crawl publish-export --max-age-hours 168 --seconds 150 >> "$LOG" 2>&1
LEFT=$(( ${CSFD_MINUTES:-9} * 60 - $(date +%s) + START ))
if [ "$LEFT" -lt 60 ]; then
  echo "$(date) no time left for scraping after the preparation steps; task end" >> "$LOG"
  FINISHED=yes
  exit 0
fi
# Not exec: so the shell sees how the scraping ended.
STEP_START=$(date +%s)
python3 -m csfd.crawl run --minutes "$(( LEFT / 60 ))" --rate "${CSFD_RATE:-5}" --workers "${CSFD_WORKERS:-8}" >> "$LOG" 2>&1
STATUS=$?
[ "$STATUS" -gt 128 ] && died run $((STATUS - 128)) $(( $(date +%s) - STEP_START ))
echo "$(date) task end (scraping exit status $STATUS)" >> "$LOG"
FINISHED=yes
exit 0
