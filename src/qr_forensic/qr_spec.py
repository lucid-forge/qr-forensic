from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RSBlockGroup:
    count: int
    total_codewords: int
    data_codewords: int

    @property
    def ecc_codewords(self) -> int:
        return self.total_codewords - self.data_codewords


@dataclass(frozen=True)
class QRVersionSpec:
    version: int
    alignment_centers: tuple[int, ...]
    remainder_bits: int
    blocks_by_level: dict[str, tuple[RSBlockGroup, ...]]

    @property
    def grid_size(self) -> int:
        return 17 + 4 * self.version

    @property
    def total_codewords(self) -> int:
        layout = self.blocks_by_level["L"]
        return sum(group.count * group.total_codewords for group in layout)

    def expanded_blocks(self, level: str) -> tuple[tuple[int, int], ...]:
        return tuple(
            (group.total_codewords, group.data_codewords)
            for group in self.blocks_by_level[level]
            for _ in range(group.count)
        )


def _group(count: int, total: int, data: int) -> RSBlockGroup:
    return RSBlockGroup(count, total, data)


QR_SPECS: dict[int, QRVersionSpec] = {
    1: QRVersionSpec(
        1,
        (),
        0,
        {
            "L": (_group(1, 26, 19),),
            "M": (_group(1, 26, 16),),
            "Q": (_group(1, 26, 13),),
            "H": (_group(1, 26, 9),),
        },
    ),
    2: QRVersionSpec(
        2,
        (6, 18),
        7,
        {
            "L": (_group(1, 44, 34),),
            "M": (_group(1, 44, 28),),
            "Q": (_group(1, 44, 22),),
            "H": (_group(1, 44, 16),),
        },
    ),
    3: QRVersionSpec(
        3,
        (6, 22),
        7,
        {
            "L": (_group(1, 70, 55),),
            "M": (_group(1, 70, 44),),
            "Q": (_group(2, 35, 17),),
            "H": (_group(2, 35, 13),),
        },
    ),
    4: QRVersionSpec(
        4,
        (6, 26),
        7,
        {
            "L": (_group(1, 100, 80),),
            "M": (_group(2, 50, 32),),
            "Q": (_group(2, 50, 24),),
            "H": (_group(4, 25, 9),),
        },
    ),
}


SUPPORTED_VERSIONS = tuple(QR_SPECS)


def get_spec(version: int) -> QRVersionSpec:
    try:
        return QR_SPECS[int(version)]
    except (KeyError, ValueError) as error:
        raise ValueError(f"Version QR non prise en charge : {version}") from error


def version_from_grid_size(grid_size: int) -> int:
    version, remainder = divmod(int(grid_size) - 17, 4)
    if remainder or version not in QR_SPECS:
        raise ValueError(f"Taille de grille QR non prise en charge : {grid_size}")
    return version

