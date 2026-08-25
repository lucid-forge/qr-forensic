from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from dataclasses import dataclass, field
from threading import Event
from typing import Callable

from .decoder import DecodeResult, decode_matrix
from .qr_codec import (
    CODEWORD_COORDINATES,
    FormatDescription,
    activate_version,
    decode_interleaved,
    describe_format,
    extract_codewords,
    matrix_with_codewords,
    parse_payload,
)
from .qr_structure import (
    FORMAT_CELL_SET,
    INVARIANTS,
    apply_format,
    make_matrix,
    rank_formats,
)
from .qr_spec import version_from_grid_size


@dataclass
class SearchOutcome:
    result: DecodeResult | None
    matrix: list[list[int]] | None
    attempts: int
    tested_variants: int
    variable_cells: list[tuple[int, int]]
    stopped: bool = False
    result_count: int = 0
    binary_count: int = 0
    next_variant: int = 0


@dataclass
class AttemptSnapshot:
    attempt: int
    variant: int
    total_variants: int
    format_bits: int | None
    status: str
    matrix: list[list[int]]
    payload_preview: str = ""
    raw_hex: str = ""
    plausibility: float = 0.0
    corrected_count: int = 0
    confidence: float = 0.0
    format_match: float = 0.0
    parameters: dict[str, object] = field(default_factory=dict)


ProgressCallback = Callable[[int, int, int], None]
AttemptCallback = Callable[[AttemptSnapshot], None]
CheckpointCallback = Callable[[int, int], None]


CODEWORD_BIT_BY_CELL = {
    coordinate: (codeword_index, 1 << (7 - bit_index))
    for codeword_index, coordinates in enumerate(CODEWORD_COORDINATES)
    for bit_index, coordinate in enumerate(coordinates)
}


def activate_search_version(version: int) -> None:
    activate_version(version)
    CODEWORD_BIT_BY_CELL.clear()
    CODEWORD_BIT_BY_CELL.update(
        (coordinate, (codeword_index, 1 << (7 - bit_index)))
        for codeword_index, coordinates in enumerate(CODEWORD_COORDINATES)
        for bit_index, coordinate in enumerate(coordinates)
    )


def select_variable_cells(
    probabilities: list[list[float]],
    manual: dict[tuple[int, int], int],
    variable_limit: int,
) -> list[tuple[int, int]]:
    """Select uncertain modules while spreading early choices across codewords."""
    grouped: dict[int, list[tuple[float, int, int]]] = {}
    for (row, col), (codeword_index, _bit_mask) in CODEWORD_BIT_BY_CELL.items():
        cell = (row, col)
        if cell in INVARIANTS or cell in FORMAT_CELL_SET or cell in manual:
            continue
        grouped.setdefault(codeword_index, []).append(
            (abs(probabilities[row][col] - 0.5), row, col)
        )
    groups = []
    for codeword_index, cells in grouped.items():
        cells.sort()
        # The weakest bit drives byte reliability; the short average stabilizes ties.
        sample = cells[: min(3, len(cells))]
        score = (cells[0][0], sum(item[0] for item in sample) / len(sample), codeword_index)
        groups.append((score, cells))
    groups.sort(key=lambda item: item[0])

    selected: list[tuple[int, int]] = []
    depth = 0
    while len(selected) < max(0, variable_limit):
        added = False
        for _score, cells in groups:
            if depth < len(cells):
                _, row, col = cells[depth]
                selected.append((row, col))
                added = True
                if len(selected) >= variable_limit:
                    break
        if not added:
            break
        depth += 1
    return selected


@dataclass
class _FastFormatState:
    format_bits: int
    matrix: list[list[int]]
    codewords: bytearray
    description: FormatDescription | None
    confidence: float


@dataclass
class _ChunkOutcome:
    result: DecodeResult | None
    matrix: list[list[int]] | None
    attempts: int
    tested_variants: int
    last_matrix: list[list[int]] | None
    last_format: int | None
    hits: list[tuple[int, int, int, DecodeResult, list[list[int]]]]


def _accepted(result: DecodeResult, accept_binary: bool) -> bool:
    return result.assessment.plausible or accept_binary


