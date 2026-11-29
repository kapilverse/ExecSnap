import io
import random
import unittest

from incremental import PACK_BYTES, changed_packs


def reference(current, old, block):
    payload, ranges, offset, end = bytearray(), [], 0, 0
    while chunk := current.read(block):
        if chunk != old.read(block):
            if len(payload) + len(chunk) > PACK_BYTES:
                yield ranges, payload
                ranges, payload = [], bytearray()
            if ranges and end == offset:
                ranges[-1][1] += len(chunk)
            else:
                ranges.append([offset, len(chunk)])
            payload.extend(chunk)
            end = offset + len(chunk)
        offset += len(chunk)
    if payload:
        yield ranges, payload


class WindowTests(unittest.TestCase):
    def test_matches_original_layout_across_windows_and_tails(self):
        rng = random.Random(93)
        for block in (4096, 65536):
            base = rng.randbytes(3 * PACK_BYTES + 17)
            variants = [base, b'', base[:PACK_BYTES + 9], base + b'extension',
                        b'Z' * len(base)]
            child = bytearray(base)
            for offset in (0, PACK_BYTES - block, PACK_BYTES, 2 * PACK_BYTES + 3):
                child[offset:offset + 3] = b'new'
            variants.append(bytes(child))
            for data in variants:
                with self.subTest(block=block, length=len(data)):
                    expected = list(reference(io.BytesIO(data), io.BytesIO(base), block))
                    actual = list(changed_packs(io.BytesIO(data), io.BytesIO(base), block))
                    self.assertEqual(actual, expected)

    def test_equal_regions_use_bounded_window_reads(self):
        class Reader(io.BytesIO):
            calls = 0
            def read(self, count=-1):
                self.calls += 1
                return super().read(count)
        current = Reader(b'A' * (3 * PACK_BYTES))
        self.assertEqual(list(changed_packs(current, io.BytesIO(current.getvalue()), 4096)), [])
        self.assertEqual(current.calls, 49)
