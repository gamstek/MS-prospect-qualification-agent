"""Bounded text-only reading of unencrypted Word 97+ binary documents.

Reads the Compound File directory and the MS-DOC main-document piece table.
It never opens Office or evaluates fields, linked files, or embedded objects.
"""

from __future__ import annotations

import re
import struct


OLE_SIGNATURE = bytes.fromhex("D0CF11E0A1B11AE1")
_END_OF_CHAIN = 0xFFFFFFFE
_MAX_BYTES = 16 * 1024 * 1024
_DIRECTORY_ENTRY_BYTES = 128
_MINI_SECTOR_BYTES = 64


class _CompoundFile:
    def __init__(self, data: bytes) -> None:
        if len(data) < 512 or len(data) > _MAX_BYTES or not data.startswith(OLE_SIGNATURE):
            raise ValueError("not a bounded compound file")
        self.data = data
        version, order, shift, mini = struct.unpack_from("<4H", data, 26)
        if order != 0xFFFE or (version, shift) not in {(3, 9), (4, 12)} or mini != 6:
            raise ValueError("invalid compound file header")
        self.sector_size = 1 << shift
        self.sector_count = (len(data) - 1) // self.sector_size
        self.version = version
        (_, fat_count, directory, _, self.mini_cutoff, self.first_mini_fat,
         self.mini_fat_count, next_difat, difat_count) = struct.unpack_from("<9I", data, 40)
        if self.mini_cutoff != 4096 or max(fat_count, difat_count, self.mini_fat_count) > self.sector_count:
            raise ValueError("invalid compound file sector count")
        fat_sectors = list(struct.unpack_from("<109I", data, 76))
        for _ in range(difat_count):
            ids = self._sector_ids(self._sector(next_difat))
            fat_sectors.extend(ids[:-1])
            next_difat = ids[-1]
        addresses = fat_sectors[:fat_count]
        if len(addresses) != fat_count or len(set(addresses)) != fat_count:
            raise ValueError("invalid FAT sector addresses")
        self.fat = self._sector_ids(b"".join(self._sector(index) for index in addresses))
        self.directory = self._chain(directory, self.fat, self._sector)
        if len(self.directory) < _DIRECTORY_ENTRY_BYTES or self.directory[66] != 5:
            raise ValueError("missing root directory entry")

    @staticmethod
    def _sector_ids(data: bytes) -> tuple[int, ...]:
        return struct.unpack(f"<{len(data) // 4}I", data)

    def _sector(self, index: int) -> bytes:
        if not 0 <= index < self.sector_count:
            raise ValueError("sector outside the compound file")
        start = (index + 1) * self.sector_size
        return self.data[start:start + self.sector_size]

    @staticmethod
    def _chain(start: int, fat, read_sector, size: int | None = None) -> bytes:
        if size is not None and not 0 <= size <= _MAX_BYTES:
            raise ValueError("stream exceeds the size limit")
        data, seen = bytearray(), set()
        while start != _END_OF_CHAIN and (size is None or len(data) < size):
            if start >= len(fat) or start in seen:
                raise ValueError("invalid compound-file sector chain")
            seen.add(start)
            data.extend(read_sector(start))
            start = fat[start]
        if size is not None and len(data) < size:
            raise ValueError("short compound-file stream")
        return bytes(data[:size])

    def _stream_descriptor(self, entry: bytes) -> tuple[int, int]:
        start, size = struct.unpack_from("<IQ", entry, 116)
        return start, size if self.version == 4 else size & 0xFFFFFFFF

    def _root_streams(self):
        pending, seen = [struct.unpack_from("<I", self.directory, 76)[0]], set()
        while pending:
            sid = pending.pop()
            if sid == 0xFFFFFFFF:
                continue
            if sid in seen or not 0 < sid < len(self.directory) // _DIRECTORY_ENTRY_BYTES:
                raise ValueError("invalid root directory children")
            seen.add(sid)
            entry = self.directory[sid * _DIRECTORY_ENTRY_BYTES:(sid + 1) * _DIRECTORY_ENTRY_BYTES]
            pending.extend(struct.unpack_from("<II", entry, 68))
            if entry[66] == 2:
                name_size = struct.unpack_from("<H", entry, 64)[0]
                if not 2 <= name_size <= 64 or name_size % 2:
                    raise ValueError("invalid Word stream name")
                yield entry[:name_size - 2].decode("utf-16-le"), entry

    def word_stream(self, name: str) -> bytes:
        entries = [entry for key, entry in self._root_streams() if key == name]
        if len(entries) != 1:
            raise ValueError("missing or ambiguous Word stream")
        start, size = self._stream_descriptor(entries[0])
        if size >= self.mini_cutoff:
            return self._chain(start, self.fat, self._sector, size)
        mini_fat = self._sector_ids(self._chain(
            self.first_mini_fat, self.fat, self._sector, self.mini_fat_count * self.sector_size))
        mini_start, mini_size = self._stream_descriptor(self.directory[:_DIRECTORY_ENTRY_BYTES])
        mini_stream = self._chain(mini_start, self.fat, self._sector, mini_size)

        def mini_sector(index: int) -> bytes:
            offset = index * _MINI_SECTOR_BYTES
            if offset + _MINI_SECTOR_BYTES > len(mini_stream):
                raise ValueError("short compound-file mini stream")
            return mini_stream[offset:offset + _MINI_SECTOR_BYTES]

        return self._chain(start, mini_fat, mini_sector, size)


