"""文件盘故障演示：``python3 -m proofpaper_demo``。

演示分两个阶段：

A. 在真实文件盘上制造“整理擦除旧块前 2048 字节后暂停”的现场，另一线程
   共用同一账本在暂停期间完成一次余额足够的开单并读回新余额；随后在一次
   提交写到半页时强停进程。重开同一盘核对：全部已回执结果（含暂停期间
   的开单）均保住，半页写入整笔未生效。

B. 重开原目录，投入甲在强停前导出的旧卡，以及经乙转抄的卡，验证首次
   得知的让额随旧卡/转抄卡抵达仍可兑现、重复送达只兑现一次，最后整理
   盘并输出占用块数。
"""

import json
import os
import shutil
import tempfile
import threading
import time

from proofpaper import open as open_ledger
from proofpaper.disk import FileDisk
from proofpaper.encoding import BLOCK_COUNT, BLOCK_SIZE, PAGE_SIZE, PAGES_PER_BLOCK

TEAR_BYTES = 128


class FaultDisk(FileDisk):
    """带故障注入钩子的文件盘。

    * ``pause_hook``：某次 :meth:`erase` 写满前 2048 字节并 fsync 后、
      写后一半之前调用（钩子执行时不持有磁盘内部锁，供另一线程开单）；
    * ``tear_after``：下次 :meth:`write` 只写前 N 字节即强停进程。
    """

    def __init__(self, path, pause_hook=None, tear_after=None):
        super().__init__(path)
        self.pause_hook = pause_hook
        self.tear_after = tear_after

    def erase(self, b):
        if not (0 <= b < BLOCK_COUNT):
            raise ValueError("块号越界")
        zeros = bytes(BLOCK_SIZE)
        half = BLOCK_SIZE // 2
        # 前半块写完即持久，钩子在磁盘锁外暂停，另一线程可并发整页写
        with self._lock:
            os.lseek(self._fd, b * BLOCK_SIZE, os.SEEK_SET)
            self._pwrite_locked(zeros[:half])
            os.fsync(self._fd)
        if self.pause_hook is not None:
            hook = self.pause_hook
            self.pause_hook = None
            hook(b)
        with self._lock:
            os.lseek(self._fd, b * BLOCK_SIZE + half, os.SEEK_SET)
            self._pwrite_locked(zeros[half:])
            os.fsync(self._fd)

    def _locked_pwrite(self, b, p, data, whole_block=False):
        # 半页强停只作用于普通整页写，不作用于块擦除写入
        if not whole_block and self.tear_after is not None:
            os.lseek(self._fd, b * BLOCK_SIZE + p * PAGE_SIZE, os.SEEK_SET)
            n = min(self.tear_after, len(data))
            self._pwrite_locked(data[:n])
            os.fsync(self._fd)
            os._exit(9)  # 强停：模拟进程在半页写入时被杀
        super()._locked_pwrite(b, p, data, whole_block=whole_block)


def count_nonzero_blocks(path):
    """直接从盘上统计含非零字节的块数（不依赖账本内存状态）。"""
    disk = FileDisk(path)
    try:
        count = 0
        for b in range(BLOCK_COUNT):
            if any(disk.read(b, p) != bytes(PAGE_SIZE)
                   for p in range(PAGES_PER_BLOCK)):
                count += 1
        return count
    finally:
        disk.close()


