"""通知本文をスレッドの投稿上限に収まる空行のないチャンクへ分ける。"""
from __future__ import annotations

from collections import deque


THREAD_PART_LIMIT = 1900


def split_body_chunks(text: str, limit: int = THREAD_PART_LIMIT, *,
                      wire_limit: int | None = None, wire_size=None) -> list:
    """Lossless chunks <= limit for the durable thread plan —
    ``"".join(chunks) == text`` holds: lines keep their trailing
    newline and overlong lines hard-wrap, so planned parts reassemble
    byte-exact into the sealed body (the plugin sends these verbatim)."""
    chunks, cur = [], ""
    for seg in text.splitlines(keepends=True):
        start = 0
        while len(seg) - start > limit:
            take = limit - len(cur)
            if take <= 0:
                chunks.append(cur)
                cur = ""
                take = limit
            cur += seg[start:start + take]
            start += take
        seg = seg[start:]
        if cur and len(cur) + len(seg) > limit:
            if len(cur) >= limit // 2:
                chunks.append(cur)
                cur = ""
            else:
                # a short head (header / 📋 summary / stamps / 📄 label) never
                # becomes a post of its own — fill it with the body start
                take = limit - len(cur)
                chunks.append(cur + seg[:take])
                cur, seg = "", seg[take:]
        cur += seg
    if cur:
        chunks.append(cur)
    chunks = _no_blank_chunks(chunks, limit)
    if wire_limit is None:
        return chunks
    if type(wire_limit) is not int or wire_limit <= 0 or not callable(wire_size):
        raise ValueError("invalid_wire_budget")
    # Keep existing character/line boundaries whenever their encoded wire
    # form fits. Subdivide only oversized chunks without cutting an escape
    # entity or source character. Rebalance newly isolated whitespace using
    # the same lossless adjustment as the character-bounded plan.
    bounded = []
    for chunk in chunks:
        start, used = 0, 0
        for end, char in enumerate(chunk):
            size = wire_size(char)
            if type(size) is not int or not 0 < size <= wire_limit:
                raise ValueError("unrepresentable_wire_character")
            if used + size > wire_limit:
                bounded.append(chunk[start:end])
                start, used = end, 0
            used += size
        if start < len(chunk):
            bounded.append(chunk[start:])
    return _no_blank_chunks(bounded, limit, wire_limit=wire_limit, wire_size=wire_size)


def _no_blank_chunks(chunks: list, limit: int, *,
                     wire_limit: int | None = None, wire_size=None) -> list:
    """A whitespace-only chunk would be an empty post (Discord rejects
    it): move its whitespace next to a visible character when possible.
    Otherwise keep the lossless chunks; the manifest holds an unrepresentable
    body rather than dropping source whitespace or sending an empty post."""
    def fits(text):
        return len(text) <= limit and (wire_limit is None or wire_size(text) <= wire_limit)

    def fitting_prefix(text, prefix=""):
        room = max(0, limit - len(prefix))
        if wire_limit is None:
            return room
        used = wire_size(prefix)
        for index, char in enumerate(text[:room]):
            used += wire_size(char)
            if used > wire_limit:
                return index
        return min(room, len(text))

    out: list = []
    queue, carry = deque(chunks), ""
    while queue:
        c, carry = carry + queue.popleft(), ""
        room = fitting_prefix(c, out[-1]) if out else 0
        if not c.strip():
            # whitespace fills the previous chunk; the rest leads with that
            # chunk's last visible character (if it has another), else
            # rides ahead on the next visible chunk
            if out:
                out[-1] += c[:room]
                c = c[room:]
                k = len(out[-1].rstrip()) - 1
                if c and out[-1][:k].strip():
                    out[-1], c = out[-1][:k], out[-1][k:] + c
                    queue.appendleft(c)
                    continue
            carry = c
            continue
        if fits(c):
            out.append(c)
            continue
        lead = len(c) - len(c.lstrip())
        if out:
            out[-1] += c[:min(room, lead)]
            c, lead = c[min(room, lead):], lead - min(room, lead)
        if fits(c):
            out.append(c)
            continue
        take = fitting_prefix(c)
        if lead >= take:
            return list(chunks)
        out.append(c[:take])
        queue.appendleft(c[take:])
    if not out:
        return list(chunks)                # nothing visible at all
    return list(chunks) if carry else out
