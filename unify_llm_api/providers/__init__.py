"""内置提供商预设：每个模块导出一个 PRESET 字典。"""

from .tencent_cnb import PRESET as TENCENT_CNB

PROVIDERS = {"tencent_cnb": TENCENT_CNB}

__all__ = ["PROVIDERS", "TENCENT_CNB"]