def _main_document(word: bytes, table: bytes) -> str:
    # FibBase, FibRgW97, FibRgLw97.ccpText, then the fc/lcb pairs of FibRgFcLcb97.
    wide_words = struct.unpack_from("<H", word, 32)[0]
    long_size_offset = 34 + 2 * wide_words
    long_words = struct.unpack_from("<H", word, long_size_offset)[0]
    pair_count_offset = long_size_offset + 2 + 4 * long_words
    pair_count = struct.unpack_from("<H", word, pair_count_offset)[0]
    if long_words < 4 or pair_count < 34:
        raise ValueError("missing main-document position table")
    main_chars = struct.unpack_from("<I", word, long_size_offset + 2 + 3 * 4)[0]
    clx_start, clx_size = struct.unpack_from("<II", word, pair_count_offset + 2 + 33 * 8)
    if not 0 < main_chars <= _MAX_BYTES or clx_start + clx_size > len(table):
        raise ValueError("invalid main-document position table")
    clx = table[clx_start:clx_start + clx_size]
    cursor = 0
    while cursor < len(clx) and clx[cursor] == 1:
        cursor += 3 + struct.unpack_from("<H", clx, cursor + 1)[0]
    if cursor >= len(clx) or clx[cursor] != 2:
        raise ValueError("missing Word text piece table")
    pieces_size = struct.unpack_from("<I", clx, cursor + 1)[0]
    pieces = clx[cursor + 5:cursor + 5 + pieces_size]
    if len(pieces) != pieces_size or pieces_size < 16 or (pieces_size - 4) % 12:
        raise ValueError("invalid Word text pieces")
    piece_count = (pieces_size - 4) // 12
    positions = struct.unpack_from(f"<{piece_count + 1}I", pieces)
    if positions[0] != 0 or positions[-1] < main_chars:
        raise ValueError("Word text pieces do not cover the main document")
    text = []
    for i in range(piece_count):
        if positions[i] >= main_chars:
            break
        char_count = min(positions[i + 1], main_chars) - positions[i]
        if char_count < 0:
            raise ValueError("unordered Word text pieces")
        meta_offset = 4 * (piece_count + 1) + 8 * i
        file_cursor = struct.unpack_from("<I", pieces, meta_offset + 2)[0]
        compressed = bool(file_cursor & 0x40000000)
        start = file_cursor & 0x3FFFFFFF
        if compressed:
            start //= 2
        end = start + char_count * (1 if compressed else 2)
        if end > len(word):
            raise ValueError("Word text piece outside the main stream")
        text.append(word[start:end].decode("cp1252" if compressed else "utf-16-le", errors="replace"))
    return "".join(text)


def extract_legacy_word_text(data: bytes) -> str:
    """Return main body text, or an empty string for unsupported documents."""
    try:
        container = _CompoundFile(data)
        word = container.word_stream("WordDocument")
        identifier, version = struct.unpack_from("<HH", word)
        flags = struct.unpack_from("<H", word, 10)[0]
        if identifier != 0xA5EC or version < 0x00C1 or flags & 0x8100:
            return ""
        table = container.word_stream("1Table" if flags & 0x0200 else "0Table")
        # Only already-stored field display text is eligible for quoting.
        source = _main_document(word, table)
        source = re.sub(r"\x13[^\x13\x14\x15]*(?:\x14|\x15)", "", source)
        source = source.translate({0x07: "\t", 0x0B: "\n", 0x0C: "\n", 0x0D: "\n"})
        return re.sub(r"[\x00-\x08\x0b-\x1f]", "", source)
    except (ValueError, struct.error):
        return ""
