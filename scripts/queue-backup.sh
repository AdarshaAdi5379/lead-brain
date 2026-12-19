#!/bin/sh
# Called inside an isolated, temporary /data filesystem. Read a trusted archive
# on stdin. Only conversion writes an archive to stdout.
set -eu
case "$1" in
  convert) engine=redis ;;
  check) engine=valkey ;;
  *) exit 2 ;;
esac
cd /data
tar -xzf -
manifest=appendonlydir/appendonly.aof.manifest
test -s "$manifest" || { echo "Missing queue AOF manifest" >&2; exit 1; }
"$engine-server" --dir /data --appendonly yes --aof-load-truncated no \
  --aof-use-rdb-preamble no --auto-aof-rewrite-percentage 0 --save "" \
  --daemonize yes --logfile /tmp/start.log
cli() { "$engine-cli" --raw "$@"; }
trap 'cat /tmp/start.log >&2' EXIT
for i in $(seq 1 120); do
  if [ "$(cli ping 2>/dev/null)" = PONG ]; then break; fi
  test ! -s /tmp/start.log || ! grep -qiE 'fatal error|can.t handle RDB|bad file format' /tmp/start.log || exit 1
  sleep 1
done
test "$(cli ping)" = PONG
if [ "$1" = convert ]; then
  test "$(cli BGREWRITEAOF)" = "Background append only file rewriting started"
  for i in $(seq 1 300); do
    if cli info persistence | grep -q 'aof_rewrite_in_progress:0'; then break; fi
    sleep 1
  done
  cli info persistence | grep -q 'aof_rewrite_in_progress:0'
  cli info persistence | grep -q 'aof_last_bgrewrite_status:ok'
  grep -q '\.base\.aof .*type b' "$manifest"
fi
cli shutdown nosave
trap - EXIT
if [ "$1" = convert ]; then tar -czf - appendonlydir; fi
