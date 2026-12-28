#!/bin/sh
set -eu
cd "$(dirname "$0")"
case "$(hugo version)" in
  "hugo v0.160.0"[-+]*extended*) ;;
  *) echo "Use Hugo Extended 0.160.0" >&2; exit 1 ;;
esac
TZ=UTC hugo --minify --cleanDestinationDir
