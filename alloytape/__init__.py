"""alloytape —— AT01 合金留样带库。

成品格式（公开）
================

一条带（tape）为字节序列，单遍解析：

* 标识：4 字节 ASCII ``AT01``。
* 数量：u8 甲路记录数、u8 乙路记录数，各 1–72。
* 记录：先甲后乙，共 甲数+乙数 条。每条以 u8 标签开头：

  - 标签 ``0``：后接 4096 字节原块。全卷原块按出现顺序从零编号，
    总数不得超过 72 个。
  - 标签 ``1``：后接 u8 引用号，即零起的全卷前序原块记录号，
    必须严格小于已收原块数（只允许引用前序原块）。

* 尾部：小端 u32 CRC32（zlib 多项式），覆盖前文全部字节。

标识、数量、标签、引用、CRC 错误，或截断、尾随垃圾，均判伪：
:func:`pack` 返回 ``False`` 且器件无可读路。

卡
==

模拟闪存卡 81 个 4KiB 页，出厂全 ``FF``。页 0–79 为数据区，
每 8 页一个擦除组（组号 0–9）；页 80 为可覆盖暂存页。
数据页仅擦净（全 FF）才可写；``erase(g)`` 将整组复位为 FF。

存放布局：第 k 号原块存于第 k 页（k ≤ 71），目录（各路记录到原块号的
映射）仅留在堆中。撤路时按组暂存存续原块、擦组、写回，因此每次擦组
前后存续路均可凭卡冷读；撤路完成后，数据区每个存续原块只留一份，
其余页全 FF。
"""

from __future__ import annotations

import zlib

__version__ = "1.0.0"

__all__ = [
    "Card",
    "CardError",
    "Device",
    "pack",
    "read",
    "drop",
    "MAGIC",
    "PAGE_SIZE",
    "N_PAGES",
    "DATA_PAGES",
    "GROUP_PAGES",
    "N_GROUPS",
    "SCRATCH_PAGE",
    "MAX_RAW",
    "MAX_RECORDS",
    "CRC_SIZE",
]

# ---- 带格式常量 ----
MAGIC = b"AT01"          # 标识
MAX_RECORDS = 72         # 每路记录数上限（1..72）
MAX_RAW = 72             # 全卷原块总数上限
CRC_SIZE = 4             # 尾部小端 u32 CRC32

# ---- 卡常量 ----
PAGE_SIZE = 4096         # 页大小（4KiB）
N_PAGES = 81             # 总页数
DATA_PAGES = 80          # 数据区页数（0..79）
GROUP_PAGES = 8          # 每组页数
N_GROUPS = DATA_PAGES // GROUP_PAGES  # 擦除组数（0..9）
SCRATCH_PAGE = 80        # 可覆盖暂存页

_BLANK = b"\xff" * PAGE_SIZE


class CardError(Exception):
    """卡操作错误（越界、长度不符、未擦即写等）。"""


class Card:
    """81 页 4KiB 模拟闪存卡，初始全 FF。

    * ``read(i)``：整页读出，返回 4096 字节。
    * ``write(i, b)``：整页写入；数据页（0–79）仅擦净才可写，
      页 80 可随时覆盖写。
    * ``erase(g)``：将第 g 组（页 8g..8g+7）擦回全 FF。
    """

    __slots__ = ("_pages",)

    def __init__(self):
        self._pages = [bytearray(_BLANK) for _ in range(N_PAGES)]

    @staticmethod
    def _check_page(i):
        if not isinstance(i, int) or not 0 <= i < N_PAGES:
            raise CardError(f"页号越界: {i!r}")

    def read(self, i):
        """整页读出第 i 页，返回 4096 字节。"""
        self._check_page(i)
        return bytes(self._pages[i])

    def write(self, i, b):
        """整页写入。数据页未擦净（非全 FF）时拒绝。"""
        self._check_page(i)
        if len(b) != PAGE_SIZE:
            raise CardError("写入必须恰好一整页（4096 字节）")
        if i != SCRATCH_PAGE and self._pages[i] != _BLANK:
            raise CardError(f"页 {i} 未擦净，不可写")
        self._pages[i][:] = b

    def erase(self, g):
        """擦除第 g 组（页 8g..8g+7）至全 FF，组号从 0 起。"""
        if not isinstance(g, int) or not 0 <= g < N_GROUPS:
            raise CardError(f"组号越界: {g!r}")
        for p in range(g * GROUP_PAGES, (g + 1) * GROUP_PAGES):
            self._pages[p][:] = _BLANK


class _BadTape(Exception):
    """带格式错误（内部使用，pack 捕获后返 False）。"""


class Device:
    """留样器件：持有一张卡与堆内目录。

    ``attach(card)`` 换卡；同进程换空卡后即可用 :func:`pack` 续收。
    换卡后旧目录失效，器件回到无可读路状态。
    """

    __slots__ = ("card", "_lanes")

    def __init__(self, card=None):
        self.card = card
        self._lanes = None  # None -> 无可读路；否则 {0: [...], 1: [...]}

    def attach(self, card):
        """换卡（空卡可续收）。换卡后旧目录失效。"""
        self.card = card
        self._lanes = None
        return self

    # 与模块级函数等价的便捷方法
    def pack(self, chunks):
        return pack(self, chunks)

    def read(self, lane, i):
        return read(self, lane, i)

    def drop(self, lane, probe=None):
        return drop(self, lane, probe=probe)


