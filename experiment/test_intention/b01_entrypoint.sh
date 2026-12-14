#!/bin/sh
set -eu
test "${HOME:-}" = /run/sdd-home
test -d /workspace/test-intentions
test ! -e /workspace/tests
test ! -e /workspace/scrapy
test -d /workspace/results && test -w /workspace/results
python - <<'PY'
import os
assert os.statvfs('/workspace').f_flag & os.ST_RDONLY
assert os.statvfs('/workspace/test-intentions').f_flag & os.ST_RDONLY
assert not os.statvfs('/workspace/results').f_flag & os.ST_RDONLY
assert not os.statvfs('/run/sdd-home').f_flag & os.ST_RDONLY
PY
mkdir -p "$HOME" "$XDG_CACHE_HOME" "$CODEX_HOME"
(set -C; printf '%s\n' B01 > "$HOME/.b01-started") 2>/dev/null || exit 67
umask 077
exec "$@"
