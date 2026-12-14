# Loaded by noninteractive Bash, including bash -lc after /etc/profile.
export PATH=/opt/sdd-policy/bin:/opt/sdd-tools/bin:/opt/agent/bwrap/bin:/opt/agent/bin:/opt/agent/node/bin:/usr/local/bin:/usr/bin:/bin
export DO_NOT_TRACK=1
export OPENSPEC_TELEMETRY=0

# Shell functions avoid shebang execution rejected by the existing sandbox.
openspec() { /usr/local/bin/python3 /run/sdd-public/tool.py openspec "$@"; }
specify() { /usr/local/bin/python3 /run/sdd-public/tool.py specify "$@"; }
cc-sdd() { /usr/local/bin/python3 /run/sdd-public/tool.py cc-sdd "$@"; }

# Prevent misleading empty results from git grep/log/status in .git-stripped base snapshots
# while keeping `git --version` working for runtime probes.
if [ "${SDD_NO_GIT_INDEX:-0}" = "1" ]; then
  git() {
    if [ "${1:-}" = "--version" ] || [ "${1:-}" = "-v" ]; then
      command git "$@"
      return $?
    fi
    echo "ERROR: /workspace is a read-only base snapshot with no usable Git index or repository history (git search/history commands return misleading empty output). Use grep -RInE, find, python3, and /workspace/test-intentions/read.py instead." >&2
    return 2
  }
fi
