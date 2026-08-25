from __future__ import annotations

import math
from dataclasses import dataclass
from statistics import median
from threading import Event
from typing import Callable, Sequence

from PIL import Image, ImageEnhance, ImageOps

from .qr_spec import QRVersionSpec, QR_SPECS
from .qr_structure import INVARIANTS, QUIET_ZONE, active_spec, grid_size, invariant_cells


_ANCHOR_WEIGHT_CACHE: dict[tuple[object, ...], tuple[object, object, tuple[object, ...]]] = {}
_ANCHOR_WEIGHT_CACHE_ORDER: list[tuple[object, ...]] = []


@dataclass(frozen=True)
class CellStatistics:
    mean: float
    median: float
    dark_ratio: float
    histogram: tuple[int, ...]
    pixel_count: int
    probability: float


def _solve_linear(matrix: list[list[float]], vector: list[float]) -> list[float]:
    size = len(vector)
    augmented = [matrix[row][:] + [vector[row]] for row in range(size)]
    for pivot in range(size):
        best = max(range(pivot, size), key=lambda row: abs(augmented[row][pivot]))
        if abs(augmented[best][pivot]) < 1e-10:
            raise ValueError("Degenerate perspective quadrilateral")
        augmented[pivot], augmented[best] = augmented[best], augmented[pivot]
        divisor = augmented[pivot][pivot]
        augmented[pivot] = [value / divisor for value in augmented[pivot]]
        for row in range(size):
            if row == pivot:
                continue
            factor = augmented[row][pivot]
            if factor:
                augmented[row] = [
                    augmented[row][col] - factor * augmented[pivot][col]
                    for col in range(size + 1)
                ]
    return [augmented[row][-1] for row in range(size)]


def perspective_coefficients(
    destination: Sequence[tuple[float, float]],
    source: Sequence[tuple[float, float]],
) -> tuple[float, ...]:
    """Return Pillow output-to-input perspective coefficients."""
    equations: list[list[float]] = []
    values: list[float] = []
    for (x, y), (u, v) in zip(destination, source, strict=True):
        equations.append([x, y, 1, 0, 0, 0, -u * x, -u * y])
        values.append(u)
        equations.append([0, 0, 0, x, y, 1, -v * x, -v * y])
        values.append(v)
    return tuple(_solve_linear(equations, values))


def align_quad_from_finder_centers(
    destination_quad: Sequence[tuple[float, float]],
    observed_centers: Sequence[tuple[float, float]],
    size: int,
) -> list[tuple[float, float]]:
    """Affine-align a destination quad from manually identified TL/TR/BL finders."""
    if len(destination_quad) != 4:
        raise ValueError("Exactly four destination corners are required")
    if len(observed_centers) != 3:
        raise ValueError("Exactly three finder centers are required")
    expected = (
        (3.5 * size / grid_size(), 3.5 * size / grid_size()),
        ((grid_size() - 3.5) * size / grid_size(), 3.5 * size / grid_size()),
        (3.5 * size / grid_size(), (grid_size() - 3.5) * size / grid_size()),
    )
    equations = []
    values = []
    for (x, y), (target_x, target_y) in zip(observed_centers, expected, strict=True):
        equations.append([x, y, 1.0])
        values.append(target_x)
    a, b, c = _solve_linear(equations, values)
    values = [target_y for _target_x, target_y in expected]
    d, e, f = _solve_linear(equations, values)

    determinant = a * e - b * d
    if determinant <= 1e-7:
        raise ValueError("Finder centers are reversed, collinear, or degenerate")
    return [
        (a * x + b * y + c, d * x + e * y + f)
        for x, y in destination_quad
    ]


def prepare_source_image(
    source_image: Image.Image,
    contrast: float = 1.0,
    color_intensity: float = 1.0,
    grayscale: bool = False,
    binary_threshold: int | None = None,
    sharpness: float = 1.0,
) -> Image.Image:
    """Apply user-visible tonal controls while preserving the alpha channel."""
    source_image = source_image.convert("RGBA")
    alpha = source_image.getchannel("A")
    rgb = source_image.convert("RGB")
    if color_intensity != 1.0:
        rgb = ImageEnhance.Color(rgb).enhance(max(0.0, color_intensity))
    if grayscale:
        rgb = ImageOps.grayscale(rgb).convert("RGB")
    if contrast != 1.0:
        rgb = ImageEnhance.Contrast(rgb).enhance(max(0.0, contrast))
    if sharpness != 1.0:
        rgb = ImageEnhance.Sharpness(rgb).enhance(max(0.0, sharpness))
    if binary_threshold is not None:
        gray = ImageOps.grayscale(rgb)
        rgb = gray.point(lambda value: 0 if value < binary_threshold else 255).convert("RGB")
    result = rgb.convert("RGBA")
    result.putalpha(alpha)
    return result


