"""沙箱策略模型:声明「工具在子进程里能干什么」。

语义口径(与 ADR-013 一致):

- `paths`:数据访问白名单——**写**只允许白名单内;**读**放行白名单 + 解释器代码区
  (stdlib / site-packages,延迟 import 的正当需求),其余读取拒绝;
- `allow_network`:worker 内 socket 系操作的总开关(audit hook 在系统调用前拦截);
- `env_allowlist`:宿主环境变量透传名单,其余一律不进 worker(防 API key 等秘密泄漏);
- `timeout_s`:worker 墙钟,超时即 terminate(真取消);推荐配置为
  `timeout_s <= ToolSpec.timeout`,两层墙钟双保险;
- `cpu_seconds` / `memory_mb`:POSIX rlimit 尽力而为,无环境(Windows)静默跳过,
  不假装生效——契约用例只守「通用子进程 + 墙钟 + terminate」最低公共线。

模型是纯数据(冻结 pydantic),随请求帧传给 worker;worker 侧只读 dict,不 import pydantic。
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

__all__ = ["SandboxPolicy"]


class SandboxPolicy(BaseModel):
    """沙箱策略:路径白名单 / 网络开关 / 环境变量白名单 / 超时与资源上限。"""

    model_config = ConfigDict(frozen=True)

    paths: tuple[str, ...] = Field(default=())
    """数据访问白名单:写入仅限这些路径(含子路径);读取另放行解释器代码区。"""

    allow_network: bool = False
    """worker 内网络开关:默认全禁(socket connect / bind / 域名解析)。"""

    env_allowlist: tuple[str, ...] = Field(default=())
    """允许透传进 worker 的宿主环境变量名;不在名单内的变量 worker 不可见。"""

    timeout_s: float = Field(default=30.0, gt=0)
    """worker 墙钟:超时宿主侧 terminate 子进程(真取消,无残留)。"""

    cpu_seconds: float | None = Field(default=None, gt=0)
    """CPU 时间上限(POSIX rlimit RLIMIT_CPU,尽力而为;Windows 跳过)。"""

    memory_mb: int | None = Field(default=None, gt=0)
    """内存地址空间上限 MB(POSIX rlimit RLIMIT_AS,尽力而为;Windows 跳过)。"""
