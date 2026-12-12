"""单机账本：崩溃安全、线程安全、八块工作盘续账。

持久化策略
==========
* 每次状态变化都把**完整状态**写入一个此前全零的页（影子页），页尾带
  CRC32，写完即 fsync。半页写入会令 CRC 失效，重开时该页被忽略，
  上一个有效页仍然完整——已回执的结果不丢，未回执的写要么整页生效
  （CRC 正确）要么完全不生效。
* 旧页只由 :meth:`Ledger.compact` 回收：先把当前状态快照写到新页并
  持久化，再擦除不含新快照的旧块。快照的编码与整页写都在账本锁内完成，
  因此并发提交不可能被快照里的旧状态覆盖。
* 整理结束后至多两块含非零字节：快照所在块，以及整理期间因擦除实现
  （磁盘层分段写）而需要保留的另一块。

并发模型
========
每站一个进程、多线程共用一个 :class:`Ledger`，所有账本方法由一把普通
互斥锁串行化。整理擦除期间账本锁仍被持有，其他线程的开单在锁上排队，
擦除一结束即获锁完成提交并读回新余额——磁盘层可在擦除的分段写入之间
注入暂停（见 ``proofpaper_demo.FaultDisk``），暂停窗口内发起的开单
会在放行后的第一时间原子完成。
"""

import threading

from .encoding import (
    BLOCK_COUNT,
    CHANNELS,
    CHANNEL_INDEX,
    CHANNEL_COUNT,
    MAX_OPERATIONS,
    PAGES_PER_BLOCK,
    TOTAL_PAGES,
    decode_card,
    decode_page,
    encode_card,
    encode_page,
)
from .encoding import STATIONS

__all__ = ["Ledger", "Short", "open"]

#: 全零页低于该水位即触发整理。
_LOW_WATER = 3
#: 擦块期间（锁外）别处必须保留的全零页数，供并发提交使用。
_ERASE_RESERVE = 1


class Short(Exception):
    """合法请求但本站余额不足时抛出；抛出前后账本状态不变。"""


def _positive_int(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} 必须是正整数")
    return value


def _block_of(page_index):
    return page_index // PAGES_PER_BLOCK


def _block_pages(block):
    start = block * PAGES_PER_BLOCK
    return range(start, start + PAGES_PER_BLOCK)