ToneProgress = Callable[[int, int, float], None]


def optimize_tonal_settings(
    source_image: Image.Image,
    size: int,
    destination_quad: Sequence[tuple[float, float]],
    margin: int = 1,
    stop_event: Event | None = None,
    progress: ToneProgress | None = None,
    anchors: Sequence[dict[str, object]] | None = None,
    optimize_sampling: bool = True,
) -> tuple[int, float, float, bool, int, float, bool]:
    """Find threshold, contrast, sharpness, B&W and sampling-margin settings."""
    stop_event = stop_event or Event()
    thresholds = tuple(range(80, 241, 20))
    contrasts = (0.75, 1.0, 1.35, 1.75, 2.25)
    plans = [(threshold, contrast, binary) for binary in (False, True) for contrast in contrasts for threshold in thresholds]
    sharpnesses = (1.0, 1.35, 1.75, 2.25, 3.0, 4.0)
    reference_size = 500
    margin_candidates = tuple(sorted(range(9), key=lambda value: (abs(value - margin), value)))
    evaluation_margin = max(0, round(margin * size / reference_size))
    fine_offsets = tuple(range(-15, 16, 3))
    total = len(plans) + len(sharpnesses)
    if optimize_sampling:
        total += len(fine_offsets) * len(margin_candidates)
    best_threshold = 180
    best_contrast = 1.0
    best_sharpness = 1.0
    best_binary = False
    best_margin = max(0, min(8, margin))
    best_score = float("-inf")
    for index, (threshold, contrast, binary) in enumerate(plans, start=1):
        if stop_event.is_set():
            return best_threshold, best_contrast, best_sharpness, best_binary, best_margin, best_score, True
        processed = prepare_source_image(
            source_image,
            contrast=contrast,
            sharpness=1.0,
            color_intensity=1.0,
            grayscale=True,
            binary_threshold=threshold if binary else None,
        )
        score = alignment_score(
            processed,
            size,
            destination_quad,
            threshold=threshold,
            margin=evaluation_margin,
            anchors=anchors,
        )
        if score > best_score:
            best_threshold, best_contrast, best_binary, best_score = threshold, contrast, binary, score
        if progress and (index == 1 or index % 3 == 0 or index == len(plans)):
            progress(index, total, best_score)

    # A second, small pass avoids multiplying all tonal combinations by every
    # sharpness value while still selecting the best edge enhancement.
    for offset, sharpness in enumerate(sharpnesses, start=1):
        if stop_event.is_set():
            return best_threshold, best_contrast, best_sharpness, best_binary, best_margin, best_score, True
        processed = prepare_source_image(
            source_image,
            contrast=best_contrast,
            sharpness=sharpness,
            color_intensity=1.0,
            grayscale=True,
            binary_threshold=best_threshold if best_binary else None,
        )
        score = alignment_score(
            processed,
            size,
            destination_quad,
            threshold=best_threshold,
            margin=evaluation_margin,
            anchors=anchors,
        )
        if score > best_score:
            best_sharpness, best_score = sharpness, score
        if progress:
            progress(len(plans) + offset, total, best_score)

    if not optimize_sampling:
        return best_threshold, best_contrast, best_sharpness, best_binary, best_margin, best_score, False

    # Refine the coarse threshold by three gray levels and jointly select the
    # central sampling margin, which suppresses neighboring-module borders.
    fine_thresholds = tuple(sorted({
        max(0, min(255, best_threshold + offset)) for offset in fine_offsets
    }, key=lambda value: (abs(value - best_threshold), value)))
    completed = len(plans) + len(sharpnesses)
    fine_size = reference_size
    fine_quad = [(x * fine_size / size, y * fine_size / size) for x, y in destination_quad]
    for threshold in fine_thresholds:
        if stop_event.is_set():
            return best_threshold, best_contrast, best_sharpness, best_binary, best_margin, best_score, True
        processed = prepare_source_image(
            source_image,
            contrast=best_contrast,
            sharpness=best_sharpness,
            color_intensity=1.0,
            grayscale=True,
            binary_threshold=threshold if best_binary else None,
        )
        try:
            warped = warp_to_square(processed, fine_size, fine_quad, opacity=1.0, anchors=anchors)
        except ValueError:
            warped = None
        for candidate_margin in margin_candidates:
            if stop_event.is_set():
                return best_threshold, best_contrast, best_sharpness, best_binary, best_margin, best_score, True
            score = (
                _score_invariant_probabilities(analyze_cells(warped, threshold, candidate_margin))
                if warped is not None else float("-inf")
            )
            # On equal scores, retain the margin nearest the user's current
            # value to avoid gratuitous changes on already-clean symbols.
            if score > best_score + 1e-9:
                best_threshold, best_margin, best_score = threshold, candidate_margin, score
            completed += 1
            if progress and (completed % 3 == 0 or completed == total):
                progress(completed, total, best_score)
    return best_threshold, best_contrast, best_sharpness, best_binary, best_margin, best_score, False


