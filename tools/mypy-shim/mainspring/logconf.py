# 仅供 mypy 使用(见 types.py 顶部说明);覆盖面守卫在 test_server_agui。
from core.logconf import configure_logging as configure_logging
from core.logconf import log_event as log_event
from core.logconf import run_prefix as run_prefix

__all__ = ["configure_logging", "log_event", "run_prefix"]
