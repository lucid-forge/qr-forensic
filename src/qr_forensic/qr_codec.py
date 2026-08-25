from __future__ import annotations

from dataclasses import dataclass
from itertools import combinations
from threading import Event
from time import sleep
from typing import Callable, Iterable

from .decoder import DecodeResult

from .qr_structure import (
    FORMAT_CELL_SET,
    INVARIANTS,
    active_spec,
    apply_format,
    grid_size,
    make_matrix,
    set_active_version,
)

ALPHANUMERIC = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ $%*+-./:"

ECC_LEVELS = {0: "M", 1: "L", 2: "H", 3: "Q"}


@dataclass(frozen=True)
class FormatDescription:
    version: int
    data_bits: int
    ecc_level: str
    mask: int
    data_codewords: int
    ecc_codewords: int
    block_layout: tuple[tuple[int, int], ...]

    @property
    def total_codewords(self) -> int:
        return sum(total for total, _data in self.block_layout)

    @property
    def ecc_per_block(self) -> int:
        values = {total - data for total, data in self.block_layout}
        if len(values) != 1:
            raise ValueError("Les blocs Reed–Solomon n’ont pas une longueur ECC homogène.")
        return values.pop()


@dataclass(frozen=True)
class CodewordInfo:
    index: int
    value: int
    confidence: float
    coordinates: tuple[tuple[int, int], ...]
    is_ecc: bool


@dataclass(frozen=True)
class Payload:
    text: str
    raw_bytes: bytes
    mode_names: tuple[str, ...]
    encoding_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class SmartDecodeResult:
    payload: Payload
    format: FormatDescription
    erased_positions: tuple[int, ...]
    corrected_positions: tuple[int, ...]
    trials: int
    matrix: list[list[int]]
    corrected_codewords: bytes
    mean_confidence: float = 0.0
    flipped_bits: tuple[tuple[int, int], ...] = ()
    validation_checks: tuple[str, ...] = ()


def describe_format(data_bits: int) -> FormatDescription:
    if not 0 <= data_bits < 32:
        raise ValueError(f"Invalid QR format data: {data_bits}")
    ecc_bits = (data_bits >> 3) & 0b11
    mask = data_bits & 0b111
    level = ECC_LEVELS[ecc_bits]
    spec = active_spec()
    layout = spec.expanded_blocks(level)
    data_count = sum(data for _total, data in layout)
    ecc_count = sum(total - data for total, data in layout)
    return FormatDescription(spec.version, data_bits, level, mask, data_count, ecc_count, layout)