def optimize_sampling_settings(
    source_image: Image.Image,
    size: int,
    destination_quad: Sequence[tuple[float, float]],
    contrast: float,
    sharpness: float,
    binary: bool,
    current_threshold: int,
    current_margin: int,
    stop_event: Event | None = None,
    progress: ToneProgress | None = None,
    anchors: Sequence[dict[str, object]] | None = None,
) -> tuple[int, int, float, bool]:
    """Optimize only the gray threshold and cell sampling margin."""
    stop_event = stop_event or Event()
    thresholds = tuple(sorted(
        set(range(48, 249, 8)) | {max(0, min(255, current_threshold))},
        key=lambda value: (abs(value - current_threshold), value),
    ))
    margins = tuple(sorted(range(9), key=lambda value: (abs(value - current_margin), value)))
    total = len(thresholds) * len(margins)
    best_threshold = max(0, min(255, current_threshold))
    best_margin = max(0, min(8, current_margin))
    best_score = float("-inf")
    completed = 0
    for threshold in thresholds:
        if stop_event.is_set():
            return best_threshold, best_margin, best_score, True
        processed = prepare_source_image(
            source_image,
            contrast=contrast,
            sharpness=sharpness,
            color_intensity=1.0,
            grayscale=True,
            binary_threshold=threshold if binary else None,
        )
        try:
            warped = warp_to_square(processed, size, destination_quad, opacity=1.0, anchors=anchors)
        except ValueError:
            warped = None
        for margin in margins:
            if stop_event.is_set():
                return best_threshold, best_margin, best_score, True
            score = (
                _score_invariant_probabilities(analyze_cells(warped, threshold, margin))
                if warped is not None else float("-inf")
            )
            if score > best_score + 1e-9:
                best_threshold, best_margin, best_score = threshold, margin, score
            completed += 1
            if progress and (completed % 4 == 0 or completed == total):
                progress(completed, total, best_score)
    return best_threshold, best_margin, best_score, False


def _project_point(coefficients: Sequence[float], point: tuple[float, float]) -> tuple[float, float]:
    x, y = point
    a, b, c, d, e, f, g, h = coefficients
    denominator = g * x + h * y + 1.0
    if abs(denominator) < 1e-12:
        raise ValueError("Anchor projection is singular")
    return (
        (a * x + b * y + c) / denominator,
        (d * x + e * y + f) / denominator,
    )


def _normalized_anchor(anchor: dict[str, object]) -> tuple[float, float, float, float, float] | None:
    try:
        source = anchor["source"]
        target = anchor["target"]
        radius = float(anchor.get("radius", 0.14))
        source_x, source_y = float(source[0]), float(source[1])  # type: ignore[index]
        target_x, target_y = float(target[0]), float(target[1])  # type: ignore[index]
    except (KeyError, TypeError, ValueError, IndexError):
        return None
    return source_x, source_y, target_x, target_y, max(0.02, min(0.60, radius))


def _anchor_vectors(
    source_size: tuple[int, int],
    size: int,
    destination_quad: Sequence[tuple[float, float]],
    anchors: Sequence[dict[str, object]],
) -> list[tuple[float, float, float, float, float]]:
    width, height = source_size
    source_quad = (
        (0.0, 0.0), (width - 1.0, 0.0),
        (width - 1.0, height - 1.0), (0.0, height - 1.0),
    )
    source_to_destination = perspective_coefficients(source_quad, destination_quad)
    vectors = []
    for anchor in anchors:
        normalized = _normalized_anchor(anchor)
        if normalized is None:
            continue
        source_x, source_y, target_x, target_y, radius = normalized
        predicted_x, predicted_y = _project_point(
            source_to_destination,
            (source_x * (width - 1.0), source_y * (height - 1.0)),
        )
        target_pixel_x = target_x * size
        target_pixel_y = target_y * size
        vectors.append((
            target_pixel_x,
            target_pixel_y,
            predicted_x - target_pixel_x,
            predicted_y - target_pixel_y,
            radius * size,
        ))
    return vectors


