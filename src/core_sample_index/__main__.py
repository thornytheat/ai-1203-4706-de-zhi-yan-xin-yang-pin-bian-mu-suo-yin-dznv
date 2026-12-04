"""模块直接运行入口：python -m core_sample_index。"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from core_sample_index.console_app import run_entrypoint


def bootstrap_paths() -> dict[str, str]:
    """确保工作目录下默认持久化与配置环境变量已就位。"""
    cwd = Path.cwd()
    defaults = {
        "CORE_INDEX_DB": str(cwd / "var" / "core_catalog.sqlite3"),
        "CORE_INDEX_ARCHIVE_DIR": str(cwd / "var" / "lineage_snapshots"),
        "CORE_STRATIGRAPHY_CFG": str(cwd / "configs" / "stratigraphy_rules.json"),
        "CORE_RERANK_CFG": str(cwd / "configs" / "rerank_profile.json"),
    }
    resolved: dict[str, str] = {}
    for env_key, default_path in defaults.items():
        val = os.environ.get(env_key)
        if not val:
            os.environ[env_key] = default_path
            resolved[env_key] = default_path
        else:
            resolved[env_key] = val
    return resolved


def invoke(args: list[str] | None = None) -> int:
    bootstrap_paths()
    return run_entrypoint(args)


if __name__ == "__main__":
    sys.exit(invoke(sys.argv[1:]))
