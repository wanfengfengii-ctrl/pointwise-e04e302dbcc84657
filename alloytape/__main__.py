"""alloytape 命令行入口：``python3 -m alloytape verify|demo``。"""

from __future__ import annotations

import random
import sys
import tracemalloc
import zlib

from . import (
    Card,
    CardError,
    Device,
    MAGIC,
    N_GROUPS,
    PAGE_SIZE,
    SCRATCH_PAGE,
    drop,
    pack,
    read,
)

N_A = 72          # 甲路 72 原块
N_B = 36          # 乙路 36 条引用
MEM_LIMIT = 64 * 1024
BLANK = b"\xff" * PAGE_SIZE


def build_materials():
    """备料：Random(9173).randbytes(4096) 逐块造甲 72 原块，
    乙 36 条记录倒序引用甲偶数号（70,68,...,0）。返回 (原块表, 引用表, 带好件)。"""
    rng = random.Random(9173)
    blocks = [rng.randbytes(PAGE_SIZE) for _ in range(N_A)]
    refs = list(range(70, -1, -2))
    body = bytearray(MAGIC)
    body += bytes((N_A, N_B))
    for b in blocks:
        body.append(0)
        body += b
    for r in refs:
        body.append(1)
        body.append(r)
    body += zlib.crc32(bytes(body)).to_bytes(4, "little")
    return blocks, refs, bytes(body)


def chunks_of(data, size=PAGE_SIZE):
    """把整件切成 ≤4KiB 的片（零拷贝 memoryview）。"""
    mv = memoryview(data)
    for off in range(0, len(mv), size):
        yield mv[off:off + size]


def craft(n_a, n_b, recs):
    """按记录表 [(标签, 载荷), ...] 造一条带（用于边界用例）。"""
    body = bytearray(MAGIC)
    body += bytes((n_a, n_b))
    for tag, payload in recs:
        body.append(tag)
        body += payload
    body += zlib.crc32(bytes(body)).to_bytes(4, "little")
    return bytes(body)


# ---------------------------------------------------------------- verify