def _anchor_displacement_at(
    x: float,
    y: float,
    vectors: Sequence[tuple[float, float, float, float, float]],
) -> tuple[float, float]:
    weighted_x = weighted_y = total = 0.0
    for target_x, target_y, delta_x, delta_y, radius in vectors:
        distance_squared = (x - target_x) ** 2 + (y - target_y) ** 2
        if distance_squared >= radius * radius:
            continue
        # Wendland C2: exact on the pin, then progressively fades with zero
        # slope at the edge.  Keeping the absolute amplitude is important: a
        # normalized single-anchor weight would translate a whole hard disc.
        normalized_distance = math.sqrt(distance_squared) / radius
        weight = (1.0 - normalized_distance) ** 4 * (4.0 * normalized_distance + 1.0)
        weighted_x += weight * delta_x
        weighted_y += weight * delta_y
        total += weight
    divisor = max(1.0, total)
    return weighted_x / divisor, weighted_y / divisor


def source_point_for_anchored_output(
    source_size: tuple[int, int],
    size: int,
    destination_quad: Sequence[tuple[float, float]],
    point: tuple[float, float],
    anchors: Sequence[dict[str, object]] = (),
) -> tuple[float, float]:
    """Return the normalized source coordinate currently visible at an output point."""
    vectors = _anchor_vectors(source_size, size, destination_quad, anchors)
    displacement_x, displacement_y = _anchor_displacement_at(point[0], point[1], vectors)
    width, height = source_size
    source_quad = (
        (0.0, 0.0), (width - 1.0, 0.0),
        (width - 1.0, height - 1.0), (0.0, height - 1.0),
    )
    destination_to_source = perspective_coefficients(destination_quad, source_quad)
    source_x, source_y = _project_point(
        destination_to_source,
        (point[0] + displacement_x, point[1] + displacement_y),
    )
    return source_x / max(1.0, width - 1.0), source_y / max(1.0, height - 1.0)


def _apply_anchor_warp(
    image: Image.Image,
    source_size: tuple[int, int],
    destination_quad: Sequence[tuple[float, float]],
    anchors: Sequence[dict[str, object]],
) -> Image.Image:
    vectors = _anchor_vectors(source_size, image.width, destination_quad, anchors)
    if not vectors:
        return image
    try:
        import cv2
        import numpy as np

        height, width = image.height, image.width
        cache_key = (
            width, height,
            tuple((round(x, 3), round(y, 3), round(radius, 3)) for x, y, _dx, _dy, radius in vectors),
        )
        cached = _ANCHOR_WEIGHT_CACHE.get(cache_key)
        if cached is None:
            grid_y, grid_x = np.mgrid[0:height, 0:width].astype(np.float32)
            raw_weights = []
            total = np.zeros((height, width), dtype=np.float32)
            for target_x, target_y, _delta_x, _delta_y, radius in vectors:
                distance_squared = (grid_x - target_x) ** 2 + (grid_y - target_y) ** 2
                normalized_distance = np.sqrt(distance_squared) / radius
                compact = np.maximum(0.0, 1.0 - normalized_distance)
                weight = np.where(
                    normalized_distance < 1.0,
                    compact ** 4 * (4.0 * normalized_distance + 1.0),
                    0.0,
                )
                raw_weights.append(weight.astype(np.float32))
                total += weight
            divisor = np.maximum(1.0, total)
            coefficients = tuple(
                np.divide(weight, divisor, out=np.zeros_like(total), where=divisor > 0)
                for weight in raw_weights
            )
            cached = grid_x, grid_y, coefficients
            _ANCHOR_WEIGHT_CACHE[cache_key] = cached
            _ANCHOR_WEIGHT_CACHE_ORDER.append(cache_key)
            while len(_ANCHOR_WEIGHT_CACHE_ORDER) > 4:
                expired = _ANCHOR_WEIGHT_CACHE_ORDER.pop(0)
                _ANCHOR_WEIGHT_CACHE.pop(expired, None)
        grid_x, grid_y, coefficients = cached
        displacement_x = np.zeros((height, width), dtype=np.float32)
        displacement_y = np.zeros((height, width), dtype=np.float32)
        for coefficient, (_target_x, _target_y, delta_x, delta_y, _radius) in zip(coefficients, vectors, strict=True):
            displacement_x += coefficient * delta_x
            displacement_y += coefficient * delta_y
        array = np.asarray(image.convert("RGBA"))
        remapped = cv2.remap(
            array,
            grid_x + displacement_x,
            grid_y + displacement_y,
            interpolation=cv2.INTER_CUBIC,
            borderMode=cv2.BORDER_CONSTANT,
            borderValue=(255, 255, 255, 0),
        )
        return Image.fromarray(remapped, "RGBA")
    except ImportError:
        return image


