"""proofpaper —— 三站打样机脱联纸额账本库。

每台打样机（甲、乙、丙）各自持有一块 8 块 × 8 页 × 512 字节的工作盘，
站间只交换不超过 512 字节的卡片（:meth:`Ledger.card` / :meth:`Ledger.take`），
整批脱联运行，各凭实有纸额开单。

公开入口：

* :func:`open` —— 打开（或新建）某站的本站盘；
* :class:`Ledger` —— 账本对象，提供 ``print_job`` / ``give`` / ``balance`` /
  ``card`` / ``take`` / ``compact`` 等方法；
* :class:`Short` —— 合法请求但余额不足时抛出。
"""

from .encoding import (
    INITIAL_BALANCE,
    MAX_CARD_BYTES,
    MAX_OPERATIONS,
    STATIONS,
)
from .ledger import Ledger, Short, open

__all__ = [
    "STATIONS",
    "INITIAL_BALANCE",
    "MAX_CARD_BYTES",
    "MAX_OPERATIONS",
    "Ledger",
    "Short",
    "open",
]
