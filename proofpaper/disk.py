"""文件盘：把八块工作盘映射为一个 32KiB 文件。

实现题目要求的最小磁盘接口：

* :meth:`read` 读回整页 512 字节；
* :meth:`write` 只允许向全零页写一整页，写擦返回即持久（fsync）；
* :meth:`erase` 将整块 4096 字节清零。

单文件即可承载一站的盘（8 块 × 8 页 × 512 字节 = 32768 字节）。
重新打开同一文件即“重开同一盘”。
"""

import os

from .encoding import BLOCK_COUNT, BLOCK_SIZE, PAGE_SIZE, PAGES_PER_BLOCK


class FileDisk:
    """以普通文件为后端的 8 块工作盘。"""

    def __init__(self, path):
        import threading
        self.path = path
        self._lock = threading.Lock()
        self._fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        os.ftruncate(self._fd, BLOCK_COUNT * BLOCK_SIZE)

    # -- 原始页级接口 -----------------------------------------------------
    def read(self, b, p):
        """读块 ``b`` 内页 ``p``，返回恰好 512 字节。"""
        if not (0 <= b < BLOCK_COUNT and 0 <= p < PAGES_PER_BLOCK):
            raise ValueError("块号或页号越界")
        with self._lock:
            os.lseek(self._fd, b * BLOCK_SIZE + p * PAGE_SIZE, os.SEEK_SET)
            data = b""
            while len(data) < PAGE_SIZE:
                chunk = os.read(self._fd, PAGE_SIZE - len(data))
                if not chunk:
                    raise OSError("盘文件读不足一页")
                data += chunk
            return data

    def write(self, b, p, data):
        """只向全零页写一整页，落盘并 fsync 后返回。"""
        if not (0 <= b < BLOCK_COUNT and 0 <= p < PAGES_PER_BLOCK):
            raise ValueError("块号或页号越界")
        if not isinstance(data, (bytes, bytearray)) or len(data) != PAGE_SIZE:
            raise ValueError("write 必须写入恰好 512 字节")
        with self._lock:
            os.lseek(self._fd, b * BLOCK_SIZE + p * PAGE_SIZE, os.SEEK_SET)
            current = b""
            while len(current) < PAGE_SIZE:
                chunk = os.read(self._fd, PAGE_SIZE - len(current))
                if not chunk:
                    raise OSError("盘文件读不足一页")
                current += chunk
            if current != bytes(PAGE_SIZE):
                raise ValueError("只能向全零页写入")
            self._locked_pwrite(b, p, bytes(data))
            os.fsync(self._fd)

    def erase(self, b):
        """整块清零并持久化。"""
        if not (0 <= b < BLOCK_COUNT):
            raise ValueError("块号越界")
        zeros = bytes(BLOCK_SIZE)
        with self._lock:
            os.lseek(self._fd, b * BLOCK_SIZE, os.SEEK_SET)
            self._pwrite_locked(zeros)
            os.fsync(self._fd)

    def close(self):
        with self._lock:
            if self._fd is not None:
                os.fsync(self._fd)
                os.close(self._fd)
                self._fd = None

    # -- 供故障注入子类覆盖的钩子 ----------------------------------------
    def _pwrite_locked(self, data):
        """已定位到目标偏移并持锁的实际写入循环。"""
        view = memoryview(data)
        written = 0
        while written < len(view):
            n = os.write(self._fd, view[written:])
            if n <= 0:
                raise OSError("盘文件写不足")
            written += n

    def _locked_pwrite(self, b, p, data, whole_block=False):
        """已持锁：定位到页（或块）偏移后写入；子类可覆盖以制造半写。"""
        offset = b * BLOCK_SIZE if whole_block else b * BLOCK_SIZE + p * PAGE_SIZE
        os.lseek(self._fd, offset, os.SEEK_SET)
        self._pwrite_locked(data)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
