from __future__ import annotations

import math
from typing import Iterable

from .qr_spec import QRVersionSpec, get_spec


QUIET_ZONE = 4

FINDER = (
    (1, 1, 1, 1, 1, 1, 1),
    (1, 0, 0, 0, 0, 0, 1),
    (1, 0, 1, 1, 1, 0, 1),
    (1, 0, 1, 1, 1, 0, 1),
    (1, 0, 1, 1, 1, 0, 1),
    (1, 0, 0, 0, 0, 0, 1),
    (1, 1, 1, 1, 1, 1, 1),
)

ALIGNMENT = (
    (1, 1, 1, 1, 1),
    (1, 0, 0, 0, 1),
    (1, 0, 1, 0, 1),
    (1, 0, 0, 0, 1),
    (1, 1, 1, 1, 1),
)

_active_spec = get_spec(2)
INVARIANTS: dict[tuple[int, int], int] = {}
FORMAT_LOCATIONS: list[tuple[tuple[int, int], tuple[int, int]]] = []
FORMAT_CELL_SET: set[tuple[int, int]] = set()


def active_spec() -> QRVersionSpec:
    return _active_spec


def grid_size() -> int:
    return _active_spec.grid_size


def invariant_cells(spec: QRVersionSpec | None = None) -> dict[tuple[int, int], int]:
    spec = spec or _active_spec
    size = spec.grid_size
    cells: dict[tuple[int, int], int] = {}
    finder_origins = ((0, 0), (size - 7, 0), (0, size - 7))
    for left, top in finder_origins:
        for row in range(7):
            for col in range(7):
                cells[(top + row, left + col)] = FINDER[row][col]
        separator_row = 7 if top == 0 else top - 1
        for col in range(max(0, left - 1), min(size, left + 8)):
            cells[(separator_row, col)] = 0
        separator_col = 7 if left == 0 else left - 1
        for row in range(max(0, top - 1), min(size, top + 8)):
            cells[(row, separator_col)] = 0

    for index in range(8, size - 8):
        value = int(index % 2 == 0)
        cells[(6, index)] = value
        cells[(index, 6)] = value

    for center_row in spec.alignment_centers:
        for center_col in spec.alignment_centers:
            # Alignment patterns overlapping a finder are omitted.
            if (
                (center_row <= 8 and center_col <= 8)
                or (center_row <= 8 and center_col >= size - 9)
                or (center_row >= size - 9 and center_col <= 8)
            ):
                continue
            for row in range(5):
                for col in range(5):
                    cells[(center_row - 2 + row, center_col - 2 + col)] = ALIGNMENT[row][col]

    cells[(size - 8, 8)] = 1
    return cells


def format_locations(spec: QRVersionSpec | None = None) -> list[tuple[tuple[int, int], tuple[int, int]]]:
    size = (spec or _active_spec).grid_size
    pairs = []
    for index in range(15):
        if index < 6:
            first = (index, 8)
        elif index == 6:
            first = (7, 8)
        elif index == 7:
            first = (8, 8)
        elif index == 8:
            first = (8, 7)
        else:
            first = (8, 14 - index)
        second = (8, size - 1 - index) if index < 8 else (size - 15 + index, 8)
        pairs.append((first, second))
    return pairs


def set_active_version(version: int) -> QRVersionSpec:
    global _active_spec
    _active_spec = get_spec(version)
    INVARIANTS.clear()
    INVARIANTS.update(invariant_cells(_active_spec))
    FORMAT_LOCATIONS.clear()
    FORMAT_LOCATIONS.extend(format_locations(_active_spec))
    FORMAT_CELL_SET.clear()
    FORMAT_CELL_SET.update(cell for pair in FORMAT_LOCATIONS for cell in pair)
    return _active_spec


set_active_version(2)


def format_word(data_bits: int) -> int:
    remainder = data_bits
    for _ in range(10):
        remainder = (remainder << 1) ^ ((remainder >> 9) * 0x537)
    return ((data_bits << 10) | remainder) ^ 0x5412


def apply_invariants(matrix: list[list[int]]) -> list[list[int]]:
    result = [row[:] for row in matrix]
    for (row, col), value in INVARIANTS.items():
        result[row][col] = value
    return result


def apply_format(matrix: list[list[int]], data_bits: int) -> list[list[int]]:
    result = [row[:] for row in matrix]
    word = format_word(data_bits)
    for index, (first, second) in enumerate(FORMAT_LOCATIONS):
        bit = (word >> index) & 1
        for row, col in (first, second):
            result[row][col] = bit
    result[grid_size() - 8][8] = 1
    return result


def rank_formats(
    probabilities: list[list[float]],
    manual: dict[tuple[int, int], int] | None = None,
) -> list[int]:
    scores: list[tuple[float, int]] = []
    for data_bits in range(32):
        word = format_word(data_bits)
        score = 0.0
        for index, pair in enumerate(FORMAT_LOCATIONS):
            expected = (word >> index) & 1
            for row, col in pair:
                probability = float(manual[(row, col)]) if manual and (row, col) in manual else probabilities[row][col]
                probability = min(0.999, max(0.001, probability))
                score -= math.log(probability if expected else 1.0 - probability)
        scores.append((score, data_bits))
    scores.sort()
    return [data_bits for _, data_bits in scores]


def make_matrix(
    probabilities: list[list[float]],
    manual: dict[tuple[int, int], int] | None = None,
) -> list[list[int]]:
    size = grid_size()
    matrix = [[int(probabilities[row][col] >= 0.5) for col in range(size)] for row in range(size)]
    if manual:
        for (row, col), value in manual.items():
            matrix[row][col] = int(value)
    return apply_invariants(matrix)


def editable_cells() -> Iterable[tuple[int, int]]:
    size = grid_size()
    for row in range(size):
        for col in range(size):
            if (row, col) not in INVARIANTS:
                yield row, col