def mask_applies(mask: int, row: int, col: int) -> bool:
    if mask == 0:
        return (row + col) % 2 == 0
    if mask == 1:
        return row % 2 == 0
    if mask == 2:
        return col % 3 == 0
    if mask == 3:
        return (row + col) % 3 == 0
    if mask == 4:
        return (row // 2 + col // 3) % 2 == 0
    if mask == 5:
        return (row * col) % 2 + (row * col) % 3 == 0
    if mask == 6:
        return ((row * col) % 2 + (row * col) % 3) % 2 == 0
    if mask == 7:
        return ((row + col) % 2 + (row * col) % 3) % 2 == 0
    raise ValueError(f"Invalid mask: {mask}")


def data_coordinates() -> list[tuple[int, int]]:
    function_cells = set(INVARIANTS) | FORMAT_CELL_SET
    coordinates: list[tuple[int, int]] = []
    size = grid_size()
    right = size - 1
    upward = True
    while right >= 1:
        if right == 6:
            right -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for row in rows:
            for col in (right, right - 1):
                if (row, col) not in function_cells:
                    coordinates.append((row, col))
        upward = not upward
        right -= 2
    return coordinates


DATA_COORDINATES: list[tuple[int, int]] = []
CODEWORD_COORDINATES: list[tuple[tuple[int, int], ...]] = []
CODEWORD_INDEX_BY_CELL: dict[tuple[int, int], int] = {}


def refresh_layout() -> None:
    DATA_COORDINATES.clear()
    DATA_COORDINATES.extend(data_coordinates())
    CODEWORD_COORDINATES.clear()
    CODEWORD_COORDINATES.extend(
        tuple(DATA_COORDINATES[index * 8:(index + 1) * 8])
        for index in range(active_spec().total_codewords)
    )
    CODEWORD_INDEX_BY_CELL.clear()
    CODEWORD_INDEX_BY_CELL.update(
        (coordinate, index)
        for index, coordinates in enumerate(CODEWORD_COORDINATES)
        for coordinate in coordinates
    )


def activate_version(version: int) -> None:
    set_active_version(version)
    refresh_layout()


refresh_layout()


def unmasked_matrix(matrix: list[list[int]], mask: int) -> list[list[int]]:
    result = [row[:] for row in matrix]
    for row, col in DATA_COORDINATES:
        if mask_applies(mask, row, col):
            result[row][col] ^= 1
    return result


def extract_codewords(
    matrix: list[list[int]],
    probabilities: list[list[float]],
    format_bits: int,
) -> tuple[bytes, list[CodewordInfo], list[list[int]]]:
    description = describe_format(format_bits)
    normalized = apply_format(matrix, format_bits)
    unmasked = unmasked_matrix(normalized, description.mask)
    values = bytearray()
    information: list[CodewordInfo] = []
    for index, coordinates in enumerate(CODEWORD_COORDINATES):
        value = 0
        bit_confidences = []
        for row, col in coordinates:
            value = (value << 1) | unmasked[row][col]
            bit_confidences.append(abs(probabilities[row][col] - 0.5) * 2.0)
        values.append(value)
        # The weakest bit is the useful soft-decision signal for an entire byte.
        confidence = min(bit_confidences) if bit_confidences else 0.0
        information.append(
            CodewordInfo(
                index=index,
                value=value,
                confidence=confidence,
                coordinates=tuple(coordinates),
                is_ecc=index >= description.data_codewords,
            )
        )
    return bytes(values), information, unmasked


def matrix_with_codewords(
    matrix: list[list[int]],
    corrected_codewords: bytes,
    format_bits: int,
) -> list[list[int]]:
    """Write corrected, unmasked codeword bits back into a QR matrix."""
    total_codewords = active_spec().total_codewords
    if len(corrected_codewords) < total_codewords:
        raise ValueError(f"La matrice QR version {active_spec().version} exige {total_codewords} codewords")
    description = describe_format(format_bits)
    result = apply_format(matrix, format_bits)
    for index, coordinates in enumerate(CODEWORD_COORDINATES):
        value = corrected_codewords[index]
        for bit_index, (row, col) in enumerate(coordinates):
            bit = (value >> (7 - bit_index)) & 1
            result[row][col] = bit ^ int(mask_applies(description.mask, row, col))
    for row, col in DATA_COORDINATES[total_codewords * 8:]:
        result[row][col] = int(mask_applies(description.mask, row, col))
    return result


def interleaved_index_map(description: FormatDescription) -> list[tuple[int, int]]:
    mapping: list[tuple[int, int]] = []
    max_data = max(data for _total, data in description.block_layout)
    for local_index in range(max_data):
        for block_index, (_total, data) in enumerate(description.block_layout):
            if local_index < data:
                mapping.append((block_index, local_index))
    max_ecc = max(total - data for total, data in description.block_layout)
    for ecc_index in range(max_ecc):
        for block_index, (total, data) in enumerate(description.block_layout):
            if ecc_index < total - data:
                mapping.append((block_index, data + ecc_index))
    return mapping


def deinterleave_codewords(
    codewords: bytes | bytearray,
    description: FormatDescription,
) -> list[bytearray]:
    mapping = interleaved_index_map(description)
    if len(codewords) < len(mapping):
        raise ValueError("Flux de codewords tronqué")
    blocks = [bytearray(total) for total, _data in description.block_layout]
    for raw_index, (block_index, local_index) in enumerate(mapping):
        blocks[block_index][local_index] = codewords[raw_index]
    return blocks


def interleave_blocks(blocks: Iterable[bytes | bytearray], description: FormatDescription) -> bytes:
    block_list = list(blocks)
    return bytes(block_list[block_index][local_index] for block_index, local_index in interleaved_index_map(description))


def encode_interleaved_data(data: bytes, description: FormatDescription) -> bytes:
    from reedsolo import RSCodec

    blocks = []
    offset = 0
    for total, data_count in description.block_layout:
        payload = data[offset:offset + data_count]
        if len(payload) != data_count:
            raise ValueError("Données QR tronquées avant encodage Reed–Solomon")
        blocks.append(bytes(RSCodec(total - data_count).encode(payload)))
        offset += data_count
    if offset != len(data):
        raise ValueError("Données QR excédentaires avant encodage Reed–Solomon")
    return interleave_blocks(blocks, description)


def decode_interleaved(
    codewords: bytes | bytearray,
    description: FormatDescription,
    erase_positions: Iterable[int] = (),
) -> tuple[bytes, bytes, tuple[int, ...]]:
    from reedsolo import RSCodec

    blocks = deinterleave_codewords(codewords, description)
    mapping = interleaved_index_map(description)
    reverse = {(block, local): raw for raw, (block, local) in enumerate(mapping)}
    erasures_by_block: dict[int, list[int]] = {}
    for raw_index in erase_positions:
        if 0 <= raw_index < len(mapping):
            block_index, local_index = mapping[raw_index]
            erasures_by_block.setdefault(block_index, []).append(local_index)

    data_parts: list[bytes] = []
    corrected_blocks: list[bytes] = []
    corrected_raw_positions: set[int] = set()
    for block_index, (block, (total, data_count)) in enumerate(zip(blocks, description.block_layout)):
        decoded, corrected, corrected_positions = RSCodec(total - data_count).decode(
            block,
            erase_pos=erasures_by_block.get(block_index, []),
        )
        data_parts.append(bytes(decoded[:data_count]))
        corrected_blocks.append(bytes(corrected))
        corrected_raw_positions.update(
            reverse[(block_index, int(local_index))]
            for local_index in corrected_positions
            if (block_index, int(local_index)) in reverse
        )
    return b"".join(data_parts), interleave_blocks(corrected_blocks, description), tuple(sorted(corrected_raw_positions))


class BitReader:
    def __init__(self, data: bytes):
        self.data = data
        self.position = 0

    @property
    def remaining(self) -> int:
        return len(self.data) * 8 - self.position

    def read(self, count: int) -> int:
        if count < 0 or self.remaining < count:
            raise ValueError("Truncated QR payload")
        value = 0
        for _ in range(count):
            byte = self.data[self.position // 8]
            bit = (byte >> (7 - self.position % 8)) & 1
            value = (value << 1) | bit
            self.position += 1
        return value


def _read_eci(reader: BitReader) -> int:
    first = reader.read(8)
    if first & 0x80 == 0:
        return first & 0x7F
    if first & 0xC0 == 0x80:
        return ((first & 0x3F) << 8) | reader.read(8)
    if first & 0xE0 == 0xC0:
        return ((first & 0x1F) << 16) | reader.read(16)
    raise ValueError("Invalid ECI designator")


def parse_payload(data: bytes) -> Payload:
    reader = BitReader(data)
    segments: list[str] = []
    raw = bytearray()
    mode_names: list[str] = []
    encoding_names: list[str] = []
    data_segments = 0
    encoding = "utf-8"
    terminator_found = False
    while reader.remaining >= 4:
        mode = reader.read(4)
        if mode == 0:
            terminator_found = True
            break
        if mode == 7:  # ECI
            assignment = _read_eci(reader)
            encoding = {3: "iso-8859-1", 20: "shift_jis", 26: "utf-8"}.get(assignment, "utf-8")
            mode_names.append(f"ECI {assignment}")
            encoding_names.append(encoding)
            continue
        if mode == 1:  # Numeric
            count = reader.read(10)
            output = []
            while count >= 3:
                value = reader.read(10)
                if value >= 1000:
                    raise ValueError("Invalid numeric triplet")
                output.append(f"{value:03d}")
                count -= 3
            if count == 2:
                value = reader.read(7)
                if value >= 100:
                    raise ValueError("Invalid numeric pair")
                output.append(f"{value:02d}")
            elif count == 1:
                value = reader.read(4)
                if value >= 10:
                    raise ValueError("Invalid numeric digit")
                output.append(str(value))
            text = "".join(output)
            segments.append(text)
            raw.extend(text.encode("ascii"))
            mode_names.append("numérique")
            data_segments += 1
            continue
        if mode == 2:  # Alphanumeric
            count = reader.read(9)
            output = []
            while count >= 2:
                value = reader.read(11)
                if value >= 45 * 45:
                    raise ValueError("Invalid alphanumeric pair")
                output.extend((ALPHANUMERIC[value // 45], ALPHANUMERIC[value % 45]))
                count -= 2
            if count:
                value = reader.read(6)
                if value >= 45:
                    raise ValueError("Invalid alphanumeric character")
                output.append(ALPHANUMERIC[value])
            text = "".join(output)
            segments.append(text)
            raw.extend(text.encode("ascii"))
            mode_names.append("alphanumérique")
            data_segments += 1
            continue
        if mode == 4:  # Byte
            count = reader.read(8)
            chunk = bytes(reader.read(8) for _ in range(count))
            raw.extend(chunk)
            try:
                segments.append(chunk.decode(encoding))
            except UnicodeDecodeError:
                segments.append(chunk.decode("latin-1"))
            mode_names.append("octets")
            data_segments += 1
            continue
        raise ValueError(f"Unsupported QR mode: {mode:04b}")
    if data_segments == 0:
        raise ValueError("No QR payload segment")
    _validate_qr_padding(reader, terminator_found)
    return Payload("".join(segments), bytes(raw), tuple(mode_names), tuple(encoding_names))


def _validate_qr_padding(reader: BitReader, terminator_found: bool) -> None:
    """Validate terminator alignment and the mandatory EC/11 QR pad bytes."""
    if not terminator_found:
        # A full-capacity payload may have fewer than four terminator bits.
        while reader.remaining:
            if reader.read(1):
                raise ValueError("Invalid truncated QR terminator")
        return

    alignment_bits = (-reader.position) % 8
    for _ in range(min(alignment_bits, reader.remaining)):
        if reader.read(1):
            raise ValueError("Non-zero QR byte-alignment padding")
    if reader.remaining % 8:
        raise ValueError("Misaligned QR padding")
    expected = 0xEC
    while reader.remaining:
        if reader.read(8) != expected:
            raise ValueError("Invalid QR EC/11 padding sequence")
        expected = 0x11 if expected == 0xEC else 0xEC


def _erasure_candidates(information: list[CodewordInfo], maximum: int) -> Iterable[tuple[int, ...]]:
    ranked = [item.index for item in sorted(information, key=lambda item: item.confidence)]
    yield ()
    for count in range(1, min(maximum, len(ranked)) + 1):
        yield tuple(ranked[:count])

    # Chase-style bounded search around the least reliable bytes.
    pool = ranked[: min(len(ranked), maximum + 4, 14)]
    emitted = {tuple(ranked[:count]) for count in range(0, min(maximum, len(ranked)) + 1)}
    for count in range(1, min(maximum, 6, len(pool)) + 1):
        for candidate in combinations(pool, count):
            if candidate not in emitted:
                emitted.add(candidate)
                yield candidate


def _syndrome_positions(codewords: bytes, description: FormatDescription) -> set[int]:
    """Locate likely bad codewords when the current syndrome is solvable."""
    try:
        from reedsolo import rs_calc_syndromes, rs_find_error_locator, rs_find_errors

        blocks = deinterleave_codewords(codewords, description)
        reverse = {
            (block, local): raw
            for raw, (block, local) in enumerate(interleaved_index_map(description))
        }
        suspects: set[int] = set()
        for block_index, (block, (total, data_count)) in enumerate(zip(blocks, description.block_layout)):
            ecc_count = total - data_count
            syndromes = rs_calc_syndromes(block, ecc_count)
            if not any(syndromes):
                continue
            locator = rs_find_error_locator(syndromes, ecc_count)
            suspects.update(
                reverse[(block_index, int(local))]
                for local in rs_find_errors(locator[::-1], len(block))
                if (block_index, int(local)) in reverse
            )
        return suspects
    except Exception:
        # Above the ordinary RS error radius the locator may not exist. Chase
        # remains useful and falls back to soft bit confidence in that case.
        return set()


def _least_reliable_bits(
    probabilities: list[list[float]],
    information: list[CodewordInfo],
    suspect_positions: set[int],
    maximum: int = 14,
) -> list[tuple[int, int]]:
    ranked: list[tuple[int, float, int, int]] = []
    for item in information:
        for bit_index, (row, col) in enumerate(item.coordinates):
            confidence = abs(probabilities[row][col] - 0.5) * 2.0
            ranked.append((0 if item.index in suspect_positions else 1, confidence, item.index, bit_index))
    ranked.sort()
    return [(codeword, bit_index) for _suspect, _confidence, codeword, bit_index in ranked[:maximum]]


def _chase_gmd_candidates(
    information: list[CodewordInfo],
    probabilities: list[list[float]],
    codewords: bytes,
    description: FormatDescription,
) -> Iterable[tuple[tuple[tuple[int, int], ...], tuple[int, ...]]]:
    """Generate bounded Chase bit hypotheses interleaved with GMD erasures."""
    ranked_codewords = [item.index for item in sorted(information, key=lambda item: item.confidence)]
    ecc_codewords = description.ecc_codewords
    suspects = _syndrome_positions(codewords, description)
    bits = _least_reliable_bits(probabilities, information, suspects)
    emitted: set[tuple[tuple[tuple[int, int], ...], tuple[int, ...]]] = set()

    def emit(flips=(), erasures=()):
        normalized_flips = tuple(sorted(flips))
        flipped_codewords = {codeword for codeword, _bit in normalized_flips}
        normalized_erasures = tuple(index for index in erasures if index not in flipped_codewords)
        key = normalized_flips, normalized_erasures
        if key in emitted:
            return None
        emitted.add(key)
        return key

    direct = emit()
    if direct:
        yield direct

    # Interleave GMD prefix erasures and Chase decisions. Useful one-bit
    # hypotheses are therefore reached even with the small early-stage budgets.
    for depth in range(1, min(ecc_codewords, len(ranked_codewords)) + 1):
        erasures = tuple(ranked_codewords[:depth])
        candidate = emit((), erasures)
        if candidate:
            yield candidate
        if depth <= len(bits):
            flip = (bits[depth - 1],)
            candidate = emit(flip, ())
            if candidate:
                yield candidate
            candidate = emit(flip, tuple(ranked_codewords[: min(depth, 4)]))
            if candidate:
                yield candidate

    # Chase-2/3 covers crossed hard decisions while remaining tightly bounded.
    for count, pool_size in ((2, 12), (3, 8)):
        for flips in combinations(bits[:pool_size], count):
            candidate = emit(flips, ())
            if candidate:
                yield candidate

    # Preserve the broader legacy erasure search as a final fallback.
    for erasures in _erasure_candidates(information, ecc_codewords):
        candidate = emit((), erasures)
        if candidate:
            yield candidate


def smart_decode(
    probabilities: list[list[float]],
    manual: dict[tuple[int, int], int],
    format_bits: int,
    max_trials: int = 5000,
    stop_event: Event | None = None,
    accept_binary: bool = False,
    continue_after_results: bool = False,
    candidate_callback: Callable[[SmartDecodeResult], None] | None = None,
    start_trial: int = 0,
    trial_callback: Callable[[int, tuple[tuple[int, int], ...], tuple[int, ...]], None] | None = None,
) -> tuple[SmartDecodeResult | None, list[CodewordInfo], str]:
    try:
        from reedsolo import ReedSolomonError
    except ImportError:
        return None, [], "La dépendance reedsolo n’est pas installée."

    adjusted = [row[:] for row in probabilities]
    for (row, col), value in manual.items():
        adjusted[row][col] = float(value)
    for (row, col), value in INVARIANTS.items():
        adjusted[row][col] = float(value)

    matrix = make_matrix(adjusted, manual)
    matrix = apply_format(matrix, format_bits)
    codewords, information, _ = extract_codewords(matrix, adjusted, format_bits)
    description = describe_format(format_bits)
    trials = 0
    last_error = "Aucune combinaison d’effacements valide."
    best_result: SmartDecodeResult | None = None
    best_score = -1.0
    candidate_count = 0
    binary_count = 0
    chase_trials = 0
    seen: set[tuple[bytes, bytes]] = set()

    for flips, erasures in _chase_gmd_candidates(
        information,
        adjusted,
        codewords,
        description,
    ):
        if stop_event and stop_event.is_set():
            return best_result, information, f"Recherche arrêtée après {trials:,} essais RS."
        if trials >= max_trials:
            break
        trials += 1
        if trials <= max(0, start_trial):
            continue
        if trials % 8 == 0:
            # reedsolo is pure Python. Explicitly yield the GIL occasionally so
            # Tk can repaint and process the Stop button during deep Chase runs.
            sleep(0.001)
        if trial_callback and (trials == 1 or trials % 8 == 0):
            trial_callback(trials, tuple(flips), tuple(erasures))
        chase_trials += int(bool(flips))
        try:
            candidate_codewords = bytearray(codewords)
            for codeword_index, bit_index in flips:
                candidate_codewords[codeword_index] ^= 1 << (7 - bit_index)
            decoded_bytes, corrected_bytes, corrected_positions = decode_interleaved(
                candidate_codewords,
                description,
                erase_positions=erasures,
            )
            payload = parse_payload(decoded_bytes)
            reencoded = encode_interleaved_data(decoded_bytes, description)
            if reencoded != corrected_bytes:
                raise ValueError("Reed–Solomon re-encoding mismatch")
            corrected_matrix = matrix_with_codewords(matrix, corrected_bytes, format_bits)
            extracted_again, _verified_information, _verified_unmasked = extract_codewords(
                corrected_matrix,
                adjusted,
                format_bits,
            )
            if extracted_again != corrected_bytes:
                raise ValueError("Corrected matrix/codeword mismatch")
            result = SmartDecodeResult(
                payload=payload,
                format=description,
                erased_positions=tuple(erasures),
                corrected_positions=corrected_positions,
                trials=trials,
                matrix=corrected_matrix,
                corrected_codewords=corrected_bytes,
                mean_confidence=(
                    sum(item.confidence for item in information) / len(information)
                    if information else 0.0
                ),
                flipped_bits=tuple(flips),
                validation_checks=(
                    "format BCH normalisé et bits de reste",
                    "modes et longueurs",
                    "terminateur et padding EC/11",
                    "parité Reed–Solomon ré-encodée",
                    "matrice/codewords cohérents",
                ),
            )
            key = (payload.raw_bytes, corrected_bytes)
            if key in seen:
                continue
            seen.add(key)
            candidate_count += 1
            assessment = DecodeResult(
                payload.text,
                payload.raw_bytes,
                encoding_hint=payload.encoding_names[-1] if payload.encoding_names else None,
            ).assessment
            binary_count += int(not assessment.plausible)
            if candidate_callback:
                candidate_callback(result)
            if assessment.plausible or accept_binary:
                if assessment.score > best_score:
                    best_result, best_score = result, assessment.score
                if not continue_after_results:
                    return result, information, "Décodage Reed–Solomon valide."
        except (ReedSolomonError, ValueError, IndexError) as error:
            last_error = str(error)
    if best_result:
        return (
            best_result,
            information,
            f"{candidate_count} candidat(s) unique(s), dont {binary_count} binaire(s) "
            f"({chase_trials} hypothèse(s) Chase testée(s)).",
        )
    if candidate_count:
        return (
            None,
            information,
            f"{candidate_count} candidat(s) binaire(s) conservé(s), aucun texte plausible.",
        )
    return None, information, (
        f"Échec après {trials:,} essais RS, dont {chase_trials:,} hypothèse(s) Chase : {last_error}"
    )
