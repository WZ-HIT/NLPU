#!/bin/sh
set -eu
test "${HOME:-}" = /run/sdd-home
test -d /workspace/tests
test -d /workspace/scrapy
test ! -e /workspace/test-intentions
test ! -e /run/sdd-public
test -d /scratch && test -w /scratch
test -d /output && test -w /output
python - <<'PY'
import os
from pathlib import Path
assert os.statvfs('/workspace').f_flag & os.ST_RDONLY
assert not os.statvfs('/scratch').f_flag & os.ST_RDONLY
assert not any(Path('/workspace/.git').iterdir())
assert not any(Path('/workspace/.agents').iterdir())
PY
mkdir -p "$HOME" "$XDG_CACHE_HOME" "$CODEX_HOME"
umask 077
exec "$@"