def warp_to_square(
    source_image: Image.Image,
    size: int,
    destination_quad: Sequence[tuple[float, float]],
    opacity: float = 1.0,
    contrast: float = 1.0,
    color_intensity: float = 1.0,
    grayscale: bool = False,
    binary_threshold: int | None = None,
    sharpness: float = 1.0,
    anchors: Sequence[dict[str, object]] | None = None,
) -> Image.Image:
    source_image = prepare_source_image(
        source_image,
        contrast=contrast,
        sharpness=sharpness,
        color_intensity=color_intensity,
        grayscale=grayscale,
        binary_threshold=binary_threshold,
    )
    width, height = source_image.size
    source_quad = ((0.0, 0.0), (width - 1.0, 0.0), (width - 1.0, height - 1.0), (0.0, height - 1.0))
    coefficients = perspective_coefficients(destination_quad, source_quad)
    warped = source_image.transform(
        (size, size),
        Image.Transform.PERSPECTIVE,
        coefficients,
        resample=Image.Resampling.BICUBIC,
        fillcolor=(255, 255, 255, 0),
    )
    if anchors:
        warped = _apply_anchor_warp(warped, source_image.size, destination_quad, anchors)
    if opacity < 1.0:
        alpha = warped.getchannel("A").point(lambda value: round(value * opacity))
        warped.putalpha(alpha)
    return warped


def analyze_cells(
    warped: Image.Image,
    threshold: int = 210,
    margin: int = 3,
    module_count: int | None = None,
) -> list[list[float]]:
    probabilities, _ = analyze_cells_with_statistics(warped, threshold, margin, module_count)
    return probabilities


