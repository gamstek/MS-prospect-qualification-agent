"""Regression fixtures for safe main text extraction from old Word files."""

from __future__ import annotations

import struct
import unittest

from mca_harness.tools.legacy_word import OLE_SIGNATURE, extract_legacy_word_text


def compound_word(text: str, *, flags: int = 0x0200) -> bytes:
    sector_bytes = 512
    end, free = 0xFFFFFFFE, 0xFFFFFFFF
    header = bytearray(sector_bytes)
    header[:8] = OLE_SIGNATURE
    struct.pack_into("<4H", header, 26, 3, 0xFFFE, 9, 6)
    struct.pack_into("<9I", header, 40, 0, 1, 1, 0, 4096, end, 0, end, 0)
    struct.pack_into("<109I", header, 76, 0, *([free] * 108))
    word_start, table_start = 2, 10
    fat = [0xFFFFFFFD, end, *range(word_start + 1, table_start), end,
           *range(table_start + 1, table_start + 8), end]
    fat = struct.pack("<128I", *fat, *([free] * (128 - len(fat))))

    def directory_entry(name, kind, start, size, *, right=free, child=free):
        entry = bytearray(128)
        label = (name + "\x00").encode("utf-16-le")
        entry[:len(label)] = label
        struct.pack_into("<HBBIII", entry, 64, len(label), kind, 1, free, right, child)
        struct.pack_into("<IQ", entry, 116, start, size)
        return entry

    directory = directory_entry("Root Entry", 5, end, 0, child=1)
    directory += directory_entry("WordDocument", 2, word_start, 4096, right=2)
    directory += directory_entry("1Table", 2, table_start, 4096)
    directory.extend(b"\x00" * 128)
    word = bytearray(4096)
    word_text = text.encode("utf-16-le")
    words = len(word_text) // 2
    struct.pack_into("<HH", word, 0, 0xA5EC, 0x00C1)
    struct.pack_into("<H", word, 10, flags)
    struct.pack_into("<H", word, 32, 14)
    struct.pack_into("<H", word, 62, 22)
    struct.pack_into("<I", word, 76, words)
    struct.pack_into("<H", word, 152, 93)
    offset = 1024
    word[offset:offset + len(word_text)] = word_text
    piece_table = struct.pack("<IIHIH", 0, words, 0, offset, 0)
    clx = struct.pack("<BI", 2, len(piece_table)) + piece_table
    struct.pack_into("<II", word, 154 + 33 * 8, 0, len(clx))
    table = clx + b"\x00" * (4096 - len(clx))
    return bytes(header + fat + directory + word + table)


class LegacyWordTests(unittest.TestCase):
    def test_reads_main_word_text_without_executing_or_retaining_link_instruction(self):
        data = compound_word("技术要求\r检验工序\x07压力变送器\r\x13INCLUDETEXT sample\x14附件正文\x15\r")
        self.assertEqual(extract_legacy_word_text(data), "技术要求\n检验工序\t压力变送器\n附件正文\n")

    def test_malformed_or_encrypted_file_has_no_extractable_text(self):
        data = compound_word("技术要求\r", flags=0x0300)
        self.assertEqual(extract_legacy_word_text(data), "")
        self.assertEqual(extract_legacy_word_text(data[:1024]), "")
