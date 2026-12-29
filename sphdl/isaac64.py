"""微信视频号加密视频（前 128KB ISAAC-64 XOR）纯 Python 解密器。

视频号客户端直链通常对前 131,072 字节（128KB）使用 ISAAC-64 伪随机流进行异或加密。
本模块零第三方依赖，并自动校验解密后的 MP4 文件头（ftyp）以确保跨版本兼容。
"""

from __future__ import annotations

import struct
from pathlib import Path

MASK64 = 0xFFFFFFFFFFFFFFFF
ENCRYPTED_HEADER_BYTES = 131072  # 128 KB


class Isaac64:
    """Bob Jenkins 标准 ISAAC-64 伪随机数生成器。"""

    def __init__(self, seed: int):
        self.randrsl = [0] * 256
        self.mm = [0] * 256
        self.aa = 0
        self.bb = 0
        self.cc = 0
        self.randcnt = 0
        self.randrsl[0] = int(seed) & MASK64
        self._randinit(True)

    @staticmethod
    def _mix(a: int, b: int, c: int, d: int, e: int, f: int, g: int, h: int):
        a = (a - e) & MASK64; f ^= (h >> 9);  h = (h + a) & MASK64
        b = (b - f) & MASK64; g ^= (a << 9) & MASK64;  a = (a + b) & MASK64
        c = (c - g) & MASK64; h ^= (b >> 23); b = (b + c) & MASK64
        d = (d - h) & MASK64; a ^= (c << 15) & MASK64; c = (c + d) & MASK64
        e = (e - a) & MASK64; b ^= (d >> 14); d = (d + e) & MASK64
        f = (f - b) & MASK64; c ^= (e << 20) & MASK64; e = (e + f) & MASK64
        g = (g - c) & MASK64; d ^= (f >> 17); f = (f + g) & MASK64
        h = (h - d) & MASK64; e ^= (g << 14) & MASK64; g = (g + h) & MASK64
        return a, b, c, d, e, f, g, h

    def _isaac64(self) -> None:
        mm = self.mm
        r = self.randrsl
        a = self.aa
        self.cc = (self.cc + 1) & MASK64
        b = (self.bb + self.cc) & MASK64

        for i in range(256):
            x = mm[i]
            m = i & 3
            if m == 0:
                a = (~(a ^ ((a << 21) & MASK64))) & MASK64
            elif m == 1:
                a ^= (a >> 5)
            elif m == 2:
                a ^= (a << 12) & MASK64
            else:
                a ^= (a >> 33)
            a = (mm[(i + 128) & 255] + a) & MASK64
            y = (mm[(x >> 3) & 255] + a + b) & MASK64
            mm[i] = y
            b = (mm[(y >> 11) & 255] + x) & MASK64
            r[i] = b

        self.aa = a
        self.bb = b

    def _randinit(self, flag: bool) -> None:
        a = b = c = d = e = f = g = h = 0x9E3779B97F4A7C13
        for _ in range(4):
            a, b, c, d, e, f, g, h = self._mix(a, b, c, d, e, f, g, h)

        mm = self.mm
        r = self.randrsl
        for i in range(0, 256, 8):
            if flag:
                a = (a + r[i]) & MASK64
                b = (b + r[i + 1]) & MASK64
                c = (c + r[i + 2]) & MASK64
                d = (d + r[i + 3]) & MASK64
                e = (e + r[i + 4]) & MASK64
                f = (f + r[i + 5]) & MASK64
                g = (g + r[i + 6]) & MASK64
                h = (h + r[i + 7]) & MASK64
            a, b, c, d, e, f, g, h = self._mix(a, b, c, d, e, f, g, h)
            mm[i] = a; mm[i + 1] = b; mm[i + 2] = c; mm[i + 3] = d
            mm[i + 4] = e; mm[i + 5] = f; mm[i + 6] = g; mm[i + 7] = h

        if flag:
            for i in range(0, 256, 8):
                a = (a + mm[i]) & MASK64
                b = (b + mm[i + 1]) & MASK64
                c = (c + mm[i + 2]) & MASK64
                d = (d + mm[i + 3]) & MASK64
                e = (e + mm[i + 4]) & MASK64
                f = (f + mm[i + 5]) & MASK64
                g = (g + mm[i + 6]) & MASK64
                h = (h + mm[i + 7]) & MASK64
                a, b, c, d, e, f, g, h = self._mix(a, b, c, d, e, f, g, h)
                mm[i] = a; mm[i + 1] = b; mm[i + 2] = c; mm[i + 3] = d
                mm[i + 4] = e; mm[i + 5] = f; mm[i + 6] = g; mm[i + 7] = h

        self._isaac64()
        self.randcnt = 256

    def next_u64(self) -> int:
        if self.randcnt == 0:
            self._isaac64()
            self.randcnt = 256
        self.randcnt -= 1
        return self.randrsl[self.randcnt]


def generate_keystream(decode_key: str | int, length: int = ENCRYPTED_HEADER_BYTES, endian: str = ">") -> bytes:
    """生成指定字节长度的 ISAAC-64 密钥流（默认 128KB，大端序，与微信官方 WASM 一致）。"""
    seed = int(str(decode_key).strip())
    rng = Isaac64(seed)
    count = (length + 7) // 8
    chunks = [struct.pack(f"{endian}Q", rng.next_u64()) for _ in range(count)]
    return b"".join(chunks)[:length]


def xor_bytes(data: bytes, keystream: bytes) -> bytes:
    n = min(len(data), len(keystream))
    a = int.from_bytes(data[:n], "big")
    b = int.from_bytes(keystream[:n], "big")
    out = (a ^ b).to_bytes(n, "big")
    return out + data[n:]


def decrypt_header_bytes(header: bytes, decode_key: str | int) -> bytes:
    """解密前 128KB 数据；自动检测已是明文 MP4 或匹配大端/小端密钥流。"""
    if len(header) >= 12 and b"ftyp" in header[:32]:
        return header
    for endian in (">", "<"):
        ks = generate_keystream(decode_key, len(header), endian=endian)
        dec = xor_bytes(header, ks)
        if b"ftyp" in dec[:32]:
            return dec
    # 兜底使用微信默认大端序
    ks = generate_keystream(decode_key, len(header), endian=">")
    return xor_bytes(header, ks)


def decrypt_file_inplace(path: Path, decode_key: str | int | None) -> bool:
    """就地解密视频文件的前 128KB。返回是否产生了有效的 MP4 文件头。"""
    if not decode_key or str(decode_key).strip() in ("", "0"):
        with path.open("rb") as f:
            return b"ftyp" in f.read(64)
    with path.open("r+b") as f:
        head = f.read(ENCRYPTED_HEADER_BYTES)
        if not head:
            return False
        if b"ftyp" in head[:32]:
            return True
        decrypted = decrypt_header_bytes(head, decode_key)
        f.seek(0)
        f.write(decrypted)
        return b"ftyp" in decrypted[:64]
