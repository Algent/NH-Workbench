"""Sample spark uploads for the tests: a tiny protobuf writer and the profiles, heap summaries and health
reports built with it. The spark reader's own tests live in its repo (SparkNH-Reader)."""

import struct

# --- a tiny protobuf writer for synthetic profiles ---


def varint(n: int) -> bytes:
    n &= (1 << 64) - 1
    out = b""
    while True:
        b, n = n & 0x7F, n >> 7
        out += bytes([b | (0x80 if n else 0)])
        if not n:
            return out


def num(field: int, value: int) -> bytes:
    return varint(field << 3) + varint(value)


def dbl(field: int, value: float) -> bytes:
    return varint(field << 3 | 1) + struct.pack("<d", value)


def blob(field: int, data: bytes | str) -> bytes:
    data = data.encode() if isinstance(data, str) else data
    return varint(field << 3 | 2) + varint(len(data)) + data


def doubles(field: int, values: list[float]) -> bytes:
    return blob(field, struct.pack(f"<{len(values)}d", *values))


def ints(field: int, values: list[int]) -> bytes:
    return blob(field, b"".join(varint(v) for v in values))


def frame(cls: str, method: str, times: list[float], children: list[int], desc: str = "", line: int = 0) -> bytes:
    out = blob(3, cls) + blob(4, method) + doubles(8, times) + ints(9, children)
    return out + (num(6, line) if line else b"") + (blob(7, desc) if desc else b"")


def str_map(field: int, pairs: dict[str, str]) -> bytes:
    return b"".join(blob(field, blob(1, k) + blob(2, v)) for k, v in pairs.items())


def window(wid: int, start: int, mspt_max: float) -> bytes:
    stats = num(1, 1200) + dbl(4, 19.5) + dbl(5, 30.0) + dbl(6, mspt_max) + num(7, 2) + num(9, -1)
    stats += num(10, 500) + num(11, start) + num(13, 60_000)
    return blob(7, num(1, wid) + blob(2, stats))


def counts(field: int, pairs: dict[str, int]) -> bytes:
    return b"".join(blob(field, blob(1, k) + num(2, v)) for k, v in pairs.items())


def world_stats() -> bytes:
    player = "unknown[class net.minecraft.entity.player.EntityPlayerMP]"
    farm = num(1, -8) + num(2, 6) + num(3, 15) + counts(4, {"Cow": 12, "Item": 3})
    quiet = num(1, 2) + num(2, -3) + num(3, 2) + counts(4, {player: 2})
    overworld = blob(1, "Overworld") + num(2, 17) + blob(3, num(1, 17) + blob(2, farm) + blob(2, quiet))
    nether = blob(1, "Nether") + num(2, 0)
    return num(1, 17) + counts(2, {"Cow": 12, "Item": 3, player: 2}) + blob(3, overworld) + blob(3, nether)


def heap_bytes(entries: list[tuple[str, int, int]], taken: int = 0, up: int = 0) -> bytes:
    platform = num(1, 0) + blob(2, "Forge") + blob(3, "10.13.4.1614") + blob(4, "1.7.10") + num(7, 2)
    stats = blob(1, blob(1, num(1, 2_000_000_000) + num(2, 4_000_000_000))) + num(7, 3) + (num(3, up) if up else b"")
    meta = blob(1, num(1, 1) + blob(2, "SomePlayer")) + blob(2, platform) + blob(3, stats)
    meta += num(5, taken) if taken else b""
    rows = b"".join(
        blob(2, num(1, order) + num(2, count) + num(3, size) + blob(4, cls))
        for order, (cls, count, size) in enumerate(entries)
    )
    return blob(1, meta) + rows


START = 1_795_000_000_000


def profile_bytes(frames: list[bytes] | None = None, sources: bytes = b"") -> bytes:
    # Main.run -> Mod.tick -> Mod.helper -> Mod.tick (recursion), and Main.run -> World.tick -> Mod.tick
    frames = frames or [
        frame("x.Main", "run", [10, 10], [1, 2]),
        frame("a.Mod", "tick", [6, 2], [3]),
        frame("net.minecraft.World", "tick", [3, 7], [4]),
        frame("a.Mod", "helper", [5, 1], [5]),
        frame("a.Mod", "tick", [2, 6], []),
        frame("a.Mod", "tick", [1, 0], []),
    ]
    thread = blob(1, "Server thread") + b"".join(blob(3, f) for f in frames) + doubles(4, [10, 10]) + ints(5, [0])
    platform = num(1, 0) + blob(2, "Forge") + blob(3, "10.13.4.1614") + blob(4, "1.7.10") + num(7, 2)
    stats = blob(4, dbl(1, 14.7) + dbl(2, 18.7) + dbl(3, 19.5))
    stats += blob(5, blob(1, dbl(1, 20) + dbl(2, 900) + dbl(4, 16.5) + dbl(5, 35.2)))
    old_gen = blob(1, "G1 Old Gen") + blob(3, num(1, 3_000_000_000))
    heap = num(1, 1_600_000_000) + num(2, 3_000_000_000) + num(4, 3_500_000_000)
    stats += blob(1, blob(1, heap) + blob(3, old_gen)) + num(7, 2) + num(3, 1_800_000)
    stats += blob(8, world_stats())
    java = blob(1, "Adoptium") + blob(2, "25") + blob(4, "-Xmx8G --add-opens=java.base/java.io=ALL-UNNAMED")
    full_gc = blob(3, blob(1, "MarkSweepCompact") + blob(2, num(1, 7) + dbl(2, 2858.0)))
    system = blob(1, num(1, 2)) + full_gc + blob(6, java) + blob(9, blob(1, "OpenJDK 32-Bit Server VM"))
    creator = num(1, 1) + blob(2, "SomePlayer") + blob(3, "d96247b3-0000")
    aggregator = num(1, 1) + num(3, 200_000) + num(4, 34)
    meta = blob(1, creator) + num(2, START) + num(3, 4000) + blob(5, aggregator) + blob(7, platform)
    meta += blob(8, stats) + blob(9, system) + num(11, START + 120_000) + num(12, 2400)
    windows = window(100, START, 900.0) + window(101, START + 60_000, 120.0)
    return blob(1, meta) + blob(2, thread) + sources + ints(6, [100, 101]) + windows


