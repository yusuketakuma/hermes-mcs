"""v3 deterministic request identifiers for retry-safe release automation."""
import hashlib


def deterministic_uuid(seed):
    """sha256 seedから決定論的なv4形uuidを作る。論理requestのretryで固定するため。"""
    h = hashlib.sha256(seed.encode()).digest()
    b = bytearray(h[:16])
    b[6] = (b[6] & 0x0F) | 0x40
    b[8] = (b[8] & 0x3F) | 0x80
    s = b.hex()
    return f'{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}'
