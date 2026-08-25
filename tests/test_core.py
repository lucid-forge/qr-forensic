from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from threading import Event
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from PIL import Image, ImageDraw

from qr_forensic.imaging import (
    _anchor_displacement_at,
    analyze_cells,
    detect_qr_version,
    intelligent_sampling_candidates,
    optimize_sampling_settings,
    optimize_tonal_settings,
)
from qr_forensic.project import Project
from qr_forensic.qr_codec import (
    CODEWORD_INDEX_BY_CELL,
    DATA_COORDINATES,
    decode_interleaved,
    describe_format,
    encode_interleaved_data,
    interleave_blocks,
    smart_decode,
)
from qr_forensic.qr_spec import QR_SPECS
from qr_forensic.qr_structure import INVARIANTS, invariant_cells
from qr_forensic.search import activate_search_version


EXPECTED_LAYOUTS = {
    1: (21, 26, 0),
    2: (25, 44, 7),
    3: (29, 70, 7),
    4: (33, 100, 7),
}


class QRStructureTests(unittest.TestCase):
    def test_supported_versions_have_complete_data_paths(self) -> None:
        for version, (size, total_codewords, remainder_bits) in EXPECTED_LAYOUTS.items():
            with self.subTest(version=version):
                activate_search_version(version)
                self.assertEqual(QR_SPECS[version].grid_size, size)
                self.assertEqual(len(CODEWORD_INDEX_BY_CELL), total_codewords * 8)
                self.assertEqual(len(DATA_COORDINATES), total_codewords * 8 + remainder_bits)
                self.assertEqual(set(CODEWORD_INDEX_BY_CELL.values()), set(range(total_codewords)))
                self.assertTrue(all(0 <= row < size and 0 <= col < size for row, col in INVARIANTS))

    def test_error_correction_layout_totals(self) -> None:
        expected_data = {
            1: {"L": 19, "M": 16, "Q": 13, "H": 9},
            2: {"L": 34, "M": 28, "Q": 22, "H": 16},
            3: {"L": 55, "M": 44, "Q": 34, "H": 26},
            4: {"L": 80, "M": 64, "Q": 48, "H": 36},
        }
        level_bits = {"M": 0, "L": 8, "H": 16, "Q": 24}
        for version, spec in QR_SPECS.items():
            activate_search_version(version)
            for level, bits in level_bits.items():
                with self.subTest(version=version, level=level):
                    description = describe_format(bits)
                    self.assertEqual(description.total_codewords, spec.total_codewords)
                    self.assertEqual(description.data_codewords, expected_data[version][level])

    def test_interleaving_round_trip_without_ecc(self) -> None:
        activate_search_version(4)
        description = describe_format(16)  # Version 4-H: four RS blocks.
        blocks = [bytes([index] * total) for index, (total, _data) in enumerate(description.block_layout)]
        stream = interleave_blocks(blocks, description)
        self.assertEqual(len(stream), description.total_codewords)


class VersionDetectionTests(unittest.TestCase):
    def test_detects_versions_from_invariant_patterns(self) -> None:
        module_size = 10
        for version, spec in QR_SPECS.items():
            with self.subTest(version=version):
                image = Image.new("L", (spec.grid_size * module_size,) * 2, 255)
                draw = ImageDraw.Draw(image)
                for (row, col), value in invariant_cells(spec).items():
                    if value:
                        draw.rectangle(
                            (
                                col * module_size,
                                row * module_size,
                                (col + 1) * module_size - 1,
                                (row + 1) * module_size - 1,
                            ),
                            fill=0,
                        )
                detected, scores = detect_qr_version(image, threshold=128, margin=1)
                self.assertEqual(detected, version)
                self.assertGreater(scores[version], 0.95)


class ProjectTests(unittest.TestCase):
    def test_project_round_trip_preserves_qr_version(self) -> None:
        project = Project(
            qr_version=4,
            alignment_history=[{
                "quad": [[0.02, 0.01], [0.98, 0.03], [0.97, 0.99], [0.01, 0.96]],
                "anchors": [],
            }],
        )
        project.set_manual(30, 30, 1)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "session.qrproj.json"
            project.save(path)
            restored = Project.load(path)
            self.assertEqual(restored.qr_version, 4)
            self.assertEqual(restored.alignment_history, project.alignment_history)
            self.assertEqual(restored.manual_cells(), {(30, 30): 1})
            self.assertFalse(path.with_suffix(path.suffix + ".tmp").exists())

    def test_version_specific_probability_dimensions_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            path.write_text(json.dumps({"qr_version": 1, "probabilities": [[0.5] * 25] * 25}), encoding="utf-8")
            with self.assertRaises(ValueError):
                Project.load(path)


