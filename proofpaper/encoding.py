"""状态页与卡片的定长二进制编解码。

磁盘状态页（恰好 512 字节）布局::

    偏移 0   magic "PPPG"            4 字节
    偏移 4   版本号 uint8            1 字节
    偏移 5   站号 uint8（1=甲 2=乙 3=丙）
    偏移 6   保留                   2 字节
    偏移 8   LSN uint64             8 字节
    偏移 16  余额 uint32            4 字节
    偏移 20  成功操作计数 uint32    4 字节
    偏移 24  六个通道各 (seq,total) 6×8=48 字节
    偏移 72..507 保留零
    偏移 508 CRC32（覆盖前 508 字节）4 字节

卡片布局（60 字节，远小于 512 字节上限）::

    偏移 0   magic "PPC1"            4 字节
    偏移 4   版本号 uint8            1 字节
    偏移 5   发卡站号 uint8
    偏移 6   保留                   2 字节
    偏移 8   六个通道各 (seq,total) 48 字节
    偏移 56  CRC32                  4 字节

通道按固定顺序排列（排除自发自收）：
(甲,乙) (甲,丙) (乙,甲) (乙,丙) (丙,甲) (丙,乙)。
每个通道只保存该让额流的“已发生笔数 seq”和“累计张数 total”，
因此重复送达的旧卡只会被比较序号，不会重复兑现。
"""

import struct
import zlib

PAGE_SIZE = 512
PAGES_PER_BLOCK = 8
BLOCK_COUNT = 8
TOTAL_PAGES = PAGES_PER_BLOCK * BLOCK_COUNT
BLOCK_SIZE = PAGE_SIZE * PAGES_PER_BLOCK

PAGE_MAGIC = b"PPPG"
CARD_MAGIC = b"PPC1"
VERSION = 1

STATIONS = ("甲", "乙", "丙")
STATION_ID = {name: i + 1 for i, name in enumerate(STATIONS)}
ID_STATION = {i + 1: name for i, name in enumerate(STATIONS)}

#: 全零盘的起账纸额。
INITIAL_BALANCE = 16
#: 每站一批最多成功开单与让额合计次数。
MAX_OPERATIONS = 1_000_000
#: 卡片最大字节数。
MAX_CARD_BYTES = 512

#: 六个有序通道（让出站, 接收站），自发自收不是合法通道。
CHANNELS = [(f, t) for f in STATIONS for t in STATIONS if f != t]
CHANNEL_INDEX = {(f, t): i for i, (f, t) in enumerate(CHANNELS)}
CHANNEL_COUNT = len(CHANNELS)

_PAGE_HEAD = struct.Struct("<4sBBHQII")
_ENTRY = struct.Struct("<II")
_CRC = struct.Struct("<I")
_CARD_HEAD = struct.Struct("<4sBBH")
assert _PAGE_HEAD.size == 24
assert _CARD_HEAD.size == 8
PAGE_CRC_OFFSET = PAGE_SIZE - 4
CARD_SIZE = _CARD_HEAD.size + CHANNEL_COUNT * _ENTRY.size + 4


def encode_page(lsn, station_name, balance, op_count, channels):
    """把账本状态编码为恰好 512 字节的一页。"""
    page = bytearray(PAGE_SIZE)
    _PAGE_HEAD.pack_into(
        page, 0, PAGE_MAGIC, VERSION, STATION_ID[station_name], 0,
        lsn, balance, op_count,
    )
    off = _PAGE_HEAD.size
    for seq, total in channels:
        _ENTRY.pack_into(page, off, seq, total)
        off += _ENTRY.size
    _CRC.pack_into(page, PAGE_CRC_OFFSET,
                   zlib.crc32(bytes(page[:PAGE_CRC_OFFSET])))
    return bytes(page)


def decode_page(data):
    """解码一页；全零页返回 None，损坏页（含半页写入）抛 ValueError。"""
    if len(data) != PAGE_SIZE:
        raise ValueError("页长度不是 512 字节")
    if data == bytes(PAGE_SIZE):
        return None
    (crc,) = _CRC.unpack_from(data, PAGE_CRC_OFFSET)
    if zlib.crc32(data[:PAGE_CRC_OFFSET]) != crc:
        raise ValueError("页校验和失败（半页写入或损坏）")
    magic, version, sid, _reserved, lsn, balance, op_count = \
        _PAGE_HEAD.unpack_from(data, 0)
    if magic != PAGE_MAGIC or version != VERSION or sid not in ID_STATION:
        raise ValueError("无法识别的页头")
    channels = []
    off = _PAGE_HEAD.size
    for _ in range(CHANNEL_COUNT):
        channels.append(_ENTRY.unpack_from(data, off))
        off += _ENTRY.size
    return {
        "lsn": lsn,
        "station": ID_STATION[sid],
        "balance": balance,
        "op_count": op_count,
        "channels": tuple(channels),
    }


def encode_card(station_name, channels):
    """把本站所知的全部交班事实导出为定长 bytes 卡片。"""
    card = bytearray(CARD_SIZE)
    _CARD_HEAD.pack_into(card, 0, CARD_MAGIC, VERSION,
                         STATION_ID[station_name], 0)
    off = _CARD_HEAD.size
    for seq, total in channels:
        _ENTRY.pack_into(card, off, seq, total)
        off += _ENTRY.size
    _CRC.pack_into(card, CARD_SIZE - 4, zlib.crc32(bytes(card[:-4])))
    return bytes(card)


def decode_card(data):
    """解码卡片；任何非法内容抛 ValueError，返回 (发卡站名, 六通道元组)。"""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("卡片必须是 bytes")
    if len(data) != CARD_SIZE:
        raise ValueError("卡片长度非法")
    (crc,) = _CRC.unpack_from(data, CARD_SIZE - 4)
    if zlib.crc32(bytes(data[:-4])) != crc:
        raise ValueError("卡片校验和失败")
    magic, version, sid, _reserved = _CARD_HEAD.unpack_from(data, 0)
    if magic != CARD_MAGIC or version != VERSION or sid not in ID_STATION:
        raise ValueError("无法识别的卡片头")
    channels = []
    off = _CARD_HEAD.size
    for _ in range(CHANNEL_COUNT):
        channels.append(_ENTRY.unpack_from(data, off))
        off += _ENTRY.size
    return ID_STATION[sid], tuple(channels)
