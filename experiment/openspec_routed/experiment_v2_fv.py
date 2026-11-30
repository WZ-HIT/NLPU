"""OpenSpec-Routed v2-fv experiment CLI entrypoint (pre-PR Issues + two-stage routing + offline FV tools).

Defaults:
  --fv-tools        ON  (mounts read-only /run/fv-tools and /run/fv-runtime)
  --inline-issues   ON
  --routed-spec     ON
  --prs             pilot8 (use --prs all30 for full 30-PR Scrapy sweep)
  --output          /data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v2-fv-20261130
"""

from __future__ import annotations

from pathlib import Path

from .experiment_v1 import main as run_main

DEFAULT_V2_OUTPUT = Path("/data2/wangzuohit/NLPU-experiments/test-intention/openspec-routed-v2-fv-20261130")


if __name__ == "__main__":
    run_main(default_output=DEFAULT_V2_OUTPUT, default_fv_tools=True, default_prs="pilot8")