def _result_status(result: DecodeResult, accept_binary: bool) -> str:
    if result.assessment.plausible:
        return "texte plausible"
    return "binaire accepté" if accept_binary else "binaire ignoré"


def _decode_codewords(state: _FastFormatState) -> DecodeResult | None:
    """Validate one QR candidate without rasterizing it for an image decoder."""
    try:
        if state.description is None:
            return None
        data, _corrected, positions = decode_interleaved(state.codewords, state.description)
        payload = parse_payload(data)
        return DecodeResult(
            payload.text,
            payload.raw_bytes,
            "QR Code (Reed–Solomon direct)",
            len(positions),
            state.confidence,
            state.format_bits,
            encoding_hint=payload.encoding_names[-1] if payload.encoding_names else None,
        )
    except Exception as error:
        # reedsolo exposes different exception classes across releases. Avoid a
        # costly import and only suppress expected invalid-candidate failures.
        if error.__class__.__module__.startswith("reedsolo") or isinstance(error, (ValueError, IndexError)):
            return None
        raise


def _corrected_matrix_or_current(state: _FastFormatState) -> list[list[int]]:
    """Materialize Reed–Solomon corrections for export after a validated hit."""
    try:
        if state.description is None:
            return [row[:] for row in state.matrix]
        _decoded, corrected, _positions = decode_interleaved(state.codewords, state.description)
        return matrix_with_codewords(state.matrix, bytes(corrected), state.format_bits)
    except Exception:
        return [row[:] for row in state.matrix]


def _make_fast_states(
    base: list[list[int]],
    probabilities: list[list[float]],
    formats: list[int],
) -> list[_FastFormatState]:
    states = []
    for format_bits in formats:
        matrix = apply_format(base, format_bits)
        description = describe_format(format_bits)
        codewords, _information, _unmasked = extract_codewords(matrix, probabilities, format_bits)
        states.append(
            _FastFormatState(
                format_bits,
                matrix,
                bytearray(codewords),
                description,
                sum(item.confidence for item in _information) / len(_information) if _information else 0.0,
            )
        )
    return states


def _search_chunk(
    version: int,
    base: list[list[int]],
    probabilities: list[list[float]],
    formats: list[int],
    variable_cells: list[tuple[int, int]],
    start: int,
    end: int,
    accept_binary: bool,
    continue_after_results: bool,
) -> _ChunkOutcome:
    """Search an independent Gray-code interval inside a worker process."""
    activate_search_version(version)
    states = _make_fast_states(base, probabilities, formats)
    initial_gray = start ^ (start >> 1)
    for bit_index, (row, col) in enumerate(variable_cells):
        if initial_gray & (1 << bit_index):
            codeword_index, bit_mask = CODEWORD_BIT_BY_CELL[(row, col)]
            for state in states:
                state.matrix[row][col] ^= 1
                state.codewords[codeword_index] ^= bit_mask

    previous_gray = initial_gray
    attempts = 0
    best_result: DecodeResult | None = None
    best_matrix: list[list[int]] | None = None
    best_score = -1.0
    hits: list[tuple[int, int, int, DecodeResult, list[list[int]]]] = []
    for variant in range(start, end):
        gray = variant ^ (variant >> 1)
        if variant > start:
            changed = gray ^ previous_gray
            bit_index = (changed & -changed).bit_length() - 1
            row, col = variable_cells[bit_index]
            codeword_index, bit_mask = CODEWORD_BIT_BY_CELL[(row, col)]
            for state in states:
                state.matrix[row][col] ^= 1
                state.codewords[codeword_index] ^= bit_mask
        previous_gray = gray
        for state in states:
            result = _decode_codewords(state)
            attempts += 1
            if result:
                corrected_matrix = _corrected_matrix_or_current(state)
                hits.append((attempts, variant + 1, state.format_bits, result, corrected_matrix))
                if _accepted(result, accept_binary) and result.assessment.score > best_score:
                    best_result, best_matrix = result, corrected_matrix
                    best_score = result.assessment.score
                if best_result is not None and not continue_after_results:
                    return _ChunkOutcome(
                        best_result, best_matrix, attempts, variant - start + 1,
                        corrected_matrix, state.format_bits, hits,
                    )
    last_state = states[0] if states else None
    return _ChunkOutcome(
        best_result,
        best_matrix,
        attempts,
        end - start,
        [row[:] for row in last_state.matrix] if last_state else None,
        last_state.format_bits if last_state else None,
        hits,
    )