def intelligent_sampling_candidates(threshold: int, margin: int) -> list[tuple[int, int]]:
    """Return a small, ordered threshold/margin neighborhood for smart decoding."""
    offsets = (
        (0, 0),
        (-8, 0), (8, 0),
        (0, -1), (0, 1),
        (-6, -1), (-6, 1),
        (6, -1), (6, 1),
    )
    candidates: list[tuple[int, int]] = []
    for threshold_offset, margin_offset in offsets:
        candidate = (
            max(0, min(255, int(threshold) + threshold_offset)),
            max(0, min(8, int(margin) + margin_offset)),
        )
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def analyze_cells_with_statistics(
    warped: Image.Image,
    threshold: int = 210,
    margin: int = 3,
    module_count: int | None = None,
) -> tuple[list[list[float]], list[list[CellStatistics]]]:
    gray = Image.new("RGBA", warped.size, "white")
    gray.alpha_composite(warped.convert("RGBA"))
    gray = gray.convert("L")
    size = module_count or grid_size()
    cell_size = gray.width / size
    probabilities = [[0.5 for _ in range(size)] for _ in range(size)]
    empty = CellStatistics(255.0, 255.0, 0.0, (0,) * 16, 0, 0.0)
    statistics = [[empty for _ in range(size)] for _ in range(size)]
    for row in range(size):
        for col in range(size):
            left = round(col * cell_size) + margin
            top = round(row * cell_size) + margin
            right = round((col + 1) * cell_size) - margin
            bottom = round((row + 1) * cell_size) - margin
            if right <= left or bottom <= top:
                left, top = round(col * cell_size), round(row * cell_size)
                right, bottom = round((col + 1) * cell_size), round((row + 1) * cell_size)
            crop = gray.crop((left, top, right, bottom))
            if hasattr(crop, "get_flattened_data"):
                pixels = list(crop.get_flattened_data())
            else:
                pixels = list(crop.getdata())
            if not pixels:
                continue
            dark_ratio = sum(value < threshold for value in pixels) / len(pixels)
            mean = sum(pixels) / len(pixels)
            soft = 1.0 / (1.0 + math.exp((mean - threshold) / 12.0))
            probability = min(1.0, max(0.0, 0.65 * dark_ratio + 0.35 * soft))
            histogram = [0] * 16
            for value in pixels:
                histogram[min(15, value // 16)] += 1
            probabilities[row][col] = probability
            statistics[row][col] = CellStatistics(
                mean=mean,
                median=float(median(pixels)),
                dark_ratio=dark_ratio,
                histogram=tuple(histogram),
                pixel_count=len(pixels),
                probability=probability,
            )
    return probabilities, statistics


def _ratio_match(runs: Sequence[int]) -> float | None:
    if len(runs) != 5:
        return None
    total = sum(runs)
    if total < 7:
        return None
    unit = total / 7.0
    expected = (unit, unit, 3.0 * unit, unit, unit)
    relative_error = sum(abs(value - target) / max(target, 1.0) for value, target in zip(runs, expected)) / 5.0
    return relative_error if relative_error <= 0.55 else None


def _line_runs(bits: Sequence[bool]) -> list[tuple[bool, int, int]]:
    if not bits:
        return []
    result = []
    start = 0
    current = bits[0]
    for index, value in enumerate(bits[1:], start=1):
        if value != current:
            result.append((current, start, index))
            current, start = value, index
    result.append((current, start, len(bits)))
    return result


def detect_finder_centers(
    source_image: Image.Image,
    threshold: int = 210,
) -> list[tuple[float, float, float, float]]:
    """Locate finder centers using the invariant black/white 1:1:3:1:1 ratio."""
    gray = source_image.convert("L")
    width, height = gray.size
    pixels = gray.load()
    horizontal: list[tuple[float, float, float, float]] = []
    for y in range(height):
        runs = _line_runs([pixels[x, y] < threshold for x in range(width)])
        for index in range(len(runs) - 4):
            group = runs[index:index + 5]
            if tuple(run[0] for run in group) != (True, False, True, False, True):
                continue
            lengths = [end - start for _, start, end in group]
            error = _ratio_match(lengths)
            if error is None:
                continue
            center = (group[2][1] + group[2][2] - 1) / 2.0
            horizontal.append((center, float(y), float(sum(lengths)), error))

    verified = []
    column_cache: dict[int, list[tuple[bool, int, int]]] = {}
    for x, y, span, error in horizontal:
        column = max(0, min(width - 1, round(x)))
        runs = column_cache.setdefault(
            column,
            _line_runs([pixels[column, row] < threshold for row in range(height)]),
        )
        best_vertical = None
        for index in range(len(runs) - 4):
            group = runs[index:index + 5]
            if tuple(run[0] for run in group) != (True, False, True, False, True):
                continue
            lengths = [end - start for _, start, end in group]
            vertical_error = _ratio_match(lengths)
            if vertical_error is None:
                continue
            center_y = (group[2][1] + group[2][2] - 1) / 2.0
            vertical_span = sum(lengths)
            distance = abs(center_y - y)
            if distance <= max(span, vertical_span) * 0.28 and 0.45 <= vertical_span / span <= 2.2:
                candidate = (vertical_error + distance / max(span, 1.0), center_y, vertical_span)
                if best_vertical is None or candidate < best_vertical:
                    best_vertical = candidate
        if best_vertical is not None:
            vertical_error, center_y, vertical_span = best_vertical
            verified.append((x, center_y, (span + vertical_span) / 2.0, error + vertical_error))

    clusters: list[list[tuple[float, float, float, float]]] = []
    for candidate in sorted(verified, key=lambda item: item[3]):
        x, y, span, _ = candidate
        cluster = next((group for group in clusters if math.hypot(x - group[0][0], y - group[0][1]) < max(span, group[0][2]) * 0.45), None)
        if cluster is None:
            clusters.append([candidate])
        else:
            cluster.append(candidate)
    centers = []
    for group in clusters:
        weight = len(group)
        centers.append((
            sum(item[0] for item in group) / weight,
            sum(item[1] for item in group) / weight,
            sum(item[2] for item in group) / weight,
            sum(item[3] for item in group) / weight,
        ))
    return sorted(centers, key=lambda item: (item[3], -item[2]))


def detect_qr_corners(
    source_image: Image.Image,
    threshold: int = 210,
    module_count: int | None = None,
) -> list[tuple[float, float]] | None:
    """Estimate the four outer QR corners from its three finder patterns."""
    # OpenCV's detector handles rotation and projective distortion well when the
    # optional dependency is available. The ratio scanner below remains a pure
    # Pillow fallback for installations without OpenCV.
    try:
        import cv2
        import numpy as np

        gray = np.array(source_image.convert("L"))
        detector = cv2.QRCodeDetector()
        variants = [gray]
        _, binary = cv2.threshold(gray, threshold, 255, cv2.THRESH_BINARY)
        variants.append(binary)
        _, otsu = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        variants.append(otsu)
        for variant in variants:
            found, points = detector.detect(variant)
            if found and points is not None:
                flattened = points.reshape(-1, 2)
                if len(flattened) == 4:
                    return [(float(x), float(y)) for x, y in flattened]
    except ImportError:
        pass

    candidates = detect_finder_centers(source_image, threshold)[:12]
    if len(candidates) < 3:
        return None
    best = None
    for first in range(len(candidates) - 2):
        for second in range(first + 1, len(candidates) - 1):
            for third in range(second + 1, len(candidates)):
                points = [candidates[index] for index in (first, second, third)]
                tl = min(points, key=lambda item: item[0] + item[1])
                others = [item for item in points if item is not tl]
                # TR is the point lying most strongly along the image x direction.
                tr = max(others, key=lambda item: item[0] - item[1])
                bl = others[0] if others[1] is tr else others[1]
                symbol_size = module_count or grid_size()
                finder_span = symbol_size - 7.0
                vx = ((tr[0] - tl[0]) / finder_span, (tr[1] - tl[1]) / finder_span)
                vy = ((bl[0] - tl[0]) / finder_span, (bl[1] - tl[1]) / finder_span)
                cross = abs(vx[0] * vy[1] - vx[1] * vy[0])
                length_x, length_y = math.hypot(*vx), math.hypot(*vy)
                if min(length_x, length_y) < 0.7 or cross < length_x * length_y * 0.25:
                    continue
                scale_ratio = max(length_x, length_y) / min(length_x, length_y)
                if scale_ratio > 2.5:
                    continue
                geometry = abs(vx[0] * vy[0] + vx[1] * vy[1]) / (length_x * length_y)
                score = sum(item[3] for item in points) + geometry + abs(math.log(scale_ratio))
                if best is None or score < best[0]:
                    best = (score, tl, vx, vy)
    if best is None:
        return None
    _, tl, vx, vy = best
    far_edge = (module_count or grid_size()) - 3.5
    return [
        (tl[0] - 3.5 * vx[0] - 3.5 * vy[0], tl[1] - 3.5 * vx[1] - 3.5 * vy[1]),
        (tl[0] + far_edge * vx[0] - 3.5 * vy[0], tl[1] + far_edge * vx[1] - 3.5 * vy[1]),
        (tl[0] + far_edge * vx[0] + far_edge * vy[0], tl[1] + far_edge * vx[1] + far_edge * vy[1]),
        (tl[0] - 3.5 * vx[0] + far_edge * vy[0], tl[1] - 3.5 * vx[1] + far_edge * vy[1]),
    ]


def source_qr_to_destination_quad(
    qr_corners: Sequence[tuple[float, float]],
    source_size: tuple[int, int],
    output_size: int,
) -> list[tuple[float, float]]:
    """Convert source-image QR corners to the destination-quad model used by the UI."""
    square = ((0.0, 0.0), (output_size - 1.0, 0.0), (output_size - 1.0, output_size - 1.0), (0.0, output_size - 1.0))
    coefficients = perspective_coefficients(qr_corners, square)

    def project(point: tuple[float, float]) -> tuple[float, float]:
        x, y = point
        a, b, c, d, e, f, g, h = coefficients
        denominator = g * x + h * y + 1.0
        return ((a * x + b * y + c) / denominator, (d * x + e * y + f) / denominator)

    width, height = source_size
    return [project(point) for point in ((0.0, 0.0), (width - 1.0, 0.0), (width - 1.0, height - 1.0), (0.0, height - 1.0))]


def alignment_score(
    source_image: Image.Image,
    size: int,
    destination_quad: Sequence[tuple[float, float]],
    threshold: int,
    margin: int,
    anchors: Sequence[dict[str, object]] | None = None,
    spec: QRVersionSpec | None = None,
) -> float:
    """Measure correspondence with invariant modules of one QR version."""
    try:
        warped = warp_to_square(source_image, size, destination_quad, opacity=1.0, anchors=anchors)
    except ValueError:
        return float("-inf")
    probabilities = analyze_cells(
        warped,
        threshold=threshold,
        margin=margin,
        module_count=spec.grid_size if spec else None,
    )
    return _score_invariant_probabilities(probabilities, spec)


def _score_invariant_probabilities(
    probabilities: list[list[float]],
    spec: QRVersionSpec | None = None,
) -> float:
    spec = spec or active_spec()
    size = spec.grid_size
    alignment_centers = spec.alignment_centers
    weighted_score = 0.0
    total_weight = 0.0
    expected_cells = INVARIANTS if spec.version == active_spec().version else invariant_cells(spec)
    for (row, col), expected in expected_cells.items():
        # Finder and alignment modules are stronger anchors than separators.
        weight = 2.0 if (
            (row < 7 and col < 7)
            or (row < 7 and col >= size - 7)
            or (row >= size - 7 and col < 7)
            or any(abs(row - center_row) <= 2 and abs(col - center_col) <= 2
                   for center_row in alignment_centers for center_col in alignment_centers)
        ) else 1.0
        probability = probabilities[row][col]
        weighted_score += weight * (probability if expected else 1.0 - probability)
        total_weight += weight
    return weighted_score / total_weight if total_weight else 0.0


def detect_qr_version(
    warped: Image.Image,
    threshold: int,
    margin: int,
) -> tuple[int, dict[int, float]]:
    """Rank supported QR versions by their invariant-module agreement."""
    scores: dict[int, float] = {}
    for version, spec in QR_SPECS.items():
        scaled_margin = max(0, round(margin * spec.grid_size / 25))
        probabilities = analyze_cells(
            warped,
            threshold=threshold,
            margin=scaled_margin,
            module_count=spec.grid_size,
        )
        scores[version] = _score_invariant_probabilities(probabilities, spec)
    return max(scores, key=scores.get), scores


def _polygon_area(points: Sequence[tuple[float, float]]) -> float:
    return 0.5 * sum(
        points[index][0] * points[(index + 1) % 4][1]
        - points[(index + 1) % 4][0] * points[index][1]
        for index in range(4)
    )


def _transform_quad(
    points: Sequence[tuple[float, float]],
    dx: float = 0.0,
    dy: float = 0.0,
    scale: float = 1.0,
    angle: float = 0.0,
) -> list[tuple[float, float]]:
    center_x = sum(x for x, _ in points) / 4.0
    center_y = sum(y for _, y in points) / 4.0
    radians = math.radians(angle)
    result = []
    for x, y in points:
        local_x, local_y = (x - center_x) * scale, (y - center_y) * scale
        result.append((
            center_x + local_x * math.cos(radians) - local_y * math.sin(radians) + dx,
            center_y + local_x * math.sin(radians) + local_y * math.cos(radians) + dy,
        ))
    return result


AutoAdjustProgress = Callable[[int, int, float], None]


def auto_adjust_quad(
    source_image: Image.Image,
    initial_quad: Sequence[tuple[float, float]],
    size: int,
    threshold: int,
    margin: int,
    stop_event: Event | None = None,
    progress: AutoAdjustProgress | None = None,
    steps: Sequence[float] = (24.0, 12.0, 6.0, 3.0, 1.5, 0.75),
    anchors: Sequence[dict[str, object]] | None = None,
) -> tuple[list[tuple[float, float]], float, float, bool]:
    """Coordinate-descent alignment against the active QR version structures."""
    stop_event = stop_event or Event()
    best = [tuple(point) for point in initial_quad]
    minimum_area = size * size * 0.12

    def valid(candidate: Sequence[tuple[float, float]]) -> bool:
        return _polygon_area(candidate) > minimum_area

    best_score = alignment_score(source_image, size, best, threshold, margin, anchors)
    initial_score = best_score
    evaluations = 1
    estimated_total = 1 + len(steps) * 25 * 3
    if progress:
        progress(evaluations, estimated_total, best_score)

    for step in steps:
        improved = True
        passes = 0
        while improved and passes < 3:
            if stop_event.is_set():
                return best, initial_score, best_score, True
            improved = False
            passes += 1
            candidates: list[list[tuple[float, float]]] = []
            candidates.extend((
                _transform_quad(best, dx=-step),
                _transform_quad(best, dx=step),
                _transform_quad(best, dy=-step),
                _transform_quad(best, dy=step),
                _transform_quad(best, scale=1.0 - step / max(size, 1)),
                _transform_quad(best, scale=1.0 + step / max(size, 1)),
                _transform_quad(best, angle=-step / 6.0),
                _transform_quad(best, angle=step / 6.0),
            ))
            for corner in range(4):
                for delta_x, delta_y in ((-step, 0), (step, 0), (0, -step), (0, step)):
                    candidate = best[:]
                    x, y = candidate[corner]
                    candidate[corner] = (x + delta_x, y + delta_y)
                    candidates.append(candidate)

            pass_best, pass_score = best, best_score
            for candidate in candidates:
                if stop_event.is_set():
                    return best, initial_score, best_score, True
                if not valid(candidate):
                    continue
                score = alignment_score(source_image, size, candidate, threshold, margin, anchors)
                evaluations += 1
                if progress and evaluations % 4 == 0:
                    progress(evaluations, estimated_total, max(best_score, score))
                if score > pass_score + 0.00005:
                    pass_best, pass_score = candidate, score
            if pass_score > best_score + 0.00005:
                best, best_score = pass_best, pass_score
                improved = True
    if progress:
        progress(evaluations, max(evaluations, estimated_total), best_score)
    return best, initial_score, best_score, False


def matrix_image(matrix: list[list[int]], module_size: int = 16, quiet_zone: int = QUIET_ZONE) -> Image.Image:
    size = len(matrix)
    total = size + quiet_zone * 2
    image = Image.new("L", (total, total), 255)
    pixels = image.load()
    for row in range(size):
        for col in range(size):
            pixels[col + quiet_zone, row + quiet_zone] = 0 if matrix[row][col] else 255
    return image.resize((total * module_size, total * module_size), Image.Resampling.NEAREST)
