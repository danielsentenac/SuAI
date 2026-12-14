#!/bin/bash
# Replace the generic addresses by those of your installation.
#
# Reads site.conf (copy site.conf.example and fill it in), checks that no placeholder
# is left, and writes the systemd units with your account, folder and mail file into
# deploy/build/. The Python code reads site.conf directly, so nothing else needs editing.
#
# usage: deploy/configure.sh            build deploy/build/ from site.conf
#        deploy/configure.sh --check    also test that the servlet and the supervisor answer
set -euo pipefail
cd "$(dirname "$0")/.."

if [ ! -f site.conf ]; then
    cp site.conf.example site.conf
    echo "site.conf created from the example. Put your addresses in it, then run this script again."
    exit 1
fi

get() { grep -E "^$1=" site.conf | tail -n 1 | cut -d= -f2-; }

missing=0
for name in SUAI_SERVLET_URL SUAI_LOGBOOK_URL SUAI_SSH SUAI_SSH_ROOT SUAI_USER SUAI_DIR SUAI_MAIL_CONF; do
    value=$(get "$name")
    if [ -z "$value" ]; then
        echo "site.conf: $name is not set"; missing=1
    elif [[ "$value" == *.example* ]]; then
        echo "site.conf: $name still holds the example address ($value)"; missing=1
    fi
done
[ "$missing" = 0 ] || exit 1

user=$(get SUAI_USER); dir=$(get SUAI_DIR); mail=$(get SUAI_MAIL_CONF)
rm -rf deploy/build && mkdir -p deploy/build
for f in deploy/*.service; do
    sed -e "s|@USER@|$user|g" -e "s|@DIR@|$dir|g" -e "s|@MAIL_CONF@|$mail|g" "$f" > "deploy/build/$(basename "$f")"
done
cp deploy/*.timer deploy/build/
if grep -l "@[A-Z_]*@" deploy/build/* 2>/dev/null; then
    echo "a placeholder was left in the files above"; exit 1
fi
echo "units written to deploy/build/ for user $user, folder $dir"

if [ "${1:-}" = "--check" ]; then
    if curl -s -o /dev/null --max-time 8 "$(get SUAI_SERVLET_URL)"; then echo "servlet answers"; else echo "servlet does NOT answer: $(get SUAI_SERVLET_URL)"; fi
    if ssh -o BatchMode=yes -o ConnectTimeout=8 "$(get SUAI_SSH)" true 2>/dev/null; then echo "supervisor answers"; else echo "supervisor does NOT answer: $(get SUAI_SSH)"; fi
fi