def pack(d, chunks):
    """单遍收件：``chunks`` 为 ≤4KiB 的 bytes 片可迭代对象。

    验真（标识、数量、标签、引用、CRC、无截断无尾随）通过则写入卡
    并返回 ``True``；任何错误或卡写失败均返回 ``False``，且器件
    无可读路。
    """
    d._lanes = None
    card = d.card
    if card is None:
        return False
    try:
        lanes = _consume(card, chunks)
    except Exception:
        return False
    d._lanes = lanes
    return True


def _consume(card, chunks):
    """解析状态机：0 标识, 1 数量, 2 标签, 3 原块, 4 引用, 5 尾 CRC。"""
    buf = bytearray()
    crc = 0
    state = 0
    n_a = n_b = total = rec_no = raw_count = 0
    lanes = ([], [])
    for chunk in chunks:
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise _BadTape("片必须是 bytes 类型")
        if len(chunk) > PAGE_SIZE:
            raise _BadTape("片超过 4KiB")
        buf += chunk
        while True:
            if state == 0:  # 标识
                if len(buf) < 4:
                    break
                if buf[:4] != MAGIC:
                    raise _BadTape("标识错误")
                crc = zlib.crc32(buf[:4], crc)
                del buf[:4]
                state = 1
            elif state == 1:  # 数量
                if len(buf) < 2:
                    break
                n_a, n_b = buf[0], buf[1]
                if not (1 <= n_a <= MAX_RECORDS and 1 <= n_b <= MAX_RECORDS):
                    raise _BadTape("数量越界")
                crc = zlib.crc32(buf[:2], crc)
                del buf[:2]
                total = n_a + n_b
                state = 2
            elif state == 2:  # 标签
                if not buf:
                    break
                tag = buf[0]
                if tag not in (0, 1):
                    raise _BadTape("标签错误")
                crc = zlib.crc32(buf[:1], crc)
                del buf[:1]
                state = 3 if tag == 0 else 4
            elif state == 3:  # 原块
                if len(buf) < PAGE_SIZE:
                    break
                if raw_count >= MAX_RAW:
                    raise _BadTape("原块超过 72 个")
                data = bytes(buf[:PAGE_SIZE])
                crc = zlib.crc32(data, crc)
                card.write(raw_count, data)  # 第 k 号原块 -> 第 k 页
                lanes[0 if rec_no < n_a else 1].append(raw_count)
                raw_count += 1
                rec_no += 1
                del buf[:PAGE_SIZE]
                state = 2 if rec_no < total else 5
            elif state == 4:  # 引用
                if not buf:
                    break
                ref = buf[0]
                if ref >= raw_count:
                    raise _BadTape("引用非前序原块")
                crc = zlib.crc32(buf[:1], crc)
                del buf[:1]
                lanes[0 if rec_no < n_a else 1].append(ref)
                rec_no += 1
                state = 2 if rec_no < total else 5
            else:  # state == 5，尾 CRC
                if len(buf) > CRC_SIZE:
                    raise _BadTape("尾随垃圾")
                break
    if state != 5 or len(buf) != CRC_SIZE:
        raise _BadTape("截断")
    if int.from_bytes(buf, "little") != crc:
        raise _BadTape("CRC 错误")
    return {0: lanes[0], 1: lanes[1]}


def read(d, lane, i):
    """凭卡冷读：路 甲=0 乙=1，i 从零起。无路或越界返 None。"""
    lanes = d._lanes
    if not lanes or lane not in lanes:
        return None
    seq = lanes[lane]
    if not isinstance(i, int) or i < 0 or i >= len(seq):
        return None
    card = d.card
    if card is None:
        return None
    try:
        return card.read(seq[i])
    except CardError:
        return None


def drop(d, lane, probe=None):
    """撤回一路。重复撤回或无路可撤为无效操作，返 False。

    按组处理：先把本组内存续路仍引用的原块暂存到堆，再擦组，
    随即写回原页。因此每次擦组前后存续路均可凭卡冷读；若给出
    ``probe(d, g, phase)``，会在每次擦组前（``"before"``）与写回后
    （``"after"``）回调，便于外部核验冷读。撤路完成后该路不可读，
    数据区各存续原块只留一份，其余页全 FF。
    """
    lanes = d._lanes
    if not lanes or lane not in lanes:
        return False
    card = d.card
    if card is None:
        return False
    keep = set()
    for other, seq in lanes.items():
        if other != lane:
            keep.update(seq)
    for g in range(N_GROUPS):
        base = g * GROUP_PAGES
        staged = [(p, card.read(p))
                  for p in range(base, base + GROUP_PAGES) if p in keep]
        if probe is not None:
            probe(d, g, "before")
        card.erase(g)
        for p, data in staged:
            card.write(p, data)
        if probe is not None:
            probe(d, g, "after")
    del lanes[lane]
    return True
