from __future__ import annotations

from mail_migrator.utils import chunks


def test_chunks_empty():
    assert list(chunks([], 5)) == []


def test_chunks_exact():
    assert list(chunks([1, 2, 3, 4], 2)) == [[1, 2], [3, 4]]


def test_chunks_remainder():
    assert list(chunks([1, 2, 3, 4, 5], 2)) == [[1, 2], [3, 4], [5]]


def test_chunks_single():
    assert list(chunks([1], 5)) == [[1]]


def test_chunks_size_one():
    assert list(chunks([1, 2, 3], 1)) == [[1], [2], [3]]


def test_chunks_strings():
    assert list(chunks(["a", "b", "c", "d"], 3)) == [["a", "b", "c"], ["d"]]
