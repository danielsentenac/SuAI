#!/bin/bash
# Copy the project to the supervisor computer and (re)start the services and timers.
# Addresses come from site.conf (see site.conf.example and deploy/configure.sh).
set -euo pipefail
cd "$(dirname "$0")/.."
deploy/configure.sh
get() { grep -E "^$1=" site.conf | tail -n 1 | cut -d= -f2-; }
target=$(get SUAI_SSH); root=$(get SUAI_SSH_ROOT); dir=$(get SUAI_DIR)
rsync -a --delete --exclude '__pycache__' --exclude '.pytest_cache' --exclude '.git' --exclude 'data' --exclude 'deploy/build' ./ "$target:$dir/"
scp -q deploy/build/* "$root:/etc/systemd/system/"
ssh "$root" 'systemctl daemon-reload && systemctl enable -q suai-buffer suai-status && if grep -q "^SUAI_KNOW_BIND=." "'$dir'/site.conf"; then systemctl enable -q suai-knowweb && systemctl restart suai-knowweb; fi && systemctl enable -q --now suai-report-weekly.timer suai-report-monthly.timer suai-leak-daily.timer suai-pressure.timer suai-vent.timer && systemctl restart suai-buffer suai-status && if [ -x "'"$dir"'/../ollama/bin/ollama" ]; then systemctl enable -q --now suai-llm; fi'
