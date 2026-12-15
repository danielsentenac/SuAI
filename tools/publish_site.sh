#!/bin/bash
# Copy the web site built on the supervisor computer to the web server.
# Runs on a computer that reaches both (the supervisor has no access to the web server).
# Addresses come from site.conf: SUAI_SSH (supervisor), SUAI_SITE_SSH and SUAI_SITE_DIR (web server).
#
# usage: tools/publish_site.sh            copy the site as it is on the supervisor
#        tools/publish_site.sh --build    rebuild it on the supervisor first
set -euo pipefail
cd "$(dirname "$0")/.."
get() { grep -E "^$1=" site.conf | tail -n 1 | cut -d= -f2-; }
from=$(get SUAI_SSH); dir=$(get SUAI_DIR); to=$(get SUAI_SITE_SSH); dest=$(get SUAI_SITE_DIR)
if [ -z "$to" ] || [ -z "$dest" ]; then echo "site.conf: SUAI_SITE_SSH and SUAI_SITE_DIR are not set"; exit 1; fi
if [ "${1:-}" = "--build" ]; then
    ssh "$from" "cd $dir && python3 tools/build_site.py --data /var/lib/suai --out /var/lib/suai/site"
fi
mkdir -p data/site
rsync -a --delete "$from:/var/lib/suai/site/" data/site/
rsync -a --no-perms --no-group --chmod=D2775,F664 data/site/ "$to:$dest/"
echo "published $(find data/site -type f | wc -l) files to $dest"
