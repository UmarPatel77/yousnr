#!/usr/bin/env bash
# Updates the server to the newest code on GitHub. Auto-deploy (deploy/autodeploy.sh) runs this by itself about
# 2 minutes after something new is merged into main; you can also run it by hand:
#   ssh yousnr "bash ~/yousnr/deploy/update.sh"
# Turns YouSNR off (it finishes what it's doing), gets the new code, updates Playwright and its
# Chromium, yt-dlp and the other packages to their newest versions, keeps the browser sandbox set up,
# rebuilds and publishes the pages, and turns YouSNR back on (also if a step fails).
set -euo pipefail
APP="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="$HOME/yousnr-venv/bin/python"
cd "$APP"

if [ "${1:-}" = "--after-pull" ]; then
  was_on="${2:-}"                                     # (still holding the lock taken below, across the exec)
else
  exec 9>/tmp/yousnr-update.lock                      # one update at a time: by hand or by auto-deploy
  if ! flock -n 9; then
    echo "An update is already running; this one isn't needed."
    exit 0
  fi
  was_on="$(systemctl is-active yousnr 2>/dev/null || true)"
fi
turn_back_on() {
  if [ "$was_on" = "active" ] && ! systemctl is-active --quiet yousnr; then
    echo "== turning on"
    sudo systemctl daemon-reload                      # in case the service file was changed (setup rewrites it)
    sudo systemctl start yousnr
    sleep 8
  fi
}
trap turn_back_on EXIT

if [ "${1:-}" != "--after-pull" ]; then
  echo "== turning off"
  sudo systemctl stop yousnr || true
  echo "== getting the update"
  git pull --no-rebase --no-edit
  trap - EXIT
  exec bash "$APP/deploy/update.sh" --after-pull "$was_on"     # the rest runs from the version just pulled
fi

echo "== updating Playwright and its browser, yt-dlp and the rest"
pw_before="$("$PY" -m pip show playwright 2>/dev/null | awk '/^Version:/{print $2}')"
"$PY" -m pip install -q -U --disable-pip-version-check pip
"$PY" -m pip install -q -U --disable-pip-version-check -r requirements.txt
pw_after="$("$PY" -m pip show playwright 2>/dev/null | awk '/^Version:/{print $2}')"
if [ "$pw_before" != "$pw_after" ]; then
  echo "   Playwright $pw_before -> $pw_after"
  sudo "$PY" -m playwright install-deps chromium >/dev/null \
    || echo "   !! couldn't install the system libraries the new browser needs (see above)"
fi
"$PY" -m playwright install chromium \
  || echo "   !! couldn't download Playwright's Chromium (see above)"   # only downloads when there's a new one
"$PY" - <<'EOF' || true
import json, pathlib, playwright
f = pathlib.Path(playwright.__file__).parent / "driver" / "package" / "browsers.json"
b = next(x for x in json.loads(f.read_text())["browsers"] if x["name"] == "chromium")
print(f"   Playwright's Chromium: {b['browserVersion']}")
EOF
bash "$APP/deploy/browser-sandbox.sh" --no-restart || true
echo "== auto-deploy"
bash "$APP/deploy/autodeploy-install.sh" || echo "   !! couldn't set up auto-deploy (see above)"

echo "== rebuilding pages"
"$PY" yousnr.py build
git add -A data docs
if ! git diff --cached --quiet; then
  git commit -q -m "Rebuild pages after update"
  git push -q
  echo "   published"
fi
turn_back_on
"$PY" yousnr.py status
