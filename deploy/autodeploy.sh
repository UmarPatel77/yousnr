#!/usr/bin/env bash
# Auto-deploy: a timer runs this every 2 minutes (set up by deploy/autodeploy-install.sh, which update.sh runs).
# When main on GitHub has new code, not just the transcripts and pages the server pushes itself, it runs
# update.sh, exactly as `ssh yousnr "bash ~/yousnr/deploy/update.sh"` would. So merging a pull request is
# enough: the server is updated about 2 minutes later.
#   pause:   touch ~/yousnr/.hold        resume: rm ~/yousnr/.hold
#   log:     journalctl -u yousnr-autodeploy -n 50
set -uo pipefail
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$APP"
[ -e "$APP/.hold" ] && exit 0
git fetch -q origin main 2>/dev/null || exit 0               # GitHub unreachable: try again next time
new="$(git rev-parse origin/main)"
git merge-base --is-ancestor "$new" HEAD && exit 0           # nothing new
if git diff --quiet "HEAD...$new" -- . ':(exclude)data' ':(exclude)docs'; then
  exit 0                                                     # only transcripts and pages: the server merges those
fi
failed="$APP/.deploy-failed"
if [ -f "$failed" ] && [ "$(cat "$failed")" = "$new" ]; then
  exit 0                                                     # this version didn't deploy: wait for a newer one
fi
echo "deploying $(git log -1 --format='%h %s' "$new")"
if bash "$APP/deploy/update.sh"; then
  rm -f "$failed"
else
  echo "$new" > "$failed"
  echo "the update failed; it's tried again when there's a newer version (or after: rm $failed)"
  exit 1
fi