def cmd_verify():
    blocks, refs, good = build_materials()
    failures = []

    def check(name, ok):
        print(f"  [{'OK' if ok else 'FAIL'}] {name}")
        if not ok:
            failures.append(name)

    print("[1] 好件收件与读路")
    dev = Device(Card())
    check("pack 好件返 True", pack(dev, chunks_of(good)) is True)
    check("甲路 72 块逐块一致",
          all(read(dev, 0, i) == blocks[i] for i in range(N_A)))
    check("乙路 36 块倒序偶数一致",
          all(read(dev, 1, j) == blocks[refs[j]] for j in range(N_B)))
    check("越界/无路返 None",
          read(dev, 0, N_A) is None and read(dev, 1, N_B) is None
          and read(dev, 0, -1) is None and read(dev, 2, 0) is None)

    print("[2] 坏件拒收且无可读路")

    def bad_tape(name, data, chunker=None):
        d2 = Device(Card())
        ok = (pack(d2, (chunker or chunks_of)(data)) is False
              and read(d2, 0, 0) is None and read(d2, 1, 0) is None)
        check(name, ok)

    bad_tape("坏标识", b"XT01" + good[4:])
    bad_tape("甲数 0", good[:4] + bytes((0, N_B)) + good[6:])
    bad_tape("甲数 73", good[:4] + bytes((73, N_B)) + good[6:])
    bad_tape("乙数 0", good[:4] + bytes((N_A, 0)) + good[6:])
    bad_tape("乙数 73", good[:4] + bytes((N_A, 73)) + good[6:])
    bad_tape("坏标签", good[:6] + b"\x02" + good[7:])
    bad_tape("CRC 错", good[:-1] + bytes((good[-1] ^ 0xFF,)))
    bad_tape("截断（尾）", good[:-10])
    bad_tape("截断（块中）", good[:1000])
    bad_tape("尾随字节", good + b"\x00")
    bad_tape("超大片（>4KiB）", good, chunker=lambda d: [d])
    bad_tape("引用无先块", craft(1, 1, [(1, b"\x00")]))
    bad_tape("引用平齐（ref==已收数）", craft(1, 1, [(0, blocks[0]), (1, b"\x01")]))
    bad_tape("原块超 72", craft(72, 1, [(0, blocks[i % N_A]) for i in range(73)]))

    print("[3] 边界好件与单遍小片")
    mini = craft(1, 1, [(0, blocks[0]), (1, b"\x00")])
    d3 = Device(Card())
    check("1+1 最小带（乙引用甲唯一原块）",
          pack(d3, chunks_of(mini)) is True
          and read(d3, 0, 0) == blocks[0] and read(d3, 1, 0) == blocks[0])
    d4 = Device(Card())
    check("1 字节小片单遍收",
          pack(d4, chunks_of(good, 1)) is True
          and read(d4, 1, N_B - 1) == blocks[refs[-1]])

    print("[4] 同进程换空卡续收")
    d5 = Device(Card())
    pack(d5, chunks_of(b"XT01" + good[4:]))  # 坏件失败
    d5.attach(Card())                         # 换空卡
    check("坏件后换空卡续收",
          pack(d5, chunks_of(good)) is True and read(d5, 0, 0) == blocks[0])
    check("非空卡拒写（不擦不可重写）", pack(d5, chunks_of(good)) is False)

    print("[5] 撤甲、擦组前后冷读与卡面")
    d6 = Device(Card())
    pack(d6, chunks_of(good))
    probe_log = []

    def probe(dd, g, phase):
        probe_log.append(
            all(read(dd, 1, j) == blocks[refs[j]] for j in range(N_B)))

    check("撤甲返 True", drop(d6, 0, probe=probe) is True)
    check("每次擦组前后冷读乙均一致",
          len(probe_log) == 2 * N_GROUPS and all(probe_log))
    check("撤后甲路不可读", read(d6, 0, 0) is None)
    check("撤后乙路 36 块仍一致",
          all(read(d6, 1, j) == blocks[refs[j]] for j in range(N_B)))
    check("重复撤甲无效", drop(d6, 0) is False)
    surv = set(refs)
    layout_ok = all(
        d6.card.read(p) == (blocks[p] if p in surv else BLANK)
        for p in range(N_GROUPS * 8))
    check("数据区存续各一份、其余页全 FF",
          layout_ok and d6.card.read(SCRATCH_PAGE) == BLANK)
    check("再撤乙后双路不可读、数据区全 FF",
          drop(d6, 1) is True and read(d6, 1, 0) is None
          and all(d6.card.read(p) == BLANK for p in range(N_GROUPS * 8)))

    print("[6] 卡语义")
    c = Card()
    ok = True
    try:
        c.write(0, b"\x11" * PAGE_SIZE)
        try:
            c.write(0, b"\x22" * PAGE_SIZE)  # 未擦即写应拒
            ok = False
        except CardError:
            pass
        c.erase(0)
        c.write(0, b"\x22" * PAGE_SIZE)
        c.write(SCRATCH_PAGE, b"\x33" * PAGE_SIZE)
        c.write(SCRATCH_PAGE, b"\x44" * PAGE_SIZE)  # 80 可覆盖
        if c.read(0) != b"\x22" * PAGE_SIZE or c.read(SCRATCH_PAGE) != b"\x44" * PAGE_SIZE:
            ok = False
        for bad in (lambda: c.read(81),
                    lambda: c.write(81, BLANK),
                    lambda: c.erase(10),
                    lambda: c.write(1, b"\x00" * 100)):
            try:
                bad()
                ok = False
            except CardError:
                pass
    except CardError:
        ok = False
    check("整页传输/仅擦净可写/80 可覆盖/越界拒绝", ok)

    print("[7] 备料备卡后 收件+撤甲+冷读 堆峰值增量 ≤ 64KiB")
    blocks2, refs2, good2 = build_materials()   # 备料
    d7 = Device(Card())                          # 备卡
    tracemalloc.start()
    base, _ = tracemalloc.get_traced_memory()
    tracemalloc.reset_peak()
    pack(d7, chunks_of(good2))                   # 收件
    drop(d7, 0)                                  # 撤甲
    cold_ok = all(read(d7, 1, j) == blocks2[refs2[j]] for j in range(N_B))  # 冷读
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    inc = peak - base
    check(f"峰值增量 {inc} 字节 ≤ {MEM_LIMIT} 字节", cold_ok and inc <= MEM_LIMIT)

    if failures:
        print(f"\n核验失败 {len(failures)} 项：{failures}")
        return 1
    print("\n全部核验通过。")
    return 0


