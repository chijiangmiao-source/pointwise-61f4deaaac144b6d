"""proofpaper 的单元测试：业务规则、卡片转抄、崩溃恢复、空间整理。

运行：python3 -B -m unittest discover -s tests
"""

import os
import struct
import tempfile
import threading
import unittest
import zlib

from proofpaper import MAX_OPERATIONS, Short, open as open_ledger
from proofpaper.disk import FileDisk
from proofpaper.encoding import (
    BLOCK_COUNT,
    BLOCK_SIZE,
    CARD_SIZE,
    PAGE_SIZE,
    TOTAL_PAGES,
    decode_card,
    decode_page,
    encode_card,
)
from proofpaper_demo import FaultDisk


def _path(root, name):
    return os.path.join(root, f"{name}.bin")


class LedgerTestBase(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.jia = open_ledger(FileDisk(_path(self.root, "j")), "甲")
        self.yi = open_ledger(FileDisk(_path(self.root, "y")), "乙")
        self.bing = open_ledger(FileDisk(_path(self.root, "b")), "丙")

    def tearDown(self):
        for b in (self.jia, self.yi, self.bing):
            b.close()


class TestBasicRules(LedgerTestBase):
    def test_initial_balance(self):
        self.assertEqual(self.jia.balance(), 16)
        self.assertEqual(self.yi.balance(), 16)
        self.assertEqual(self.bing.balance(), 16)

    def test_print_job_up_layout(self):
        # up=1：每页 1 张
        self.assertEqual(self.jia.print_job(5, 1), 5)
        self.assertEqual(self.jia.balance(), 11)
        # up=2：3 页需 2 张，尾张未排满也扣
        self.assertEqual(self.yi.print_job(3, 2), 2)
        self.assertEqual(self.yi.balance(), 14)
        # up=4：正好排满
        self.assertEqual(self.bing.print_job(8, 4), 2)
        self.assertEqual(self.bing.balance(), 14)
        # up=4：5 页需 2 张（尾张只 1 页也扣整张）
        book = open_ledger(FileDisk(_path(self.root, "x1")), "甲")
        self.assertEqual(book.print_job(5, 4), 2)
        self.assertEqual(book.balance(), 14)
        book.close()

    def test_print_job_invalid_args(self):
        for bad in (0, -1, 1.0, "2", True, None):
            with self.assertRaises(ValueError):
                self.jia.print_job(bad, 1)
        for bad in (0, -1, 3, 8, 1.0, "4", False):
            with self.assertRaises(ValueError):
                self.jia.print_job(1, bad)

    def test_print_job_short_keeps_state(self):
        book = open_ledger(FileDisk(_path(self.root, "x2")), "甲")
        before = book.balance()
        with self.assertRaises(Short):
            book.print_job(100, 1)  # 需要 100 张，余额仅 16
        self.assertEqual(book.balance(), before)
        book.close()

    def test_give_basic_and_short(self):
        self.assertEqual(self.jia.give("乙", 8), 8)
        self.assertEqual(self.jia.balance(), 8)
        with self.assertRaises(Short):
            self.jia.give("乙", 9)
        self.assertEqual(self.jia.balance(), 8)  # 失败保留原账

    def test_give_invalid_args(self):
        for bad in (0, -3, 1.5, "1", True):
            with self.assertRaises(ValueError):
                self.jia.give("乙", bad)
        for bad in ("丁", "", 1, None, "甲"):
            with self.assertRaises(ValueError):
                self.jia.give(bad, 1)

    def test_cannot_give_to_self(self):
        with self.assertRaises(ValueError):
            self.jia.give("甲", 1)

    def test_failure_preserves_account(self):
        self.jia.give("乙", 5)
        bal = self.jia.balance()
        with self.assertRaises(Short):
            self.jia.give("乙", 999)
        with self.assertRaises(ValueError):
            self.jia.print_job(-1, 1)
        self.assertEqual(self.jia.balance(), bal)


class TestCardFlow(LedgerTestBase):
    def test_give_then_take_credits_receiver(self):
        self.jia.give("乙", 8)
        self.assertEqual(self.yi.take(self.jia.card()), 24)
        self.assertEqual(self.yi.balance(), 24)

    def test_duplicate_card_credits_once(self):
        self.jia.give("乙", 8)
        card = self.jia.card()
        self.yi.take(card)
        self.assertEqual(self.yi.take(card), 24)  # 重复送达只兑现一次
        self.assertEqual(self.yi.balance(), 24)

    def test_old_card_after_newer_facts(self):
        self.jia.give("乙", 3)
        old = self.jia.card()
        self.jia.give("乙", 2)
        # 乙先收新卡再收旧卡：旧卡落后部分被跳过，不报错、不重复入账
        self.yi.take(self.jia.card())
        self.assertEqual(self.yi.balance(), 21)
        self.yi.take(old)
        self.assertEqual(self.yi.balance(), 21)

    def test_relay_card(self):
        # 甲让丙，卡先到乙，乙转抄进自己的卡；丙凭转抄卡首次得知并入账
        self.jia.give("丙", 5)
        self.yi.take(self.jia.card())  # 收站不是乙，不入乙余额
        self.assertEqual(self.yi.balance(), 16)
        relayed = self.yi.card()
        self.bing.take(relayed)
        self.assertEqual(self.bing.balance(), 21)
        # 转抄来的额度可以再转让
        self.bing.give("乙", 4)
        self.yi.take(self.bing.card())
        self.assertEqual(self.yi.balance(), 20)

    def test_returned_credit_reusable(self):
        self.jia.give("乙", 10)
        self.yi.take(self.jia.card())
        self.yi.give("甲", 10)
        self.jia.take(self.yi.card())
        self.assertEqual(self.jia.balance(), 16)  # 转回本站的额度可再用
        self.assertEqual(self.jia.print_job(16, 1), 16)
        self.assertEqual(self.jia.balance(), 0)

    def test_card_is_bytes_within_limit(self):
        self.jia.give("乙", 2)
        card = self.jia.card()
        self.assertIsInstance(card, bytes)
        self.assertEqual(len(card), CARD_SIZE)
        self.assertLessEqual(len(card), 512)

    def test_card_roundtrip_station(self):
        self.jia.give("丙", 7)
        sender, channels = decode_card(self.jia.card())
        self.assertEqual(sender, "甲")

    def test_take_invalid_card(self):
        for bad in (b"", b"x" * CARD_SIZE, bytes(CARD_SIZE), 123, None):
            with self.assertRaises(ValueError):
                self.yi.take(bad)

    def test_three_station_story_from_prompt(self):
        # 甲让乙 8；乙印 21 页四拼（21 页需 6 张）后又发生丙让乙 2
        self.jia.give("乙", 8)
        self.yi.take(self.jia.card())
        self.assertEqual(self.yi.balance(), 24)
        self.assertEqual(self.yi.print_job(21, 4), 6)
        self.assertEqual(self.yi.balance(), 18)  # 印完剩 18
        self.bing.give("乙", 2)
        self.yi.take(self.bing.card())
        self.assertEqual(self.yi.balance(), 20)  # 接班读到 20

    def test_conservation_under_rotation(self):
        def cycle():
            for i in range(16):
                self.jia.give("乙" if i % 2 == 0 else "丙", 1)
            card = self.jia.card()
            self.yi.take(card)
            self.bing.take(card)
            for _ in range(8):
                self.yi.give("甲", 1)
                self.bing.give("甲", 1)
            self.jia.take(self.yi.card())
            self.jia.take(self.bing.card())

        for _ in range(6):
            cycle()
        self.assertEqual(self.jia.balance(), 16)
        self.assertEqual(self.yi.balance(), 16)
        self.assertEqual(self.bing.balance(), 16)


class TestPersistenceAndCrash(unittest.TestCase):
    def test_reopen_preserves_state(self):
        root = tempfile.mkdtemp()
        path = _path(root, "j")
        book = open_ledger(FileDisk(path), "甲")
        book.give("乙", 9)
        book.print_job(2, 2)
        book.close()
        again = open_ledger(FileDisk(path), "甲")
        self.assertEqual(again.balance(), 16 - 9 - 1)
        again.close()

    def test_station_mismatch_rejected(self):
        root = tempfile.mkdtemp()
        path = _path(root, "j")
        open_ledger(FileDisk(path), "甲").close()
        with self.assertRaises(ValueError):
            open_ledger(FileDisk(path), "乙")

    def test_torn_page_ignored_on_reopen(self):
        root = tempfile.mkdtemp()
        path = _path(root, "j")
        book = open_ledger(FileDisk(path), "甲")
        for _ in range(3):
            book.give("乙", 1)
        good_balance = book.balance()
        book.close()
        # 手工把最新一页的后半截破坏：CRC 失效，应被忽略，上一页生效
        with open(path, "r+b") as fh:
            fh.seek(PAGE_SIZE)  # 第二个状态页起点
            fh.write(b"\xff" * 100)
            fh.flush()
            os.fsync(fh.fileno())
        reopened = open_ledger(FileDisk(path), "甲")
        # 最新提交（第三笔）丢失，但前两笔完整保留——未回执可整笔未生效
        self.assertIn(reopened.balance(), (good_balance, good_balance + 1))
        reopened.close()

    def test_half_page_tear_is_atomic(self):
        # 用故障盘在一次提交写到半页时强停，重开后该笔整笔未生效、
        # 此前已回执的提交完整保留。
        root = tempfile.mkdtemp()
        path = _path(root, "j")
        pid = os.fork()
        if pid == 0:
            try:
                disk = FaultDisk(path)
                book = open_ledger(disk, "甲")
                # 两笔成功提交并回执：余额 16 -> 14
                book.print_job(1, 1)
                book.print_job(1, 1)
                # 武装半页强停：下一次整页写只落 128 字节即杀进程
                disk.tear_after = 128
                book.print_job(1, 1)  # 该笔写到半页即 os._exit(9)
            finally:
                os._exit(0)
        _, wait_status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(wait_status), 9)
        # 半页提交 CRC 失效被忽略，最后一笔整笔未生效，前两笔完整保留
        reopened = open_ledger(FileDisk(path), "甲")
        self.assertEqual(reopened.balance(), 14)
        # 重开后可正常续账并成功提交
        self.assertEqual(reopened.print_job(2, 2), 1)
        self.assertEqual(reopened.balance(), 13)
        reopened.close()

    def test_card_survives_crash(self):
        root = tempfile.mkdtemp()
        jpath = _path(root, "j")
        book = open_ledger(FileDisk(jpath), "甲")
        book.give("乙", 5)
        card = book.card()  # 强停前已交出的卡
        book.close()
        yi = open_ledger(FileDisk(_path(root, "y")), "乙")
        self.assertEqual(yi.take(card), 21)  # 旧卡仍可兑现
        yi.close()

    def test_crash_mid_erase_recovers(self):
        # 快照已落盘、块擦除只完成前 2048 字节时强停：重开后快照生效，
        # 半擦块里的损坏页被忽略，账本可继续工作并再次整理。
        from proofpaper.encoding import BLOCK_SIZE

        class EraseCrashDisk(FaultDisk):
            def erase(self, b):
                zeros = bytes(BLOCK_SIZE)
                with self._lock:
                    os.lseek(self._fd, b * BLOCK_SIZE, os.SEEK_SET)
                    self._pwrite_locked(zeros[: BLOCK_SIZE // 2])
                    os.fsync(self._fd)
                os._exit(9)

        root = tempfile.mkdtemp()
        jpath = _path(root, "j")
        pid = os.fork()
        if pid == 0:
            try:
                jia = open_ledger(EraseCrashDisk(jpath), "甲")
                yi = open_ledger(EraseCrashDisk(_path(root, "y")), "乙")
                bing = open_ledger(EraseCrashDisk(_path(root, "b")), "丙")

                def cycle():
                    for i in range(16):
                        jia.give("乙" if i % 2 == 0 else "丙", 1)
                    card = jia.card()
                    yi.take(card)
                    bing.take(card)
                    for _ in range(8):
                        yi.give("甲", 1)
                        bing.give("甲", 1)
                    jia.take(yi.card())
                    jia.take(bing.card())

                for _ in range(3):
                    cycle()
                jia.print_job(3, 1)  # 已回执：余额 16 -> 13
                jia.compact()        # 擦到一半强停
            finally:
                os._exit(0)
        _, wait_status = os.waitpid(pid, 0)
        self.assertEqual(os.waitstatus_to_exitcode(wait_status), 9)

        reopened = open_ledger(FileDisk(jpath), "甲")
        self.assertEqual(reopened.balance(), 13)
        for _ in range(5):
            reopened.print_job(1, 1)
        self.assertEqual(reopened.balance(), 8)
        reopened.compact()  # 半擦块被重新纳入管理后可再次整理
        self.assertEqual(reopened.balance(), 8)
        reopened.close()


class TestSpaceAndCompact(unittest.TestCase):
    def _nonzero_blocks(self, path):
        disk = FileDisk(path)
        try:
            n = 0
            for b in range(BLOCK_COUNT):
                if any(disk.read(b, p) != bytes(PAGE_SIZE)
                       for p in range(8)):
                    n += 1
            return n
        finally:
            disk.close()

    def test_compact_leaves_at_most_two_blocks(self):
        root = tempfile.mkdtemp()
        jpath = _path(root, "j")
        jia = open_ledger(FileDisk(jpath), "甲")
        yi = open_ledger(FileDisk(_path(root, "y")), "乙")
        bing = open_ledger(FileDisk(_path(root, "b")), "丙")

        def cycle():
            for i in range(16):
                jia.give("乙" if i % 2 == 0 else "丙", 1)
            card = jia.card()
            yi.take(card)
            bing.take(card)
            for _ in range(8):
                yi.give("甲", 1)
                bing.give("甲", 1)
            jia.take(yi.card())
            jia.take(bing.card())

        for _ in range(5):
            cycle()
        jia.compact()
        self.assertLessEqual(self._nonzero_blocks(jpath), 2)
        self.assertEqual(jia.balance(), 16)
        # 整理后仍能持续开单
        for _ in range(10):
            jia.print_job(1, 1)
        self.assertEqual(jia.balance(), 6)

    def test_long_run_does_not_exhaust_pages(self):
        root = tempfile.mkdtemp()
        jia = open_ledger(FileDisk(_path(root, "j")), "甲")
        yi = open_ledger(FileDisk(_path(root, "y")), "乙")
        # 大量 give/take 回流，自动整理必须保证始终有全零页
        for rnd in range(40):
            for _ in range(8):
                jia.give("乙", 1)
            yi.take(jia.card())
            for _ in range(8):
                yi.give("甲", 1)
            jia.take(yi.card())
        self.assertEqual(jia.balance(), 16)
        self.assertGreater(jia._free_count_locked(), 0)

    def test_disk_write_only_to_zero_page(self):
        root = tempfile.mkdtemp()
        disk = FileDisk(_path(root, "j"))
        marker = b"\xaa" + bytes(PAGE_SIZE - 1)
        disk.write(0, 0, marker)  # 全零页可写
        with self.assertRaises(ValueError):
            disk.write(0, 0, marker)  # 非零页拒写
        disk.erase(0)
        disk.write(0, 0, marker)  # 擦后又可写
        disk.close()

    def test_disk_bounds(self):
        root = tempfile.mkdtemp()
        disk = FileDisk(_path(root, "j"))
        with self.assertRaises(ValueError):
            disk.read(8, 0)
        with self.assertRaises(ValueError):
            disk.read(0, 8)
        with self.assertRaises(ValueError):
            disk.erase(8)
        disk.close()


class TestConcurrency(unittest.TestCase):
    def test_concurrent_jobs_serialized(self):
        root = tempfile.mkdtemp()
        book = open_ledger(FileDisk(_path(root, "j")), "甲")
        errors = []

        def worker():
            try:
                for _ in range(8):
                    book.print_job(1, 1)
            except Short as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        # 16 张正好被两个线程各 8 次扣完，不应出现 Short
        self.assertEqual(errors, [])
        self.assertEqual(book.balance(), 0)

    def test_balance_consistent_under_contention(self):
        root = tempfile.mkdtemp()
        book = open_ledger(FileDisk(_path(root, "j")), "甲")
        stop = threading.Event()
        seen = []

        def reader():
            while not stop.is_set():
                seen.append(book.balance())

        t = threading.Thread(target=reader)
        t.start()
        for _ in range(16):
            book.print_job(1, 1)
        stop.set()
        t.join()
        self.assertTrue(all(0 <= v <= 16 for v in seen))
        self.assertEqual(book.balance(), 0)

    def test_concurrent_take_credits_once(self):
        root = tempfile.mkdtemp()
        yi = open_ledger(FileDisk(_path(root, "y")), "乙")
        jia = open_ledger(FileDisk(_path(root, "j")), "甲")
        bing = open_ledger(FileDisk(_path(root, "b")), "丙")
        jia.give("乙", 4)
        bing.give("乙", 5)
        cj, cb = jia.card(), bing.card()
        errors = []

        def feed(card):
            try:
                for _ in range(50):  # 同卡反复投，重复部分只兑现一次
                    yi.take(card)
            except BaseException as exc:  # 并发下也不应出现矛盾错误
                errors.append(exc)

        threads = [threading.Thread(target=feed, args=(c,))
                   for c in (cj, cb)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(yi.balance(), 25)  # 16 + 4 + 5
        yi.close()
        again = open_ledger(FileDisk(_path(root, "y")), "乙")
        self.assertEqual(again.balance(), 25)
        again.close()

    def test_print_job_during_erase_pause(self):
        # 擦除前 2048 字节后暂停，另一线程在放行前发起、放行后完成开单
        root = tempfile.mkdtemp()
        path = _path(root, "j")
        holder = {}

        def hook(_block):
            def worker():
                try:
                    holder["before"] = jia.balance()
                    holder["charged"] = jia.print_job(1, 1)
                    holder["after"] = jia.balance()
                except BaseException as exc:
                    holder["error"] = repr(exc)

            t = threading.Thread(target=worker)
            holder["thread"] = t
            t.start()
            import time
            time.sleep(0.2)
            holder["pending"] = t.is_alive()

        disk = FaultDisk(path, pause_hook=hook)
        jia = open_ledger(disk, "甲")
        yi = open_ledger(FaultDisk(_path(root, "y")), "乙")
        bing = open_ledger(FaultDisk(_path(root, "b")), "丙")

        def cycle():
            for i in range(16):
                jia.give("乙" if i % 2 == 0 else "丙", 1)
            card = jia.card()
            yi.take(card)
            bing.take(card)
            for _ in range(8):
                yi.give("甲", 1)
                bing.give("甲", 1)
            jia.take(yi.card())
            jia.take(bing.card())

        for _ in range(3):
            cycle()
        self.assertEqual(jia.balance(), 16)
        jia.compact()
        holder["thread"].join(10)
        self.assertNotIn("error", holder)
        self.assertTrue(holder["pending"])  # 放行前确实在等待
        self.assertEqual(holder["before"], 16)
        self.assertEqual(holder["charged"], 1)
        self.assertEqual(holder["after"], 15)


class TestPageFormat(unittest.TestCase):
    def test_page_is_exactly_512_with_crc(self):
        from proofpaper.encoding import encode_page
        page = encode_page(1, "乙", 7, 3, [(0, 0)] * 6)
        self.assertEqual(len(page), PAGE_SIZE)
        (crc,) = struct.unpack_from("<I", page, PAGE_SIZE - 4)
        self.assertEqual(crc, zlib.crc32(page[:PAGE_SIZE - 4]))

    def test_zero_page_decodes_to_none(self):
        self.assertIsNone(decode_page(bytes(PAGE_SIZE)))


if __name__ == "__main__":
    unittest.main()