HEAP_A = [("[B", 1000, 50_000_000), ("a.Machine", 10, 1_000), ("java.lang.String", 500, 20_000_000)]
HEAP_B = [("[B", 1200, 60_000_000), ("a.Machine", 90_000, 9_000_000), ("[[La.Machine;", 5, 400)]


# --- what the GTNH spark build adds: version, ping, allocation rate, built-in mods, lock mode, metrics, health ---


def rolling(median: float, top: float) -> bytes:
    return dbl(1, median) + dbl(2, top) + dbl(4, median) + dbl(5, top)


def series(start: int, values: list, step: int = 10_000) -> bytes:
    deltas = ints(2, [0] + [step] * (len(values) - 1))
    if values and isinstance(values[0], float):
        return num(1, start) + deltas + doubles(3, values)
    return num(1, start) + deltas + b"".join(blob(3, v) for v in values)


def metrics_bytes(start: int, n: int, low_tps_at: int = -1, heap_to: int = 2 * 2**30) -> bytes:
    heap_from = 2 * 2**30
    tps = [12.0 if i == low_tps_at else 20.0 for i in range(n)]
    ticks = [rolling(25.0, 1500.0 if i == low_tps_at else 60.0) for i in range(n)]
    heap = [num(1, heap_from + (heap_to - heap_from) * i // max(1, n - 1)) + num(4, 8 * 2**30) for i in range(n)]
    world = [num(1, 2) + num(2, 1000 + i) + num(3, 5000) + num(4, 400) for i in range(n)]
    out = blob(1, series(start, tps)) + blob(2, series(start, ticks)) + blob(3, series(start, [0.3] * n))
    out += blob(5, series(start, heap)) + blob(7, series(start, [5e8] * n)) + blob(8, series(start, world))
    return out + blob(9, series(start, [rolling(45.0, 80.0)] * n))


def gtnh_meta() -> tuple[bytes, bytes, bytes]:
    """Platform, statistics and system as the GTNH build sends them: its version, ping and allocation rate."""
    platform = num(1, 0) + blob(2, "Forge") + blob(3, "10.13.4.1614") + blob(4, "1.7.10") + num(7, 2)
    platform += blob(9, "1.0.3")
    memory = blob(1, num(1, 3 * 2**30) + num(2, 6 * 2**30) + num(4, 8 * 2**30)) + blob(4, dbl(1, 400 * 2**20))
    stats = blob(1, memory) + blob(4, dbl(1, 19.9)) + blob(6, blob(1, rolling(52.0, 300.0))) + num(7, 2)
    return platform, stats, blob(1, num(1, 8))


def mods(field: int) -> bytes:
    out = blob(field, blob(1, "gregtech") + blob(2, blob(1, "GregTech") + blob(2, "5.09.55.36")))
    return out + blob(field, blob(1, "minecraft") + blob(2, blob(1, "Minecraft") + blob(2, "1.7.10") + num(5, 1)))


def gtnh_profile(mode: int = 0, metrics: bytes = b"") -> bytes:
    platform, stats, system = gtnh_meta()
    frames = [frame("x.Main", "run", [6_000, 6_000], [1]), frame("a.Lock", "take", [6_000, 6_000], [])]
    thread = blob(1, "Server thread") + b"".join(blob(3, f) for f in frames) + doubles(4, [6_000] * 2) + ints(5, [0])
    meta = num(2, START) + num(3, 10) + blob(7, platform) + blob(8, stats) + blob(9, system)
    meta += num(11, START + 120_000) + mods(13) + num(15, mode) + num(16, 1)
    meta += blob(18, metrics) if metrics else b""
    windows = window(100, START, 60.0) + window(101, START + 60_000, 70.0)
    return blob(1, meta) + blob(2, thread) + ints(6, [100, 101]) + windows


TAKEN = START + 3_600_000


def health_bytes(windows: bool = True) -> bytes:
    platform, stats, system = gtnh_meta()
    meta = blob(2, platform) + blob(3, stats) + blob(4, system) + num(5, TAKEN) + mods(7)
    meta += blob(9, metrics_bytes(TAKEN - 3_000_000, 300, low_tps_at=100))
    minutes = b""
    if windows:
        for wid, tps, ago in ((7, 19.5, 120_000), (8, 19.9, 60_000)):
            stats = num(1, 1200) + dbl(4, tps) + dbl(5, 30.0) + dbl(6, 80.0) + num(11, TAKEN - ago) + num(13, 60_000)
            minutes += blob(2, num(1, wid) + blob(2, stats))
    return blob(1, meta) + minutes