# ---------------------------------------------------------------- demo

def cmd_demo():
    blocks, refs, good = build_materials()
    ok_all = True

    print("备料：Random(9173).randbytes(4096) 逐块造甲 72 原块；")
    print("乙 36 条记录倒序引用甲偶数号（70,68,...,0）。")
    print(f"带好件 {len(good)} 字节：AT01 + 数量(72,36) + 72 原块记录 + 36 引用记录 + CRC32。")

    print("\n— 拒坏件 —")
    bad = bytearray(good)
    bad[6] = 2  # 首条记录标签改坏
    dev = Device(Card())
    res = pack(dev, chunks_of(bytes(bad)))
    print(f"坏标签件 pack -> {res}（应 False）")
    print(f"拒收后甲[0] -> {read(dev, 0, 0)}，乙[0] -> {read(dev, 1, 0)}（无可读路）")
    ok_all &= (res is False and read(dev, 0, 0) is None and read(dev, 1, 0) is None)

    print("\n— 同进程换空卡续收 —")
    dev.attach(Card())
    res = pack(dev, chunks_of(good))
    a0 = read(dev, 0, 0) == blocks[0]
    b0 = read(dev, 1, 0) == blocks[refs[0]]
    b35 = read(dev, 1, 35) == blocks[refs[35]]
    print(f"空卡续收 pack -> {res}（应 True）")
    print(f"抽验 甲[0]=原块0:{a0}  乙[0]=原块70:{b0}  乙[35]=原块0:{b35}")
    ok_all &= (res is True and a0 and b0 and b35)

    print("\n— 撤甲（每次擦组前后冷读乙） —")

    def probe(dd, g, phase):
        j = (g * 2 + (0 if phase == "before" else 1)) % N_B
        got = read(dd, 1, j)
        print(f"  擦组 {g} {phase}: 冷读乙[{j}] -> "
              f"{'一致' if got == blocks[refs[j]] else '不一致'}")

    res = drop(dev, 0, probe=probe)
    a_gone = read(dev, 0, 0) is None
    again = drop(dev, 0)
    print(f"drop(甲) -> {res}；撤后甲[0] -> {read(dev, 0, 0)}（不可读）；"
          f"重复撤甲 -> {again}（无效）")
    ok_all &= (res is True and a_gone and again is False)

    print("\n— 冷读乙 —")
    good_reads = 0
    for j in range(N_B):
        got = read(dev, 1, j)
        match = got == blocks[refs[j]]
        good_reads += match
        if j < 3 or j == N_B - 1:
            print(f"  乙[{j}] = 甲原块[{refs[j]}]：{'一致' if match else '不一致'}")
    print(f"乙路 {good_reads}/{N_B} 块凭卡冷读一致")
    ok_all &= (good_reads == N_B)

    surv = set(refs)
    kept = sum(1 for p in range(N_GROUPS * 8) if dev.card.read(p) != BLANK)
    rest_blank = all(dev.card.read(p) == BLANK
                     for p in range(N_GROUPS * 8) if p not in surv)
    print(f"数据区存续原块 {kept} 份（=乙引用 36），其余页全 FF：{rest_blank}")
    ok_all &= (kept == N_B and rest_blank)

    print("\n实演完成：" + ("各项符合预期。" if ok_all else "存在不符合预期项！"))
    return 0 if ok_all else 1


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in ("verify", "demo"):
        print("用法: python3 -m alloytape {verify|demo}", file=sys.stderr)
        return 2
    return cmd_verify() if argv[0] == "verify" else cmd_demo()


if __name__ == "__main__":
    sys.exit(main())
