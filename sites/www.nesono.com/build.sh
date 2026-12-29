#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "$(hugo version)" in
  "hugo v0.170.0"[-+\ ]*) ;;
  *) echo "Use Hugo 0.170.0" >&2; exit 1 ;;
esac
TZ=UTC hugo --minify --cleanDestinationDir
