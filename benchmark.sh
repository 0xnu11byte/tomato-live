#!/bin/sh
set -eu
tmp=$(mktemp -d ./bench.XXXXXXXX)
DB_PATH="$tmp/test.db" PORT=8091 ./local.sh &
pid=$!
trap 'kill "$pid"; wait "$pid" || true; rm -rf "$tmp"' EXIT
for i in $(seq 1 30); do
  if curl -sf http://127.0.0.1:8091/health >/dev/null; then break; fi
  sleep 1
done
python simulate.py --url http://127.0.0.1:8091 --orders 300 --race