class Ledger:
    """某一站在自己工作盘上的账本对象，请通过 :func:`open` 获得。"""

    def __init__(self, disk, station):
        if station not in STATIONS:
            raise ValueError("站名必须是 甲、乙 或 丙")
        self._disk = disk
        self._station = station
        # 普通互斥锁。所有账本方法都在这把锁上串行；多线程共用账本时，
        # 后到的调用（含整理擦除窗口内启动的开单线程）在锁上排队，
        # compact 一结束即获锁。绝不能用 RLock：它允许同一进程内的线程
        # 在持有者调用栈中重入，会让并发线程读到整理中途的不一致状态。
        self._lock = threading.Lock()

        self._balance = 0
        self._op_count = 0
        self._lsn = 0
        # 六个有序通道各自的 (序号, 累计张数)
        self._channels = [(0, 0)] * CHANNEL_COUNT
        # 页级簿记：_page_lsn[i] 为该页有效状态的 LSN，None 表示无有效页
        self._page_lsn = [None] * TOTAL_PAGES
        self._zero_pages = set()
        self._torn_pages = set()

        self._scan_or_initialize()

    # ------------------------------------------------------------------
    # 开账与恢复
    # ------------------------------------------------------------------
    def _scan_or_initialize(self):
        best = None
        for idx in range(TOTAL_PAGES):
            raw = self._disk.read(_block_of(idx), idx % PAGES_PER_BLOCK)
            try:
                rec = decode_page(raw)
            except ValueError:
                # 半页写入等损坏：不是全零页，不可分配，恢复时忽略
                self._torn_pages.add(idx)
                continue
            if rec is None:
                self._zero_pages.add(idx)
                continue
            if rec["station"] != self._station:
                raise ValueError(
                    f"该盘属于 {rec['station']} 站，不能以 {self._station} 站续用"
                )
            self._page_lsn[idx] = rec["lsn"]
            if best is None or rec["lsn"] > best["lsn"]:
                best = rec
        if best is None:
            if self._torn_pages:
                raise ValueError("盘上只有损坏页，没有可续用的账")
            # 全零盘：从 16 张起账
            self._balance = 16
            self._persist_locked()
        else:
            self._balance = best["balance"]
            self._op_count = best["op_count"]
            self._lsn = best["lsn"]
            self._channels = list(best["channels"])

    # ------------------------------------------------------------------
    # 页分配与持久化
    # ------------------------------------------------------------------
    def _find_zero_page_locked(self, prefer_block=None):
        if prefer_block is not None:
            for idx in _block_pages(prefer_block):
                if idx in self._zero_pages:
                    return idx
        for idx in range(TOTAL_PAGES):
            if idx in self._zero_pages:
                return idx
        raise RuntimeError("工作盘已无全零页可用")

    def _persist_locked(self):
        """把当前内存状态作为新 LSN 的完整页写入全零页。"""
        self._ensure_space_locked()
        self._lsn += 1
        slot = self._find_zero_page_locked()
        data = encode_page(
            self._lsn, self._station, self._balance,
            self._op_count, self._channels,
        )
        self._disk.write(_block_of(slot), slot % PAGES_PER_BLOCK, data)
        # 写入成功并 fsync 后才提交内存状态
        self._zero_pages.discard(slot)
        self._page_lsn[slot] = self._lsn

    def _write_snapshot_locked(self):
        """整理专用：在锁内编码并落盘一张完整快照，返回其 LSN。

        编码与整页写必须同在锁内：若在锁外写，并发提交会被快照里的
        旧状态覆盖。锁外只允许做块擦除。
        """
        self._lsn += 1
        data = encode_page(
            self._lsn, self._station, self._balance,
            self._op_count, self._channels,
        )
        anchor_idx = max(
            (i for i in range(TOTAL_PAGES) if self._page_lsn[i] is not None),
            key=lambda i: self._page_lsn[i],
        )
        anchor = _block_of(anchor_idx)
        slot = self._find_zero_page_locked(anchor)
        self._disk.write(_block_of(slot), slot % PAGES_PER_BLOCK, data)
        self._zero_pages.discard(slot)
        self._page_lsn[slot] = self._lsn
        return self._lsn

    # ------------------------------------------------------------------
    # 空间回收
    # ------------------------------------------------------------------
    def _free_count_locked(self):
        return len(self._zero_pages)

    def _nonzero_block_count_locked(self):
        count = 0
        for b in range(BLOCK_COUNT):
            if any(idx not in self._zero_pages for idx in _block_pages(b)):
                count += 1
        return count

    def _ensure_space_locked(self):
        while self._free_count_locked() <= _LOW_WATER:
            if not self._compact_iteration_locked():
                break

    def _compact_iteration_locked(self):
        """锁内写快照并擦除一个旧块；全程不释放账本锁。

        擦除本身只占用磁盘的内部锁，演示/故障注入可在磁盘层的擦除窗口
        内安排并发开单：该线程在账本锁上排队，擦除一结束即获锁完成提交。
        簿记因此不会与擦除产生竞态。返回是否擦了块。
        """
        anchor_idx = max(
            (i for i in range(TOTAL_PAGES) if self._page_lsn[i] is not None),
            key=lambda i: self._page_lsn[i],
        )
        anchor = _block_of(anchor_idx)

        # 快照优先落进锚块自身的全零页，避免把新块变成第三个占用块
        anchor_zero = [i for i in _block_pages(anchor)
                       if i in self._zero_pages]
        if not anchor_zero and self._free_count_locked() < _ERASE_RESERVE + 1:
            return False
        snap_lsn = self._write_snapshot_locked()

        candidates = []
        for b in range(BLOCK_COUNT):
            if b == anchor:
                continue
            # 块内没有任何不旧于快照的有效页，整块才可能作废
            if all(
                self._page_lsn[i] is None or self._page_lsn[i] < snap_lsn
                for i in _block_pages(b)
            ):
                candidates.append(b)
        # 优先擦零页最少（最满）的块，尽量少牺牲可分配空间
        candidates.sort(
            key=lambda b: (
                sum(1 for i in _block_pages(b) if i in self._zero_pages), b
            )
        )
        for victim in candidates:
            # 账本锁不释放，簿记在此期间无并发改动，可直接整盘擦除
            self._disk.erase(victim)
            for i in _block_pages(victim):
                self._page_lsn[i] = None
                self._torn_pages.discard(i)
                self._zero_pages.add(i)
            return True
        return False

    def compact(self):
        """回收旧块；无并发调用时整理完至多两块含非零字节。"""
        with self._lock:
            while (self._nonzero_block_count_locked() > 2
                   or self._free_count_locked() <= _LOW_WATER):
                if not self._compact_iteration_locked():
                    break
        return None

    # ------------------------------------------------------------------
    # 业务操作
    # ------------------------------------------------------------------
    def print_job(self, pages, up):
        """按每张排 ``up`` 页扣纸（up ∈ {1,2,4}），尾张未排满也扣一张。"""
        _positive_int(pages, "pages")
        _positive_int(up, "up")
        if up not in (1, 2, 4):
            raise ValueError("up 只能是 1、2 或 4")
        need = (pages + up - 1) // up
        with self._lock:
            if self._op_count >= MAX_OPERATIONS:
                raise RuntimeError("本批成功操作已达一百万次上限")
            if need > self._balance:
                raise Short(
                    f"需要 {need} 张，本站余额仅 {self._balance} 张"
                )
            self._balance -= need
            self._op_count += 1
            self._persist_locked()
            return need

    def give(self, to, n):
        """让给另一站 ``n`` 张；回执一出，本站立即失去这部分用额。"""
        _positive_int(n, "n")
        if not isinstance(to, str) or to not in STATIONS:
            raise ValueError("受让站必须是 甲、乙 或 丙")
        if to == self._station:
            raise ValueError("不能让纸给本站")
        with self._lock:
            if self._op_count >= MAX_OPERATIONS:
                raise RuntimeError("本批成功操作已达一百万次上限")
            if n > self._balance:
                raise Short(
                    f"让出 {n} 张，但本站余额仅 {self._balance} 张"
                )
            idx = CHANNEL_INDEX[(self._station, to)]
            seq, total = self._channels[idx]
            new_channels = list(self._channels)
            new_channels[idx] = (seq + 1, total + n)
            self._balance -= n
            self._op_count += 1
            self._channels = new_channels
            self._persist_locked()
            return n

    def balance(self):
        """返回调用期间同一时刻可立即使用的张数。"""
        with self._lock:
            return self._balance

    def card(self):
        """导出本站此刻所知全部交班事实的完整卡（定长 bytes）。"""
        with self._lock:
            return encode_card(self._station, self._channels)

    def take(self, card):
        """接受本批任一站的完整卡，返回入账后的本站余额。

        按通道序号合并：序号落后的通道（旧卡、转抄卡）直接跳过；同序号
        但累计额矛盾、或新序号累计额反而变小的卡抛 :class:`ValueError`。
        指定本站为收站、且本站首次得知的让额才计入余额，重复送达只兑现
        一次。失败时原账不变。
        """
        sender, incoming = decode_card(card)
        if sender not in STATIONS:  # 解码已保证，防御性保留
            raise ValueError("卡片来源站非法")
        with self._lock:
            new_channels = list(self._channels)
            credit = 0
            changed = False
            for i, (_frm, to) in enumerate(CHANNELS):
                cseq, ctotal = incoming[i]
                kseq, ktotal = new_channels[i]
                if cseq < kseq:
                    # 旧卡/转抄卡可能落后：该通道已被本站更新的事实超越，
                    # 直接跳过，不能拒绝整张卡
                    continue
                if cseq == kseq:
                    if ctotal != ktotal:
                        raise ValueError("同序号卡片的累计额与已知事实矛盾")
                    continue
                if ctotal < ktotal:
                    raise ValueError("卡片累计额小于已知事实，拒绝入账")
                if to == self._station:
                    credit += ctotal - ktotal
                new_channels[i] = (cseq, ctotal)
                changed = True
            if changed:
                self._balance += credit
                self._channels = new_channels
                self._persist_locked()
            return self._balance

    # ------------------------------------------------------------------
    def close(self):
        with self._lock:
            close = getattr(self._disk, "close", None)
            if callable(close):
                close()

    @property
    def station(self):
        return self._station


def open(disk, station):
    """接手站名为甲、乙或丙的本站盘。

    全零盘从 16 张起账；已有账的盘按原站名续用，站名不符抛
    :class:`ValueError`。
    """
    return Ledger(disk, station)