class OptimizationTests(unittest.TestCase):
    def test_threshold_and_margin_change_cell_probabilities(self) -> None:
        activate_search_version(1)
        size = 210
        gradient = Image.new("L", (size, size))
        gradient.putdata([x * 255 // (size - 1) for _y in range(size) for x in range(size)])
        low_threshold = analyze_cells(gradient, threshold=70, margin=1, module_count=21)
        high_threshold = analyze_cells(gradient, threshold=190, margin=1, module_count=21)
        self.assertNotEqual(low_threshold, high_threshold)

        bordered = Image.new("L", (size, size), 255)
        draw = ImageDraw.Draw(bordered)
        for row in range(21):
            for col in range(21):
                left, top = col * 10, row * 10
                draw.rectangle((left, top, left + 9, top + 9), outline=0, width=2)
        full_cell = analyze_cells(bordered, threshold=128, margin=0, module_count=21)
        center_only = analyze_cells(bordered, threshold=128, margin=3, module_count=21)
        self.assertNotEqual(full_cell, center_only)

    def test_intelligent_sampling_candidates_are_bounded_and_unique(self) -> None:
        candidates = intelligent_sampling_candidates(3, 0)
        self.assertEqual(candidates[0], (3, 0))
        self.assertEqual(len(candidates), len(set(candidates)))
        self.assertTrue(all(0 <= threshold <= 255 and 0 <= margin <= 8 for threshold, margin in candidates))
        self.assertGreater(len(candidates), 4)

    def test_anchor_influence_fades_without_a_hard_disc(self) -> None:
        vectors = [(100.0, 100.0, 30.0, -20.0, 80.0)]
        center = _anchor_displacement_at(100.0, 100.0, vectors)
        halfway = _anchor_displacement_at(140.0, 100.0, vectors)
        near_edge = _anchor_displacement_at(179.0, 100.0, vectors)
        outside = _anchor_displacement_at(181.0, 100.0, vectors)
        self.assertEqual(center, (30.0, -20.0))
        self.assertGreater(halfway[0], near_edge[0])
        self.assertGreater(near_edge[0], 0.0)
        self.assertLess(near_edge[0], 0.001)
        self.assertEqual(outside, (0.0, 0.0))

    def test_optimizers_honor_cancellation(self) -> None:
        activate_search_version(2)
        image = Image.new("RGB", (25, 25), "white")
        quad = [(0.0, 0.0), (24.0, 0.0), (24.0, 24.0), (0.0, 24.0)]
        stop = Event()
        stop.set()
        self.assertTrue(optimize_tonal_settings(image, 25, quad, stop_event=stop)[-1])
        self.assertTrue(
            optimize_sampling_settings(image, 25, quad, 1.0, 1.0, False, 128, 3, stop_event=stop)[-1]
        )


@unittest.skipUnless(importlib.util.find_spec("reedsolo"), "reedsolo non installé")
class ReedSolomonTests(unittest.TestCase):
    def test_all_supported_block_layouts_correct_one_error_per_block(self) -> None:
        level_bits = {"M": 0, "L": 8, "H": 16, "Q": 24}
        for version in QR_SPECS:
            activate_search_version(version)
            for level, bits in level_bits.items():
                with self.subTest(version=version, level=level):
                    description = describe_format(bits)
                    data = bytes((index * 17 + version) % 256 for index in range(description.data_codewords))
                    encoded = bytearray(encode_interleaved_data(data, description))
                    # Data bytes are interleaved block by block at the start.
                    for block_index in range(len(description.block_layout)):
                        encoded[block_index] ^= 0x5A
                    decoded, corrected, positions = decode_interleaved(encoded, description)
                    self.assertEqual(decoded, data)
                    self.assertEqual(corrected, encode_interleaved_data(data, description))
                    self.assertEqual(len(positions), len(description.block_layout))


@unittest.skipUnless(importlib.util.find_spec("qrcode"), "qrcode non installé")
class EndToEndDecodeTests(unittest.TestCase):
    def test_real_qr_matrices_for_every_version_and_ecc_level(self) -> None:
        import qrcode
        from qrcode.constants import ERROR_CORRECT_H, ERROR_CORRECT_L, ERROR_CORRECT_M, ERROR_CORRECT_Q

        levels = {
            "L": ERROR_CORRECT_L,
            "M": ERROR_CORRECT_M,
            "Q": ERROR_CORRECT_Q,
            "H": ERROR_CORRECT_H,
        }
        for version in QR_SPECS:
            for label, level in levels.items():
                with self.subTest(version=version, level=label):
                    payload = f"V{version}{label}"
                    qr = qrcode.QRCode(
                        version=version,
                        error_correction=level,
                        box_size=1,
                        border=0,
                        mask_pattern=0,
                    )
                    qr.add_data(payload, optimize=0)
                    qr.make(fit=False)
                    probabilities = [[0.99 if cell else 0.01 for cell in row] for row in qr.get_matrix()]
                    activate_search_version(version)
                    result, _information, status = smart_decode(probabilities, {}, (level << 3) | 0)
                    self.assertIsNotNone(result, status)
                    self.assertEqual(result.payload.text, payload)


if __name__ == "__main__":
    unittest.main()