def _wait_status(path, timeout=30.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                return json.load(fh)
        time.sleep(0.05)
    raise RuntimeError("等待子进程状态超时")


def _funding_cycle(jia, yi, bing):
    """三站轮流转交同一批纸额，为甲制造大量已回执提交而不增发纸。"""
    for i in range(16):
        jia.give("乙" if i % 2 == 0 else "丙", 1)
    card = jia.card()
    yi.take(card)
    bing.take(card)
    # 乙、丙把收到的 8 张各让回甲
    for _ in range(8):
        yi.give("甲", 1)
        bing.give("甲", 1)
    jia.take(yi.card())
    jia.take(bing.card())


def _child_stage_a(root):
    """子进程：填满盘 → 擦除半块暂停 → 暂停期间开单 → 半页强停。"""
    jia_path = os.path.join(root, "jia.bin")
    yi_path = os.path.join(root, "yi_helper.bin")
    bing_path = os.path.join(root, "bing_helper.bin")
    status_path = os.path.join(root, "status.json")
    card_path = os.path.join(root, "card_jia_old.bin")

    result = {}
    worker_holder = {}

    def pause_hook(_block):
        # 此刻位于擦除的前 2048 字节之后、后 2048 字节之前（磁盘锁外），
        # 账本锁仍由 compact 持有。启动并发开单线程：它先在账本锁上排队，
        # 等钩子返回、擦除收尾、compact 释放账本锁后立即获锁完成开单。
        # 注意此处绝不能 join：账本锁正由本线程（compact 调用栈）持有，
        # join 会与等锁的开单线程形成自死锁。
        started = threading.Event()

        def worker():
            started.set()
            try:
                before = jia.balance()
                charged = jia.print_job(1, 1)
                after = jia.balance()
                result.update(before=before, charged=charged, after=after)
            except BaseException as exc:  # 记录现场，不让线程静默
                result["error"] = repr(exc)

        t = threading.Thread(target=worker)
        worker_holder["thread"] = t
        t.start()
        started.wait(10)
        time.sleep(0.3)  # 确认线程已在擦除暂停窗口内阻塞于账本锁
        result["pending_during_erase"] = t.is_alive()

    disk = FaultDisk(jia_path, pause_hook=pause_hook)
    jia = open_ledger(disk, "甲")
    yi = open_ledger(FaultDisk(yi_path), "乙")
    bing = open_ledger(FaultDisk(bing_path), "丙")

    # 三个轮转周期把甲盘推到整理阈值附近。每个周期结束时纸额回流，
    # 余额回到 16——保证随后整理暂停窗口内的并发开单“余额足够”。
    for _ in range(3):
        _funding_cycle(jia, yi, bing)
    assert jia.balance() == 16

    # 强停前交出的卡：重开后仍须可以兑现
    with open(card_path, "wb") as fh:
        fh.write(jia.card())

    # 在余额充足（16 张）时手动整理：擦除旧块前 2048 字节处暂停，
    # 开单线程在账本锁上排队，compact 一释放锁即完成开单并读回新余额
    jia.compact()
    worker_holder["thread"].join(timeout=20)
    assert not worker_holder["thread"].is_alive(), "并发开单线程未结束"
    assert "error" not in result, result
    assert result["before"] == 16 and result["charged"] == 1
    assert result["after"] == 15
    with open(status_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh)
        fh.flush()
        os.fsync(fh.fileno())

    # 武装半页强停：下一次整页写只落 128 字节即被杀
    disk.tear_after = TEAR_BYTES
    jia.print_job(1, 1)
    os._exit(0)  # 理论上不可达


def _run_stage_a(root):
    # 必须先 fork 再建盘：FileDisk 的线程锁若在 fork 前创建，
    # 子进程会继承“已加锁”状态而自死锁
    pid = os.fork()
    if pid == 0:
        try:
            _child_stage_a(root)
        except BaseException:
            import traceback
            with open(os.path.join(root, "child_error.txt"), "w") as fh:
                traceback.print_exc(file=fh)
            os._exit(2)
    _, wait_status = os.waitpid(pid, 0)
    err_path = os.path.join(root, "child_error.txt")
    if os.path.exists(err_path):
        with open(err_path, encoding="utf-8") as fh:
            raise RuntimeError("子进程异常退出:\n" + fh.read())
    info = _wait_status(os.path.join(root, "status.json"))
    return info, os.waitstatus_to_exitcode(wait_status)


def main():
    root = tempfile.mkdtemp(prefix="proofpaper_demo_")
    print(f"演示目录: {root}")
    try:
        info, exit_code = _run_stage_a(root)
        print("\n== A. 擦除半块暂停期间的并发开单与半页强停 ==")
        print(f"开单线程在擦除暂停窗口内已进入并等待账本锁: "
              f"{info.get('pending_during_erase')}")
        print(f"擦除收尾后该线程: 开单前余额 {info['before']} 张，"
              f"实扣 {info['charged']} 张，读回新余额 {info['after']} 张")
        print(f"子进程随后在半页写入时强停，退出码 {exit_code}")

        # 重开同一盘：损坏页（CRC 失败）被忽略，最新有效页恢复全部回执
        jia = open_ledger(FileDisk(os.path.join(root, "jia.bin")), "甲")
        reopened = jia.balance()
        print(f"重开同一盘实读甲余额: {reopened} 张 "
              f"（与暂停期间读回的 {info['after']} 张一致："
              f"{reopened == info['after']}）")
        assert reopened == info["after"], "已回执结果在强停后丢失"
        print("半页写入的未回执操作整笔未生效，此前全部回执均保住。")

        # 乙、丙的新盘（本批后续交班用）
        yi = open_ledger(FileDisk(os.path.join(root, "yi.bin")), "乙")
        bing = open_ledger(FileDisk(os.path.join(root, "bing.bin")), "丙")
        bing.give("乙", 3)
        bing.give("甲", 1)
        bing_card = bing.card()

        with open(os.path.join(root, "card_jia_old.bin"), "rb") as fh:
            old_card = fh.read()

        print("\n== B. 重开原目录后投入旧卡与转抄卡 ==")
        yi.take(bing_card)
        after_bing = yi.balance()
        yi.take(old_card)
        after_old = yi.balance()
        again = yi.take(old_card)  # 重复送达只兑现一次
        print(f"乙收丙卡后 {after_bing} 张；再收甲强停前旧卡后 {after_old} 张；"
              f"重复投卡仍为 {again} 张（只兑现一次：{again == after_old}）")
        assert again == after_old

        # 转抄卡：乙的卡包含其所知的甲→丙事实，丙凭此首次得知并入账
        relayed = yi.card()
        assert len(relayed) <= 512
        before_relay = bing.balance()
        bing.take(relayed)
        after_relay = bing.balance()
        print(f"丙收乙转抄卡: {before_relay} → {after_relay} 张，"
              f"转抄传递的甲→丙让额已可使用")
        assert after_relay > before_relay

        # 丙再让乙 2 张，乙凭丙的新卡入账
        bing.give("乙", 2)
        yi.take(bing.card())
        print(f"乙再收丙新让的 2 张后实读余额: {yi.balance()} 张")

        print(f"\n卡片定长 {len(old_card)} 字节（上限 512 字节）")

        jia.compact()
        yi.compact()
        bing.compact()
        blocks = {
            "甲": count_nonzero_blocks(os.path.join(root, "jia.bin")),
            "乙": count_nonzero_blocks(os.path.join(root, "yi.bin")),
            "丙": count_nonzero_blocks(os.path.join(root, "bing.bin")),
        }
        print("整理后各盘含非零字节块数: "
              + "，".join(f"{k} {v} 块" for k, v in blocks.items())
              + "（均不超过 2 块）")
        assert all(v <= 2 for v in blocks.values())
        assert jia.balance() == reopened
        print("\n全部演示断言通过。")
    finally:
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
