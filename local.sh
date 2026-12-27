#!/bin/sh
set -eu
export JWT_SECRET="${JWT_SECRET:-$(python -c 'import secrets;print(secrets.token_hex(32))')}"
export WEBHOOK_SECRET="${WEBHOOK_SECRET:-whsec_aiopen_r2_test}"
export ENABLE_EVAL="${ENABLE_EVAL:-1}"
exec python -m uvicorn tomato.main:app --port "${PORT:-8000}" --log-level warning
