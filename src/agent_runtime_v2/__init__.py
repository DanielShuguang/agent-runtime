"""agent-runtime-v2 · 企业级 Agent Runtime 骨架。

分层（依赖只向下）::

    cli / api
      └── runtime/     控制流（唯一允许 import restate 的地方）
            └── tools/ 统一调用出口
            └── audit/ 审计账本（append-only + 哈希链）
                  └── domain/  纯数据与纯函数，零 IO

设计文档见 ``docs/``；开工说明见仓库根目录 ``HANDOFF.md``。
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
