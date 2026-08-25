from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
import json
from pathlib import Path


@dataclass
class Project:
    project_format_version: int = 3
    qr_version: int = 2
    image_path: str | None = None
    alignment_history: list[dict[str, object]] = field(default_factory=list)
    quad: list[list[float]] = field(
        default_factory=lambda: [[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 1.0]]
    )
    opacity: float = 1.0
    threshold: int = 128
    contrast: float = 1.0
    sharpness: float = 1.0
    color_intensity: float = 1.0
    grayscale: bool = False
    binary_preview: bool = False
    accept_binary_payloads: bool = False
    continue_after_results: bool = True
    search_checkpoint: dict[str, object] | None = None
    candidates: list[dict[str, object]] = field(default_factory=list)
    finder_points: list[list[float]] = field(default_factory=list)
    anchors: list[dict[str, object]] = field(default_factory=list)
    anchor_radius: float = 0.14
    cell_margin: int = 3
    black_confidence: float = 0.72
    white_confidence: float = 0.28
    manual: dict[str, int] = field(default_factory=dict)
    probabilities: list[list[float]] | None = None

    @staticmethod
    def key(row: int, col: int) -> str:
        return f"{row},{col}"

    def manual_cells(self) -> dict[tuple[int, int], int]:
        result = {}
        for key, value in self.manual.items():
            row, col = (int(part) for part in key.split(",", 1))
            result[(row, col)] = int(value)
        return result

    def set_manual(self, row: int, col: int, value: int | None) -> None:
        key = self.key(row, col)
        if value is None:
            self.manual.pop(key, None)
        else:
            self.manual[key] = int(value)

    def save(self, path: str | Path) -> None:
        target = Path(path)
        temporary = target.with_suffix(target.suffix + ".tmp")
        temporary.write_text(
            json.dumps(asdict(self), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        temporary.replace(target)

    @classmethod
    def load(cls, path: str | Path) -> "Project":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Le fichier projet doit contenir un objet JSON.")
        allowed = {item.name for item in fields(cls)}
        project = cls(**{key: value for key, value in data.items() if key in allowed})
        project._validate()
        return project

    def _validate(self) -> None:
        if self.project_format_version > 3:
            raise ValueError("Ce projet a été créé par une version plus récente de QR Forensic.")
        if int(self.qr_version) not in (1, 2, 3, 4):
            raise ValueError("La version QR doit être comprise entre 1 et 4.")
        self.qr_version = int(self.qr_version)
        grid_size = 17 + 4 * self.qr_version
        if (
            not isinstance(self.quad, list)
            or len(self.quad) != 4
            or any(not isinstance(point, list) or len(point) != 2 for point in self.quad)
        ):
            raise ValueError("La perspective du projet est invalide.")
        self.quad = [[float(x), float(y)] for x, y in self.quad]
        if not isinstance(self.alignment_history, list):
            raise ValueError("L’historique d’alignement du projet est invalide.")
        for step in self.alignment_history:
            if not isinstance(step, dict):
                raise ValueError("Une étape d’alignement du projet est invalide.")
            quad = step.get("quad")
            if (
                not isinstance(quad, list)
                or len(quad) != 4
                or any(not isinstance(point, list) or len(point) != 2 for point in quad)
            ):
                raise ValueError("Une perspective mémorisée du projet est invalide.")
        if not isinstance(self.manual, dict):
            raise ValueError("Les corrections manuelles du projet sont invalides.")
        # Validate keys eagerly so malformed projects fail during loading rather
        # than later in the drawing loop.
        for key, value in self.manual.items():
            row, col = (int(part) for part in key.split(",", 1))
            if not (0 <= row < grid_size and 0 <= col < grid_size and int(value) in (0, 1)):
                raise ValueError(f"Correction de cellule invalide : {key}")
        if self.probabilities is not None:
            if len(self.probabilities) != grid_size or any(len(row) != grid_size for row in self.probabilities):
                raise ValueError(f"La matrice de probabilités doit mesurer {grid_size} × {grid_size}.")
            self.probabilities = [
                [max(0.0, min(1.0, float(value))) for value in row]
                for row in self.probabilities
            ]
