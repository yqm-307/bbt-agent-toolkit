#!/bin/sh
set -eu

usage() {
    printf '%s\n' \
        'Usage:' \
        '  sh check.sh baseline REPO CHECKS_JSON BASELINE_JSON --allow-execution' \
        '  sh check.sh verify REPO BASELINE_JSON --allow-execution' \
        'BASELINE_JSON must be an absolute path. Both actions run the approved checks.'
}

case "$#:${1-}" in
    1:--help) usage; exit 0 ;;
    5:baseline) baseline=$4; authorization=$5 ;;
    4:verify) baseline=$3; authorization=$4 ;;
    *) usage >&2; exit 2 ;;
esac

if [ "$authorization" != --allow-execution ]; then
    usage >&2
    exit 2
fi
case "$baseline" in
    /*) ;;
    *) usage >&2; exit 2 ;;
esac
if ! command -v nanolize >/dev/null 2>&1; then
    printf '%s\n' 'nanolize is not on PATH; see tools/nanolize/README.md.' >&2
    exit 127
fi

if [ "$1" = baseline ]; then
    exec nanolize baseline --checks="$3" --output="$baseline" --allow-execution --json -- "$2"
fi
exec nanolize verify --baseline="$baseline" --allow-execution --no-repair --json -- "$2"