def _parallel_search(
    version: int,
    base: list[list[int]],
    probabilities: list[list[float]],
    formats: list[int],
    variable_cells: list[tuple[int, int]],
    total: int,
    initial_attempts: int,
    worker_count: int,
    chunk_size: int,
    stop_event: Event,
    progress: ProgressCallback | None,
    attempt_callback: AttemptCallback | None,
    accept_binary: bool,
    continue_after_results: bool,
    start_variant: int,
    checkpoint_callback: CheckpointCallback | None,
) -> SearchOutcome | None:
    """Return None only when process startup fails and sequential fallback is needed."""
    executor = ProcessPoolExecutor(max_workers=worker_count)
    futures = {}
    next_start = start_variant
    completed_variants = start_variant
    contiguous_next = start_variant
    completed_ranges: dict[int, int] = {}
    attempts = initial_attempts
    result_count = 0
    binary_count = 0
    best_result: DecodeResult | None = None
    best_matrix: list[list[int]] | None = None
    best_score = -1.0
    submitted_chunks = 0

    def submit_one() -> bool:
        nonlocal next_start, submitted_chunks
        if next_start >= total:
            return False
        # Small warm-up chunks make startup, errors and the Stop button visible
        # quickly; subsequent chunks retain the high-throughput batch size.
        current_chunk_size = min(chunk_size, 256) if submitted_chunks < worker_count else chunk_size
        end = min(total, next_start + current_chunk_size)
        future = executor.submit(
            _search_chunk,
            version,
            base,
            probabilities,
            formats,
            variable_cells,
            next_start,
            end,
            accept_binary,
            continue_after_results,
        )
        futures[future] = (next_start, end)
        next_start = end
        submitted_chunks += 1
        return True

    try:
        if progress:
            progress(start_variant, total, initial_attempts)
        for _ in range(min(worker_count * 2, (total + chunk_size - 1) // chunk_size)):
            submit_one()
        while futures:
            if stop_event.is_set():
                for future in futures:
                    future.cancel()
                executor.shutdown(wait=True, cancel_futures=True)
                return SearchOutcome(
                    best_result, best_matrix, attempts, completed_variants, variable_cells,
                    stopped=True, result_count=result_count, binary_count=binary_count,
                    next_variant=contiguous_next,
                )
            done, _pending = wait(tuple(futures), timeout=0.10, return_when=FIRST_COMPLETED)
            if not done:
                continue
            for future in done:
                start, end = futures.pop(future)
                outcome = future.result()
                attempt_offset = attempts
                attempts += outcome.attempts
                completed_variants += outcome.tested_variants
                processed_end = start + outcome.tested_variants
                completed_ranges[start] = processed_end
                while contiguous_next in completed_ranges:
                    contiguous_next = completed_ranges.pop(contiguous_next)
                if checkpoint_callback:
                    checkpoint_callback(contiguous_next, total)
                for local_attempt, variant, format_bits, result, matrix in outcome.hits:
                    result_count += 1
                    binary_count += int(not result.assessment.plausible)
                    if attempt_callback:
                        assessment = result.assessment
                        attempt_callback(
                            AttemptSnapshot(
                                attempt_offset + local_attempt,
                                variant,
                                total,
                                format_bits,
                                _result_status(result, accept_binary),
                                matrix,
                                assessment.display_text,
                                assessment.raw_hex,
                                assessment.score,
                                result.corrected_count,
                                result.confidence,
                                1.0 - formats.index(format_bits) / 31.0 if format_bits in formats else 0.0,
                            )
                        )
                if attempt_callback and outcome.last_matrix is not None:
                    attempt_callback(
                        AttemptSnapshot(
                            attempts,
                            min(total, processed_end),
                            total,
                            outcome.last_format,
                            "lot terminé",
                            outcome.last_matrix,
                        )
                    )
                if outcome.result and outcome.matrix and outcome.result.assessment.score > best_score:
                    best_result, best_matrix = outcome.result, outcome.matrix
                    best_score = outcome.result.assessment.score
                if best_result is not None and not continue_after_results:
                    for pending in futures:
                        pending.cancel()
                    executor.shutdown(wait=True, cancel_futures=True)
                    return SearchOutcome(
                        best_result,
                        best_matrix,
                        attempts,
                        completed_variants,
                        variable_cells,
                        result_count=result_count,
                        binary_count=binary_count,
                        next_variant=contiguous_next,
                    )
                if progress:
                    progress(completed_variants, total, attempts)
                submit_one()
        executor.shutdown(wait=True)
        return SearchOutcome(
            best_result, best_matrix, attempts, total, variable_cells,
            result_count=result_count, binary_count=binary_count, next_variant=total,
        )
    except Exception:
        for future in futures:
            future.cancel()
        executor.shutdown(wait=True, cancel_futures=True)
        return None


def search_variants(
    probabilities: list[list[float]],
    manual: dict[tuple[int, int], int],
    variable_limit: int,
    stop_event: Event,
    progress: ProgressCallback | None = None,
    attempt_callback: AttemptCallback | None = None,
    format_limit: int = 3,
    attempt_sample_rate: int = 512,
    worker_count: int = 1,
    parallel_threshold: int = 4096,
    chunk_size: int = 2048,
    accept_binary: bool = False,
    continue_after_results: bool = False,
    start_variant: int = 0,
    checkpoint_callback: CheckpointCallback | None = None,
) -> SearchOutcome:
    version = version_from_grid_size(len(probabilities))
    activate_search_version(version)
    base = make_matrix(probabilities, manual)
    formats = rank_formats(probabilities, manual)[: max(1, format_limit)]
    format_rank = {bits: index for index, bits in enumerate(rank_formats(probabilities, manual))}
    attempts = 0
    result_count = 0
    binary_count = 0
    best_result: DecodeResult | None = None
    best_matrix: list[list[int]] | None = None
    best_score = -1.0

    def record_result(
        result: DecodeResult,
        matrix: list[list[int]],
        variant: int,
        total_variants: int,
        format_bits: int | None,
    ) -> None:
        nonlocal result_count, binary_count, best_result, best_matrix, best_score
        assessment = result.assessment
        result_count += 1
        binary_count += int(not assessment.plausible)
        if attempt_callback:
            match = 0.5 if format_bits is None else 1.0 - format_rank.get(format_bits, 31) / 31.0
            attempt_callback(
                AttemptSnapshot(
                    attempts, variant, total_variants, format_bits,
                    _result_status(result, accept_binary), [row[:] for row in matrix],
                    assessment.display_text, assessment.raw_hex,
                    assessment.score, result.corrected_count, result.confidence, match,
                )
            )
        if _accepted(result, accept_binary) and assessment.score > best_score:
            best_result, best_matrix, best_score = result, [row[:] for row in matrix], assessment.score

    result = decode_matrix(base)
    attempts += 1
    if result:
        record_result(result, base, 0, 1, None)
        if best_result is not None and not continue_after_results:
            return SearchOutcome(
                best_result, best_matrix, attempts, 1, [],
                result_count=result_count, binary_count=binary_count, next_variant=start_variant,
            )
    elif attempt_callback:
        attempt_callback(AttemptSnapshot(attempts, 0, 1, None, "échec", [row[:] for row in base]))

    try:
        import reedsolo  # noqa: F401
    except ImportError:
        reedsolo_available = False
    else:
        reedsolo_available = True

    states: list[_FastFormatState] = []
    for format_bits in formats:
        candidate = apply_format(base, format_bits)
        description = describe_format(format_bits)
        codewords, _information, _unmasked = extract_codewords(candidate, probabilities, format_bits)
        if reedsolo_available:
            states.append(
                _FastFormatState(
                    format_bits,
                    candidate,
                    bytearray(codewords),
                    description,
                    sum(item.confidence for item in _information) / len(_information) if _information else 0.0,
                )
            )
            result = _decode_codewords(states[-1])
        else:
            result = decode_matrix(candidate)
        attempts += 1
        if result:
            corrected = _corrected_matrix_or_current(states[-1]) if states else candidate
            record_result(result, corrected, 0, 1, format_bits)
            if best_result is not None and not continue_after_results:
                return SearchOutcome(
                    best_result, best_matrix, attempts, 1, [],
                    result_count=result_count, binary_count=binary_count, next_variant=start_variant,
                )
        elif attempt_callback:
            attempt_callback(AttemptSnapshot(attempts, 0, 1, format_bits, "échec", [row[:] for row in candidate]))

    variable_cells = select_variable_cells(probabilities, manual, variable_limit)
    total = 1 << len(variable_cells)
    start_variant = max(0, min(total, int(start_variant)))
    if reedsolo_available and worker_count > 1 and total >= parallel_threshold:
        parallel = _parallel_search(
            version,
            base,
            probabilities,
            formats,
            variable_cells,
            total,
            attempts,
            worker_count,
            max(64, chunk_size),
            stop_event,
            progress,
            attempt_callback,
            accept_binary,
            continue_after_results,
            start_variant,
            checkpoint_callback,
        )
        if parallel is not None:
            # Preserve valid candidates found before entering multiprocessing.
            parallel.result_count += result_count
            parallel.binary_count += binary_count
            if best_result and (parallel.result is None or best_score >= parallel.result.assessment.score):
                parallel.result, parallel.matrix = best_result, best_matrix
            return parallel
    initial_gray = start_variant ^ (start_variant >> 1)
    previous_gray = initial_gray
    if not states:
        # Dependency fallback retains the original image-decoder behavior.
        states = [
            _FastFormatState(format_bits, apply_format(base, format_bits), bytearray(), None, 0.0)
            for format_bits in formats
        ]

    for bit_index, (row, col) in enumerate(variable_cells):
        if initial_gray & (1 << bit_index):
            codeword_index, bit_mask = CODEWORD_BIT_BY_CELL[(row, col)]
            for state in states:
                state.matrix[row][col] ^= 1
                if state.description is not None:
                    state.codewords[codeword_index] ^= bit_mask

    for variant in range(start_variant, total):
        if stop_event.is_set():
            return SearchOutcome(
                best_result, best_matrix, attempts, variant, variable_cells,
                stopped=True, result_count=result_count, binary_count=binary_count,
                next_variant=variant,
            )
        gray = variant ^ (variant >> 1)
        if variant > start_variant:
            changed = gray ^ previous_gray
            bit_index = (changed & -changed).bit_length() - 1
            row, col = variable_cells[bit_index]
            codeword_index, bit_mask = CODEWORD_BIT_BY_CELL[(row, col)]
            for state in states:
                state.matrix[row][col] ^= 1
                if state.description is not None:
                    state.codewords[codeword_index] ^= bit_mask
        previous_gray = gray

        for state in states:
            matrix = state.matrix
            result = _decode_codewords(state) if state.description is not None else decode_matrix(matrix)
            attempts += 1
            should_report = (
                result is not None
                or variant == 0
                or variant + 1 == total
                or variant % max(1, attempt_sample_rate) == 0
            )
            if attempt_callback and should_report and result is None:
                attempt_callback(
                    AttemptSnapshot(
                        attempts,
                        variant + 1,
                        total,
                        state.format_bits,
                        "valide" if result else "échec",
                        [row[:] for row in matrix],
                    )
                )
            if result:
                corrected = _corrected_matrix_or_current(state) if state.description is not None else [row[:] for row in matrix]
                record_result(result, corrected, variant + 1, total, state.format_bits)
                if best_result is not None and not continue_after_results:
                    return SearchOutcome(
                        best_result, best_matrix, attempts, variant + 1, variable_cells,
                        result_count=result_count, binary_count=binary_count,
                        next_variant=variant + 1,
                    )
        if checkpoint_callback and (variant % 256 == 0 or variant + 1 == total):
            checkpoint_callback(variant + 1, total)
        if progress and (variant % 256 == 0 or variant + 1 == total):
            progress(variant + 1, total, attempts)
    return SearchOutcome(
        best_result, best_matrix, attempts, total, variable_cells,
        result_count=result_count, binary_count=binary_count, next_variant=total,
    )
