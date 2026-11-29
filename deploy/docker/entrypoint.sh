#!/bin/sh
# server | console | <any entelia command>. ENTELIA_PACKAGES: extra pip packages installed at
# start (a quick way to try one; build an image `FROM entelia` for anything that stays).
set -e
if [ -n "$ENTELIA_PACKAGES" ]; then
  pip install --no-cache-dir --user $ENTELIA_PACKAGES
fi
case "$1" in
  server)
    shift
    exec entelia serve --config "$ENTELIA_CONFIG" --host 0.0.0.0 --port "${ENTELIA_PORT:-8080}" "$@"
    ;;
  console)
    shift
    exec python -m entelia_console --config "$ENTELIA_CONFIG" --host 0.0.0.0 \
      --port "${ENTELIA_CONSOLE_PORT:-8790}" --executors "${ENTELIA_CONSOLE_EXECUTORS:-0}" "$@"
    ;;
  *)
    exec entelia "$@"
    ;;
esac
