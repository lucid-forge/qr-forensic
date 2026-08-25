from __future__ import annotations

import json
import csv
import hashlib
import math
from os import cpu_count
from pathlib import Path
import queue
from threading import Event, Thread
from time import perf_counter, sleep
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Callable

from PIL import Image, ImageDraw, ImageTk

from .decoder import DecodeResult, decoder_name, decode_matrix
from .imaging import (
    align_quad_from_finder_centers,
    analyze_cells,
    alignment_score,
    auto_adjust_quad,
    detect_qr_corners,
    intelligent_sampling_candidates,
    matrix_image,
    optimize_tonal_settings,
    optimize_sampling_settings,
    prepare_source_image,
    source_qr_to_destination_quad,
    source_point_for_anchored_output,
    warp_to_square,
)
from .project import Project
from .qr_codec import (
    CODEWORD_INDEX_BY_CELL,
    CodewordInfo,
    SmartDecodeResult,
    describe_format,
    extract_codewords,
    smart_decode,
)
from .qr_spec import QR_SPECS, SUPPORTED_VERSIONS, get_spec
from .qr_structure import INVARIANTS, apply_format, make_matrix, rank_formats
from .search import AttemptSnapshot, SearchOutcome, activate_search_version, search_variants


DISPLAY_SIZE = 600
ANALYSIS_SIZE = 500
CANVAS_PAD = 20
HANDLE_RADIUS = 8
AUTO_QUALITY_MINIMUM = 0.62


class AttemptsWindow:
    """Live, throttled view of matrices submitted to the decoder."""

    MAX_VISIBLE_CANDIDATES = 1000

    def __init__(self, owner: tk.Tk) -> None:
        self.owner = owner
        self.window = tk.Toplevel(owner)
        self.window.title("Tentatives de décodage")
        self.window.geometry("1180x620")
        self.window.protocol("WM_DELETE_WINDOW", self.close_and_stop)
        self.photo: ImageTk.PhotoImage | None = None
        self.snapshots: dict[str, AttemptSnapshot] = {}
        self.candidate_items: dict[str, str] = {}
        self.candidate_occurrences: dict[str, int] = {}
        self.candidate_archive: dict[str, tuple[AttemptSnapshot, int]] = {}
        self.failure_items: list[str] = []

        body = ttk.Frame(self.window, padding=8)
        body.pack(fill=tk.BOTH, expand=True)
        left = ttk.Frame(body)
        left.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        self.preview = tk.Label(left, background="white", relief=tk.SUNKEN)
        self.preview.pack()
        self.summary_var = tk.StringVar(value="Aucune tentative")
        ttk.Label(left, textvariable=self.summary_var, wraplength=280).pack(fill=tk.X, pady=8)

        columns = ("attempt", "count", "format", "status", "score", "corrections", "confidence", "format_match", "payload", "hex")
        self.table = ttk.Treeview(body, columns=columns, show="headings", height=24)
        for column, title, width in (
            ("attempt", "Essai", 90),
            ("count", "Occurrences", 90),
            ("format", "Format", 80),
            ("status", "Résultat", 130),
            ("score", "Plausibilité", 90),
            ("corrections", "Corrections", 85),
            ("confidence", "Confiance", 85),
            ("format_match", "Corresp. format", 100),
            ("payload", "Contenu", 180),
            ("hex", "Octets hexadécimaux", 280),
        ):
            self.table.heading(column, text=title)
            self.table.column(column, width=width, anchor=tk.CENTER)
        scrollbar = ttk.Scrollbar(body, orient=tk.VERTICAL, command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        self.table.bind("<<TreeviewSelect>>", self._select_snapshot)
        self.table.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.LEFT, fill=tk.Y)

        actions = ttk.Frame(self.window, padding=(8, 0, 8, 8))
        actions.pack(fill=tk.X)
        ttk.Button(actions, text="Effacer l’historique", command=self.clear).pack(side=tk.LEFT)
        ttk.Button(actions, text="Exporter JSON", command=self.export_json).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Button(actions, text="Exporter CSV", command=self.export_csv).pack(side=tk.LEFT, padx=(4, 0))
        ttk.Button(actions, text="Fermer et arrêter", command=self.close_and_stop).pack(side=tk.RIGHT)
        ttk.Label(
            actions,
            text="Affichage échantillonné pour préserver les performances ; chaque matrice reste réellement testée.",
        ).pack(side=tk.LEFT, padx=12)

    def show(self) -> None:
        self.window.deiconify()
        self.window.lift()

    def close_and_stop(self) -> None:
        """Closing the attempts window also cancels the work it represents."""
        owner = self.owner
        if hasattr(owner, "stop_search"):
            owner.stop_search()
        if hasattr(owner, "_hide_busy"):
            owner._hide_busy()
        if hasattr(owner, "search_label"):
            owner.search_label.configure(text="Arrêt demandé — fermeture de la recherche en masse…")
        if hasattr(owner, "status_var"):
            owner.status_var.set("Arrêt de la recherche en masse demandé.")
        self.summary_var.set("Arrêt demandé — le lot en cours va se terminer puis les processus seront libérés.")
        self.window.withdraw()

    def clear(self) -> None:
        self.table.delete(*self.table.get_children())
        self.snapshots.clear()
        self.candidate_items.clear()
        self.candidate_occurrences.clear()
        self.candidate_archive.clear()
        self.failure_items.clear()
        self.summary_var.set("Aucune tentative")

    @property
    def unique_candidate_count(self) -> int:
        return len(self.candidate_archive)

    @staticmethod
    def _candidate_score(snapshot: AttemptSnapshot) -> float:
        return (
            snapshot.plausibility * 0.60
            + snapshot.confidence * 0.25
            + snapshot.format_match * 0.15
            - min(20, snapshot.corrected_count) * 0.005
        )

    def _values(self, snapshot: AttemptSnapshot, occurrences: int) -> tuple[str, ...]:
        format_label = "brut" if snapshot.format_bits is None else str(snapshot.format_bits)
        return (
            f"{snapshot.attempt:,}", str(occurrences), format_label, snapshot.status,
            f"{snapshot.plausibility * 100:.0f} %", str(snapshot.corrected_count),
            f"{snapshot.confidence * 100:.0f} %", f"{snapshot.format_match * 100:.0f} %",
            snapshot.payload_preview, snapshot.raw_hex,
        )

    def _display_snapshot(self, snapshot: AttemptSnapshot) -> None:
        image = matrix_image(snapshot.matrix, module_size=8)
        self.photo = ImageTk.PhotoImage(image)
        self.preview.configure(image=self.photo)
        format_label = "brut" if snapshot.format_bits is None else str(snapshot.format_bits)
        total = max(1, snapshot.total_variants)
        self.summary_var.set(
            f"Essai {snapshot.attempt:,} — variante {snapshot.variant:,}/{total:,} — "
            f"format {format_label} — {snapshot.status}"
            + (f"\n{snapshot.payload_preview}" if snapshot.payload_preview else "")
            + (f"\nHEX : {snapshot.raw_hex}" if snapshot.raw_hex else "")
            + (f"\nScore classé : {self._candidate_score(snapshot) * 100:.1f} %" if snapshot.raw_hex else "")
        )

    def _select_snapshot(self, _event=None) -> None:
        selected = self.table.selection()
        if selected and selected[0] in self.snapshots:
            self._display_snapshot(self.snapshots[selected[0]])

    def append(self, snapshot: AttemptSnapshot, occurrences: int = 1) -> None:
        self._display_snapshot(snapshot)
        candidate_key = snapshot.raw_hex
        if candidate_key:
            previous, previous_occurrences = self.candidate_archive.get(candidate_key, (snapshot, 0))
            best = snapshot if self._candidate_score(snapshot) > self._candidate_score(previous) else previous
            total_occurrences = previous_occurrences + max(1, occurrences)
            self.candidate_archive[candidate_key] = (best, total_occurrences)
            if candidate_key in self.candidate_items:
                item_id = self.candidate_items[candidate_key]
                self.candidate_occurrences[candidate_key] = total_occurrences
                self.snapshots[item_id] = best
                self.table.item(item_id, values=self._values(best, total_occurrences))
                self._resort_candidates()
            else:
                # Once the visible table is full, keep low-ranked candidates
                # only in the export archive. Rebuilding 1,000 Tk rows for
                # every new payload would otherwise dominate decoding time.
                visible_scores = (
                    [self._candidate_score(self.snapshots[item_id]) for item_id in self.candidate_items.values()]
                    if self.candidate_items else []
                )
                if len(self.candidate_items) < self.MAX_VISIBLE_CANDIDATES:
                    item_id = self.table.insert("", 0, values=self._values(best, total_occurrences))
                    self.candidate_items[candidate_key] = item_id
                    self.candidate_occurrences[candidate_key] = total_occurrences
                    self.snapshots[item_id] = best
                    self._resort_candidates()
                elif visible_scores and self._candidate_score(best) > min(visible_scores):
                    self._rebuild_visible_candidates()
            return
        item_id = self.table.insert(
            "",
            tk.END,
            values=self._values(snapshot, 0),
        )
        self.snapshots[item_id] = snapshot
        self.failure_items.append(item_id)
        if len(self.failure_items) > 1000:
            expired = self.failure_items.pop(0)
            self.snapshots.pop(expired, None)
            self.table.delete(expired)
        self.table.yview_moveto(1.0)

    def _rebuild_visible_candidates(self) -> None:
        for item_id in self.candidate_items.values():
            self.snapshots.pop(item_id, None)
            self.table.delete(item_id)
        self.candidate_items.clear()
        self.candidate_occurrences.clear()
        ranked = sorted(
            self.candidate_archive.items(),
            key=lambda item: self._candidate_score(item[1][0]),
            reverse=True,
        )[:self.MAX_VISIBLE_CANDIDATES]
        for index, (raw_hex, (snapshot, occurrences)) in enumerate(ranked):
            item_id = self.table.insert("", index, values=self._values(snapshot, occurrences))
            self.candidate_items[raw_hex] = item_id
            self.candidate_occurrences[raw_hex] = occurrences
            self.snapshots[item_id] = snapshot

    def _resort_candidates(self) -> None:
        ranked = sorted(
            self.candidate_items.items(),
            key=lambda item: self._candidate_score(self.snapshots[item[1]]),
            reverse=True,
        )
        for index, (_key, item_id) in enumerate(ranked):
            self.table.move(item_id, "", index)

    def candidate_records(self) -> list[dict[str, object]]:
        records = []
        archive = getattr(self, "candidate_archive", None)
        if archive is None:
            archive = {
                raw_hex: (
                    self.snapshots[item_id],
                    self.candidate_occurrences.get(raw_hex, 1),
                )
                for raw_hex, item_id in self.candidate_items.items()
            }
        ranked = sorted(
            archive.items(),
            key=lambda item: self._candidate_score(item[1][0]),
            reverse=True,
        )
        for raw_hex, (snapshot, occurrences) in ranked:
            description = describe_format(snapshot.format_bits) if snapshot.format_bits is not None else None
            records.append({
                "text": snapshot.payload_preview,
                "raw_hex": raw_hex,
                "occurrences": occurrences,
                "plausibility": snapshot.plausibility,
                "ranking_score": self._candidate_score(snapshot),
                "corrected_count": snapshot.corrected_count,
                "confidence": snapshot.confidence,
                "format_match": snapshot.format_match,
                "format_bits": snapshot.format_bits,
                "ecc_level": description.ecc_level if description else None,
                "mask": description.mask if description else None,
                "parameters": snapshot.parameters,
                "matrix": snapshot.matrix,
                "attempt": snapshot.attempt,
                "variant": snapshot.variant,
                "total_variants": snapshot.total_variants,
                "status": snapshot.status,
            })
        return records

    def load_candidate_records(self, records: list[dict[str, object]]) -> None:
        self.clear()
        for record in records:
            matrix = record.get("matrix")
            if not isinstance(matrix, list):
                continue
            snapshot = AttemptSnapshot(
                attempt=int(record.get("attempt", 0)),
                variant=int(record.get("variant", 0)),
                total_variants=int(record.get("total_variants", 0)),
                format_bits=record.get("format_bits"),
                status=str(record.get("status", "candidat restauré")),
                matrix=matrix,
                payload_preview=str(record.get("text", "")),
                raw_hex=str(record.get("raw_hex", "")),
                plausibility=float(record.get("plausibility", 0.0)),
                corrected_count=int(record.get("corrected_count", 0)),
                confidence=float(record.get("confidence", 0.0)),
                format_match=float(record.get("format_match", 0.0)),
                parameters=dict(record.get("parameters", {})),
            )
            if snapshot.raw_hex:
                self.candidate_archive[snapshot.raw_hex] = (
                    snapshot,
                    max(1, int(record.get("occurrences", 1))),
                )
        self._rebuild_visible_candidates()

    def export_json(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Exporter les candidats",
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
        )
        if path:
            try:
                Path(path).write_text(json.dumps(self.candidate_records(), indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception as error:
                messagebox.showerror("Export JSON", f"Impossible d’exporter les résultats :\n{error}", parent=self.window)

    def export_csv(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Exporter les candidats",
            defaultextension=".csv",
            filetypes=[("CSV", "*.csv")],
        )
        if not path:
            return
        records = self.candidate_records()
        columns = (
            "text", "raw_hex", "occurrences", "plausibility", "ranking_score",
            "corrected_count", "confidence", "format_match", "format_bits",
            "ecc_level", "mask", "parameters", "matrix",
        )
        try:
            with Path(path).open("w", newline="", encoding="utf-8-sig") as stream:
                writer = csv.DictWriter(stream, fieldnames=columns)
                writer.writeheader()
                for record in records:
                    row = {column: record.get(column) for column in columns}
                    row["parameters"] = json.dumps(row["parameters"], ensure_ascii=False, sort_keys=True)
                    row["matrix"] = "/".join("".join(str(bit) for bit in line) for line in row["matrix"])
                    writer.writerow(row)
        except Exception as error:
            messagebox.showerror("Export CSV", f"Impossible d’exporter les résultats :\n{error}", parent=self.window)


class SmartDecodeWindow:
    PALETTE = (
        "#ffd6d6", "#ffe4bf", "#fff4b8", "#dff4bd", "#c8efd5", "#c6eeee",
        "#cce1ff", "#d9d5ff", "#ead2f2", "#f4cee2", "#ddd9cf",
    )

    def __init__(self, owner: "QRReconstructorApp") -> None:
        self.owner = owner
        self.window = tk.Toplevel(owner)
        self.window.title("Décodage QR intelligent")
        self.window.geometry("1120x860")
        self.window.protocol("WM_DELETE_WINDOW", self.window.withdraw)
        self.map_photo: ImageTk.PhotoImage | None = None
        self.unmasked_photo: ImageTk.PhotoImage | None = None
        self.worker: Thread | None = None
        self.stop_event = Event()
        self.queue: queue.Queue[tuple[str, object]] = queue.Queue()
        style = ttk.Style(self.window)
        style.configure(
            "SmartNormal.TButton", font=("Segoe UI", 13, "bold"),
            foreground="#ffffff", background="#006fc9", padding=(16, 14),
        )
        style.map(
            "SmartNormal.TButton",
            background=[("active", "#078bea"), ("disabled", "#8aa6bc")],
            foreground=[("active", "#ffffff"), ("disabled", "#e5edf4")],
        )
        style.configure(
            "SmartAdvanced.TButton", font=("Segoe UI", 13, "bold"),
            foreground="#ffffff", background="#6330c5", padding=(16, 14),
        )
        style.map(
            "SmartAdvanced.TButton",
            background=[("active", "#7c49df"), ("disabled", "#9b8ab8")],
            foreground=[("active", "#ffffff"), ("disabled", "#eee9f6")],
        )
        style.configure(
            "SmartStop.TButton", font=("Segoe UI Semibold", 10),
            foreground="white", background="#b42332", padding=(12, 10),
        )
        style.map("SmartStop.TButton", background=[("active", "#d12d40"), ("disabled", "#b99da0")])

        header = ttk.Frame(self.window, padding=(14, 12, 14, 6))
        header.pack(fill=tk.X)
        ttk.Label(header, text="Moteur intelligent", font=("Segoe UI Semibold", 18)).pack(anchor=tk.W)
        ttk.Label(
            header,
            text="Choisissez une analyse rapide ou une exploration étendue des seuils, marges et corrections.",
        ).pack(anchor=tk.W, pady=(2, 0))

        actions = ttk.LabelFrame(self.window, text="1 · Choisir le traitement", padding=10)
        actions.pack(fill=tk.X, padx=12, pady=(2, 6))
        normal = ttk.Frame(actions)
        normal.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 6))
        advanced = ttk.Frame(actions)
        advanced.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=6)
        controls = ttk.Frame(actions)
        controls.pack(side=tk.RIGHT, fill=tk.Y, padx=(8, 0))
        self.normal_button = ttk.Button(
            normal, text="▶  Intelligent normal", command=self.start_normal_decode,
            style="SmartNormal.TButton",
        )
        self.normal_button.pack(fill=tk.X)
        ttk.Label(
            normal, text="RAPIDE · grille actuelle · 8 formats",
            wraplength=330, font=("Segoe UI Semibold", 10), foreground="#075985",
        ).pack(anchor=tk.W, pady=(5, 0))
        self.advanced_button = ttk.Button(
            advanced, text="✦  Intelligent avancé", command=self.start_all_decode,
            style="SmartAdvanced.TButton",
        )
        self.advanced_button.pack(fill=tk.X)
        ttk.Label(
            advanced, text="COMPLET · 9 seuils/marges · biais · 32 formats",
            wraplength=360, font=("Segoe UI Semibold", 10), foreground="#5b21b6",
        ).pack(anchor=tk.W, pady=(5, 0))
        self.stop_button = ttk.Button(
            controls, text="■ Arrêter", command=self.stop, state=tk.DISABLED,
            style="SmartStop.TButton",
        )
        self.stop_button.pack(fill=tk.X)

        dashboard = ttk.LabelFrame(self.window, text="2 · Traitement en cours", padding=10)
        dashboard.pack(fill=tk.X, padx=12, pady=6)
        progress_info = ttk.Frame(dashboard)
        progress_info.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 12))
        self.run_mode_var = tk.StringVar(value="Prêt — choisissez Normal ou Avancé")
        self.progress_text_var = tk.StringVar(value="0 %")
        self.phase_var = tk.StringVar(value="Aucun calcul en cours")
        self.stats_var = tk.StringVar(value="0 résolution · 0 candidat")
        ttk.Label(progress_info, textvariable=self.run_mode_var, font=("Segoe UI Semibold", 11)).pack(anchor=tk.W)
        progress_line = ttk.Frame(progress_info)
        progress_line.pack(fill=tk.X, pady=(7, 3))
        self.progress_var = tk.DoubleVar(value=0)
        self.progress_bar = ttk.Progressbar(progress_line, variable=self.progress_var, maximum=100)
        self.progress_bar.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(progress_line, textvariable=self.progress_text_var, width=8, anchor=tk.E).pack(side=tk.LEFT, padx=(8, 0))
        ttk.Label(progress_info, textvariable=self.phase_var, wraplength=620).pack(anchor=tk.W)
        ttk.Label(progress_info, textvariable=self.stats_var).pack(anchor=tk.W, pady=(3, 0))
        self.progress_chart = tk.Canvas(
            dashboard, width=330, height=108, background="#101b2d",
            highlightthickness=1, highlightbackground="#30445f",
        )
        self.progress_chart.pack(side=tk.RIGHT)
        self.progress_chart.bind("<Configure>", lambda _event: self._draw_progress_chart())
        self.progress_history: list[tuple[float, float]] = []
        self.best_live_score = 0.0
        self.last_chart_percent = -1.0

        toolbar = ttk.LabelFrame(self.window, text="3 · Test ciblé et options", padding=8)
        toolbar.pack(fill=tk.X, padx=12, pady=6)
        ttk.Label(toolbar, text="Format :").pack(side=tk.LEFT)
        self.format_var = tk.StringVar()
        self.format_combo = ttk.Combobox(toolbar, state="readonly", width=32, textvariable=self.format_var)
        self.format_combo.pack(side=tk.LEFT, padx=5)
        self.format_combo.bind("<<ComboboxSelected>>", lambda _event: self.refresh())
        ttk.Button(toolbar, text="Actualiser", command=self.refresh_from_owner).pack(side=tk.LEFT, padx=3)
        ttk.Button(toolbar, text="Tester ce format", command=self.start_selected_decode).pack(side=tk.LEFT, padx=3)
        self.hybrid_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            toolbar,
            text="Relais combinatoire",
            variable=self.hybrid_var,
        ).pack(side=tk.LEFT, padx=5)
        self.animated_map_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            toolbar,
            text="Carte des codewords animée (1 s)",
            variable=self.animated_map_var,
            command=self.refresh,
        ).pack(side=tk.LEFT, padx=8)
        analysis_body = ttk.Frame(self.window, padding=(8, 0))
        analysis_body.pack(fill=tk.BOTH, expand=True)
        previews = ttk.Frame(analysis_body)
        previews.pack(side=tk.LEFT, fill=tk.Y, padx=(0, 8))
        left = ttk.LabelFrame(previews, text="Carte des codewords", padding=5)
        right = ttk.LabelFrame(previews, text="Matrice démasquée", padding=5)
        left.pack(side=tk.LEFT, padx=(0, 8))
        right.pack(side=tk.LEFT)
        self.map_label = ttk.Label(left)
        self.map_label.pack()
        self.unmasked_label = ttk.Label(right)
        self.unmasked_label.pack()
        ttk.Label(
            previews,
            text="Animation : bleu = testé · orange = effacé · violet = bit Chase",
            wraplength=500,
        ).pack(side=tk.BOTTOM, fill=tk.X, pady=(5, 0))

        table_frame = ttk.LabelFrame(analysis_body, text="Confiance des codewords", padding=6)
        table_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)
        columns = ("index", "value", "confidence", "role", "coordinates")
        self.table = ttk.Treeview(table_frame, columns=columns, show="headings", height=10)
        for column, title, width in (
            ("index", "Index", 50),
            ("value", "Valeur", 70),
            ("confidence", "Confiance", 90),
            ("role", "Rôle", 75),
            ("coordinates", "Modules", 220),
        ):
            self.table.heading(column, text=title)
            self.table.column(column, width=width, anchor=tk.W if column == "coordinates" else tk.CENTER)
        scrollbar = ttk.Scrollbar(table_frame, command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        self.table.tag_configure("low", background="#fee2e2", foreground="#991b1b")
        self.table.tag_configure("medium", background="#fef3c7", foreground="#92400e")
        self.table.tag_configure("high", background="#dcfce7", foreground="#166534")
        self.table.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        scrollbar.pack(side=tk.LEFT, fill=tk.Y)

        self.status_var = tk.StringVar(value="Analyse inactive")
        ttk.Label(self.window, textvariable=self.status_var, padding=(8, 0)).pack(fill=tk.X)
        self.result = tk.Text(self.window, height=4, wrap=tk.WORD)
        self.result.pack(fill=tk.X, padx=8, pady=(4, 8))
        self.probabilities: list[list[float]] = []
        self.manual: dict[tuple[int, int], int] = {}
        self.format_labels: dict[str, int] = {}
        self.search_started = perf_counter()
        self.refresh_from_owner()
        self.window.after(100, self._poll)

    def show(self) -> None:
        self.window.deiconify()
        self.window.lift()

    def selected_format(self) -> int:
        return self.format_labels.get(self.format_var.get(), 0)

    def refresh_from_owner(self) -> None:
        self.probabilities = [row[:] for row in self.owner.probabilities]
        self.manual = dict(self.owner.project.manual_cells())
        formats = rank_formats(self.probabilities, self.manual)[:8]
        self.format_labels = {}
        labels = []
        for rank, bits in enumerate(formats, start=1):
            description = describe_format(bits)
            label = f"{bits:02d} — {description.ecc_level}, masque {description.mask} (rang {rank})"
            labels.append(label)
            self.format_labels[label] = bits
        self.format_combo.configure(values=labels)
        if labels:
            self.format_var.set(labels[0])
        self.refresh()

    def refresh(self) -> None:
        if not self.probabilities:
            return
        format_bits = self.selected_format()
        matrix = make_matrix(self.probabilities, self.manual)
        matrix = apply_format(matrix, format_bits)
        _, information, unmasked = extract_codewords(matrix, self.probabilities, format_bits)
        self._draw_map(unmasked, information)
        self.unmasked_photo = ImageTk.PhotoImage(matrix_image(unmasked, module_size=7))
        self.unmasked_label.configure(image=self.unmasked_photo)
        self.table.delete(*self.table.get_children())
        for item in information:
            coordinates = " ".join(f"{row+1},{col+1}" for row, col in item.coordinates)
            confidence_tag = "low" if item.confidence < 0.25 else "medium" if item.confidence < 0.55 else "high"
            self.table.insert(
                "",
                tk.END,
                values=(item.index, f"0x{item.value:02X}", f"{item.confidence*100:.1f} %", "ECC" if item.is_ecc else "donnée", coordinates),
                tags=(confidence_tag,),
            )
        description = describe_format(format_bits)
        self.status_var.set(
            f"Format {format_bits} : correction {description.ecc_level}, masque {description.mask}, "
            f"{description.data_codewords} octets de données + {description.ecc_codewords} ECC"
        )

    def _draw_map(
        self,
        unmasked: list[list[int]],
        information: list[CodewordInfo],
        active: set[int] | None = None,
        erased: set[int] | None = None,
        flipped: set[int] | None = None,
    ) -> None:
        module = 8
        grid_size = len(unmasked)
        size = grid_size * module
        image = Image.new("RGB", (size, size), "#eeeeee")
        draw = ImageDraw.Draw(image)
        confidence = {item.index: item.confidence for item in information}
        active = active or set()
        erased = erased or set()
        flipped = flipped or set()
        for row in range(grid_size):
            for col in range(grid_size):
                index = CODEWORD_INDEX_BY_CELL.get((row, col))
                if index is None:
                    fill = "#c8c8c8"
                else:
                    base = self.PALETTE[index % len(self.PALETTE)]
                    if index in flipped:
                        fill = "#a855f7"
                    elif index in erased:
                        fill = "#f59e0b"
                    elif index in active:
                        fill = "#38bdf8"
                    else:
                        fill = "#ff7777" if confidence.get(index, 0) < 0.25 else base
                x1, y1 = col * module, row * module
                draw.rectangle((x1, y1, x1 + module, y1 + module), fill=fill, outline="#888888")
                if index is not None:
                    bit_color = "black" if unmasked[row][col] else "white"
                    draw.ellipse((x1+3, y1+3, x1+module-3, y1+module-3), fill=bit_color, outline="#444444")
        self.map_photo = ImageTk.PhotoImage(image)
        self.map_label.configure(image=self.map_photo)

    def _set_running(self, running: bool) -> None:
        state = tk.DISABLED if running else tk.NORMAL
        self.normal_button.configure(state=state)
        self.advanced_button.configure(state=state)
        self.stop_button.configure(state=tk.NORMAL if running else tk.DISABLED)

    def _reset_dashboard(self, mode: str) -> None:
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate")
        self.progress_var.set(0)
        self.progress_text_var.set("0 %")
        self.run_mode_var.set(mode)
        self.phase_var.set("Préparation des matrices et des stratégies…")
        self.stats_var.set("0 résolution · 0 candidat")
        self.progress_history = [(0.0, 0.0)]
        self.best_live_score = 0.0
        self.last_chart_percent = -1.0
        self._draw_progress_chart()
        self._set_running(True)

    def _record_progress(self, percent: float, score: float | None = None) -> None:
        percent = max(0.0, min(100.0, percent))
        if score is None and percent < 100.0 and percent - self.last_chart_percent < 0.25:
            return
        if score is not None:
            self.best_live_score = max(self.best_live_score, max(0.0, min(1.0, score)))
        self.last_chart_percent = percent
        self.progress_history.append((percent, self.best_live_score * 100.0))
        if len(self.progress_history) > 160:
            self.progress_history = self.progress_history[::2]
        self._draw_progress_chart()

    def _draw_progress_chart(self) -> None:
        if not hasattr(self, "progress_chart"):
            return
        canvas = self.progress_chart
        canvas.delete("all")
        width = max(10, canvas.winfo_width())
        height = max(10, canvas.winfo_height())
        pad = 12
        canvas.create_line(pad, height - pad, width - pad, height - pad, fill="#52677f")
        canvas.create_line(pad, pad, pad, height - pad, fill="#52677f")
        canvas.create_text(pad + 4, pad, text="100%", fill="#8fa7bf", anchor=tk.NW, font=("Segoe UI", 7))
        if len(self.progress_history) > 1:
            completion_points = []
            score_points = []
            denominator = max(1, len(self.progress_history) - 1)
            for index, (completion, score) in enumerate(self.progress_history):
                x = pad + index * (width - 2 * pad) / denominator
                completion_points.extend((x, height - pad - completion * (height - 2 * pad) / 100.0))
                score_points.extend((x, height - pad - score * (height - 2 * pad) / 100.0))
            canvas.create_line(*completion_points, fill="#38bdf8", width=3, smooth=True)
            canvas.create_line(*score_points, fill="#4ade80", width=2, smooth=True)
        canvas.create_text(width - pad, pad, text="bleu: avance  vert: score", fill="#c7d6e5", anchor=tk.NE, font=("Segoe UI", 7))

    def stop(self) -> None:
        self.stop_event.set()
        if self.worker and self.worker.is_alive():
            self.phase_var.set("Arrêt demandé — fin de la résolution en cours…")

    def start_selected_decode(self) -> None:
        if not self.owner.analysis_ready:
            messagebox.showinfo("Intelligent", "Lancez d’abord l’étape Analyser.", parent=self.window)
            return
        if self.worker and self.worker.is_alive():
            return
        self.stop_event.clear()
        format_bits = self.selected_format()
        probabilities = [row[:] for row in self.probabilities]
        manual = dict(self.manual)
        revision = self.owner.state_revision
        self.status_var.set("Recherche Reed–Solomon avec effacements…")
        self.result.delete("1.0", tk.END)
        self._reset_dashboard("Test ciblé — format sélectionné")
        self.progress_bar.configure(mode="indeterminate")
        self.progress_bar.start(12)
        self.progress_text_var.set("en cours")
        self.search_started = perf_counter()
        self.owner.show_attempts_window(clear=True)

        def work() -> None:
            try:
                seen: set[tuple[bytes, bytes]] = set()

                def candidate(decoded: SmartDecodeResult) -> None:
                    key = (decoded.payload.raw_bytes, decoded.corrected_codewords)
                    if key not in seen:
                        seen.add(key)
                        self.queue.put(("candidate", (decoded, f"format {format_bits}", revision)))

                outcome = smart_decode(
                    probabilities,
                    manual,
                    format_bits,
                    max_trials=5000,
                    stop_event=self.stop_event,
                    accept_binary=self.owner.project.accept_binary_payloads,
                    continue_after_results=self.owner.project.continue_after_results,
                    candidate_callback=candidate,
                )
                self.queue.put(("done", (outcome, f"format {format_bits}", revision)))
            except Exception as error:
                self.queue.put(("error", (revision, error.__class__.__name__, str(error))))

        self.worker = Thread(target=work, daemon=True)
        self.worker.start()

    @staticmethod
    def _probability_variant(
        source: list[list[float]],
        bias: float = 0.0,
        temperature: float = 1.0,
    ) -> list[list[float]]:
        result = []
        for row in source:
            output_row = []
            for probability in row:
                clipped = min(0.998, max(0.002, probability))
                logit = math.log(clipped / (1.0 - clipped))
                adjusted = 1.0 / (1.0 + math.exp(-(logit / temperature + bias * 5.0)))
                output_row.append(adjusted)
            result.append(output_row)
        return result

    def start_normal_decode(self) -> None:
        self._start_automatic_decode(advanced=False)

    def start_all_decode(self) -> None:
        self._start_automatic_decode(advanced=True)

    def _start_automatic_decode(self, advanced: bool) -> None:
        if not self.owner.analysis_ready:
            messagebox.showinfo("Intelligent", "Lancez d’abord l’étape Analyser.", parent=self.window)
            return
        if self.worker and self.worker.is_alive():
            return
        # Synchronize the data without rebuilding the two detailed previews a
        # second time. show_smart_window already refreshed them before calling
        # this method, and rendering twice delayed the first progress update.
        self.probabilities = [row[:] for row in self.owner.probabilities]
        self.manual = dict(self.owner.project.manual_cells())
        self.stop_event.clear()
        probabilities = [row[:] for row in self.probabilities]
        manual = dict(self.manual)
        revision = self.owner.state_revision
        mode_label = "Intelligent avancé" if advanced else "Intelligent normal"
        self.status_var.set(f"Préparation — {mode_label.lower()}…")
        self.result.delete("1.0", tk.END)
        self._reset_dashboard(mode_label)
        self.search_started = perf_counter()
        self.owner.show_attempts_window(clear=True)

        def work() -> None:
            try:
                sampling_variants = []
                if advanced:
                    self.queue.put(("preparing_sampling", revision))
                    sampling_variants = self.owner.intelligent_sampling_variants()
                    if self.stop_event.is_set():
                        self.queue.put(("stopped", (0, 1, revision)))
                        return
                ranked_formats = rank_formats(probabilities, manual)
                if not advanced:
                    ranked_formats = ranked_formats[:8]
                variants = [("probabilités originales", probabilities)]
                if advanced:
                    for bias in (-0.18, -0.12, -0.08, -0.04, 0.04, 0.08, 0.12, 0.18):
                        variants.append((
                            f"biais {bias:+.2f}",
                            self._probability_variant(probabilities, bias=bias),
                        ))
                    variants.extend(sampling_variants)
                plans = [
                    (strategy, format_bits, variant)
                    for format_bits in ranked_formats
                    for strategy, variant in variants
                ]
                self._run_all_decode_work(plans, manual, revision, advanced)
            except Exception as error:
                self.queue.put(("error", (revision, error.__class__.__name__, str(error))))

        self.worker = Thread(target=work, daemon=True)
        self.worker.start()

    def _run_all_decode_work(self, plans, manual, revision, advanced: bool) -> None:
        # Explore broadly with cheap passes, then reserve expensive Chase/GMD
        # searches for the best-ranked formats. This keeps the UI responsive
        # and avoids applying 800 RS trials to hundreds of weak matrices.
        format_order = list(dict.fromkeys(format_bits for _strategy, format_bits, _variant in plans))
        if advanced:
            medium_formats = set(format_order[:12])
            deep_formats = set(format_order[:4])
            stages = (
                ("direct", 1, plans),
                ("correction légère", 12, plans),
                ("correction moyenne", 80, [plan for plan in plans if plan[1] in medium_formats]),
                (
                    "correction approfondie", 800,
                    [
                        plan for plan in plans
                        if plan[1] in deep_formats and not plan[0].startswith("biais ")
                    ],
                ),
            )
        else:
            stages = tuple((name, budget, plans) for name, budget in (
                ("direct", 1), ("correction légère", 12),
                ("correction moyenne", 80), ("correction approfondie", 800),
            ))
        total_passes = sum(len(stage_plans) for _name, _budget, stage_plans in stages)
        self.queue.put(("prepared", (total_passes, revision)))
        completed = 0
        last_message = "Aucun essai"
        best_outcome = None
        best_detail = ""
        best_score = -1.0
        completed_budget: dict[tuple[str, int, int], int] = {}
        last_animation = 0.0

        def candidate(decoded: SmartDecodeResult, detail: str) -> None:
            self.queue.put(("candidate", (decoded, detail, revision)))

        for stage_name, trial_budget, stage_plans in stages:
            for strategy, format_bits, variant in stage_plans:
                if self.stop_event.is_set():
                    if best_outcome:
                        self.queue.put(("done", (best_outcome, best_detail + " — arrêté", revision)))
                    else:
                        self.queue.put(("stopped", (completed, total_passes, revision)))
                    return
                completed += 1
                if completed % 4 == 0:
                    sleep(0.001)
                label = f"{stage_name} · {strategy}"
                self.queue.put(("progress", (completed, total_passes, label, format_bits, revision)))
                plan_key = (strategy, format_bits, id(variant))
                start_trial = completed_budget.get(plan_key, 0)

                def animate_trial(
                    trial: int,
                    flips: tuple[tuple[int, int], ...],
                    erasures: tuple[int, ...],
                    current_variant=variant,
                    current_format=format_bits,
                ) -> None:
                    nonlocal last_animation
                    now = perf_counter()
                    if now - last_animation < 1.0:
                        return
                    last_animation = now
                    self.queue.put((
                        "map_animation",
                        (current_variant, current_format, trial, flips, erasures, revision),
                    ))

                decoded, information, message = smart_decode(
                    variant,
                    manual,
                    format_bits,
                    max_trials=trial_budget,
                    start_trial=start_trial,
                    stop_event=self.stop_event,
                    accept_binary=self.owner.project.accept_binary_payloads,
                    continue_after_results=self.owner.project.continue_after_results,
                    candidate_callback=lambda item, d=f"{label}, format {format_bits}": candidate(item, d),
                    trial_callback=animate_trial,
                )
                completed_budget[plan_key] = max(start_trial, trial_budget)
                if decoded:
                    detail = f"{strategy}, format {format_bits}, {stage_name}"
                    score = DecodeResult(
                        decoded.payload.text,
                        decoded.payload.raw_bytes,
                        encoding_hint=(decoded.payload.encoding_names[-1] if decoded.payload.encoding_names else None),
                    ).assessment.score
                    if score > best_score:
                        best_outcome = (decoded, information, message)
                        best_detail = detail
                        best_score = score
                    if not self.owner.project.continue_after_results:
                        self.queue.put(("done", (best_outcome, best_detail, revision)))
                        return
                last_message = f"{label}, format {format_bits}: {message}"
        if best_outcome:
            self.queue.put(("done", (best_outcome, best_detail, revision)))
            return
        self.queue.put(("exhausted", (len(plans), last_message, revision)))

    def _display_outcome(
        self,
        outcome: tuple[SmartDecodeResult | None, list[CodewordInfo], str],
        strategy: str,
    ) -> None:
        decoded, _information, message = outcome
        self.progress_bar.stop()
        self.progress_bar.configure(mode="determinate")
        self._set_running(False)
        self.status_var.set(f"{strategy} — {message}")
        if decoded:
            self.owner.codeword_error_positions = (
                set(decoded.erased_positions)
                | set(decoded.corrected_positions)
                | {codeword for codeword, _bit in decoded.flipped_bits}
            )
            self.owner.redraw()
            payload = decoded.payload
            decode_result = DecodeResult(
                payload.text,
                payload.raw_bytes,
                "QR Code (Reed–Solomon)",
                encoding_hint=payload.encoding_names[-1] if payload.encoding_names else None,
            )
            assessment = decode_result.assessment
            details = (
                f"{assessment.display_text}\n"
                f"HEX : {assessment.raw_hex}\n\nStratégie : {strategy}\n"
                f"Modes : {', '.join(payload.mode_names)}\n"
                f"Effacements : {decoded.erased_positions}\n"
                f"Bits Chase inversés : {decoded.flipped_bits or 'aucun'}\n"
                f"Positions corrigées : {decoded.corrected_positions}\n"
                f"Validations : {', '.join(decoded.validation_checks)}\n"
                f"Essais RS : {decoded.trials}"
            )
            self.result.insert(tk.END, details)
            self.owner._show_result(decode_result, decoded.matrix)
            self.progress_var.set(100)
            self.progress_text_var.set("100 %")
            self.phase_var.set("Décodage terminé — résultat valide trouvé")
            self._record_progress(100.0, assessment.score)
        else:
            self.result.insert(tk.END, message)
            self.phase_var.set("Traitement terminé sans résultat valide")

    def _poll(self) -> None:
        try:
            # A producer can enqueue hundreds of progress messages faster than
            # Tk renders them. Bound each GUI slice so input and repaint events
            # are never starved while the queue is still growing.
            for _ in range(30):
                kind, payload = self.queue.get_nowait()
                if kind == "map_animation":
                    variant, format_bits, trial, flips, erasures, revision = payload
                    if revision != self.owner.state_revision or not self.animated_map_var.get():
                        continue
                    matrix = apply_format(make_matrix(variant, self.manual), format_bits)
                    _codewords, information, unmasked = extract_codewords(
                        matrix, variant, format_bits,
                    )
                    flipped_codewords = {codeword for codeword, _bit in flips}
                    erased_codewords = set(erasures)
                    highlighted = flipped_codewords | erased_codewords
                    if not highlighted and information:
                        highlighted = {information[(trial - 1) % len(information)].index}
                    self._draw_map(
                        unmasked,
                        information,
                        active=highlighted - flipped_codewords - erased_codewords,
                        erased=erased_codewords,
                        flipped=flipped_codewords,
                    )
                elif kind == "preparing_sampling":
                    revision = payload
                    if revision != self.owner.state_revision:
                        continue
                    self.phase_var.set("Préparation des variantes de seuil et de marge…")
                    self.status_var.set("Intelligent avancé — échantillonnage des grilles voisines…")
                elif kind == "prepared":
                    total, revision = payload
                    if revision != self.owner.state_revision:
                        continue
                    self.status_var.set(f"Recherche automatique : {total:,} résolutions planifiées…")
                    self.phase_var.set(f"Plan optimisé prêt — {total:,} résolutions")
                    self.stats_var.set(f"{total:,} résolutions prévues · 0 candidat")
                elif kind == "progress":
                    index, total, strategy, format_bits, revision = payload
                    if revision != self.owner.state_revision:
                        continue
                    percent = index * 100 / max(1, total)
                    self.progress_var.set(percent)
                    self.progress_text_var.set(f"{percent:5.1f} %")
                    self._record_progress(percent)
                    elapsed = max(0.001, perf_counter() - self.search_started)
                    rate = index / elapsed
                    remaining = (total - index) / max(0.001, rate)
                    unique = self.owner.attempts_window.unique_candidate_count if self.owner.attempts_window else 0
                    self.status_var.set(
                        f"Résolution {index}/{total} — reste {self.owner._format_duration(remaining)} — "
                        f"{unique} candidat(s) unique(s) — {strategy} — format {format_bits}"
                    )
                    self.phase_var.set(f"{strategy} · format {format_bits} · reste {self.owner._format_duration(remaining)}")
                    self.stats_var.set(f"{index:,}/{total:,} résolutions · {unique} candidat(s) unique(s) · {rate:.1f}/s")
                elif kind == "done":
                    outcome, strategy, revision = payload
                    if revision != self.owner.state_revision:
                        self.progress_bar.stop()
                        self.progress_bar.configure(mode="determinate")
                        self._set_running(False)
                        self.phase_var.set("Traitement annulé — l’image ou la grille a changé")
                        self.status_var.set("Résultat ignoré : l’image ou la grille a changé.")
                        if self.owner.auto_pipeline_stage == "smart":
                            self.owner.auto_pipeline_active = False
                            self.owner.auto_pipeline_stage = ""
                        continue
                    self._display_outcome(outcome, strategy)
                    if self.owner.auto_pipeline_stage == "smart":
                        self.owner.auto_pipeline_active = False
                        self.owner.auto_pipeline_stage = ""
                elif kind == "candidate":
                    decoded, strategy, revision = payload
                    if revision != self.owner.state_revision:
                        continue
                    self.owner.codeword_error_positions.update(decoded.erased_positions)
                    self.owner.codeword_error_positions.update(decoded.corrected_positions)
                    self.owner.codeword_error_positions.update(codeword for codeword, _bit in decoded.flipped_bits)
                    if self.owner.show_codeword_map_var.get():
                        self.owner.redraw()
                    result = DecodeResult(
                        decoded.payload.text,
                        decoded.payload.raw_bytes,
                        "QR Code (Reed–Solomon)",
                        len(decoded.corrected_positions) + len(decoded.flipped_bits),
                        decoded.mean_confidence,
                        decoded.format.data_bits,
                        encoding_hint=(decoded.payload.encoding_names[-1] if decoded.payload.encoding_names else None),
                    )
                    assessment = result.assessment
                    self._record_progress(float(self.progress_var.get()), assessment.score)
                    ranked = rank_formats(self.owner.probabilities, self.owner.project.manual_cells())
                    format_rank = ranked.index(decoded.format.data_bits) if decoded.format.data_bits in ranked else 31
                    if self.owner.attempts_window is None:
                        self.owner.attempts_window = AttemptsWindow(self.owner)
                    self.owner.attempts_window.append(
                        AttemptSnapshot(
                            attempt=len(self.owner.attempts_window.table.get_children()) + 1,
                            variant=decoded.trials,
                            total_variants=max(1, decoded.trials),
                            format_bits=decoded.format.data_bits,
                            status=(
                                "texte plausible" if assessment.plausible
                                else "binaire accepté" if self.owner.project.accept_binary_payloads
                                else "binaire ignoré"
                            ),
                            matrix=[row[:] for row in decoded.matrix],
                            payload_preview=assessment.display_text,
                            raw_hex=assessment.raw_hex,
                            plausibility=assessment.score,
                            corrected_count=len(decoded.corrected_positions),
                            confidence=decoded.mean_confidence,
                            format_match=1.0 - format_rank / 31.0,
                            parameters={
                                "strategy": strategy,
                                "threshold": self.owner.project.threshold,
                                "margin": self.owner.project.cell_margin,
                                "contrast": self.owner.project.contrast,
                                "sharpness": self.owner.project.sharpness,
                                "chase_flips": decoded.flipped_bits,
                                "validation_checks": decoded.validation_checks,
                            },
                        )
                    )
                    self.status_var.set(f"Candidat conservé — {strategy}")
                    self.phase_var.set(f"Candidat trouvé — poursuite de l’exploration · score {assessment.score*100:.0f} %")
                elif kind == "stopped":
                    done, total, revision = payload
                    if revision != self.owner.state_revision:
                        continue
                    self.status_var.set(f"Recherche arrêtée après {done}/{total} résolutions.")
                    self.progress_bar.stop()
                    self.progress_bar.configure(mode="determinate")
                    self._set_running(False)
                    percent = done * 100 / max(1, total)
                    self.progress_var.set(percent)
                    self.progress_text_var.set(f"{percent:5.1f} %")
                    self.phase_var.set("Traitement arrêté par l’utilisateur")
                    self.owner.auto_pipeline_active = False
                    self.owner.auto_pipeline_stage = ""
                elif kind == "exhausted":
                    total, last_message, revision = payload
                    if revision != self.owner.state_revision:
                        self._set_running(False)
                        if self.owner.auto_pipeline_stage == "smart":
                            self.owner.auto_pipeline_active = False
                            self.owner.auto_pipeline_stage = ""
                        continue
                    self.progress_var.set(100)
                    self.progress_text_var.set("100 %")
                    self._record_progress(100.0)
                    self._set_running(False)
                    self.phase_var.set("Exploration terminée — aucun résultat valide")
                    self.status_var.set(f"Aucun résultat après {total} résolutions intelligentes.")
                    self.result.insert(tk.END, last_message)
                    if self.hybrid_var.get() and not self.stop_event.is_set():
                        if self.owner.start_search(from_hybrid=True):
                            self.status_var.set(
                                f"{total} résolutions intelligentes épuisées — relais combinatoire lancé."
                            )
                            self.result.insert(
                                tk.END,
                                "\n\nRelais automatique vers la recherche combinatoire parallèle.",
                            )
                        else:
                            self.owner.auto_pipeline_active = False
                            self.owner.auto_pipeline_stage = ""
                    else:
                        self.owner.auto_pipeline_active = False
                        self.owner.auto_pipeline_stage = ""
                elif kind == "error":
                    revision, error_name, detail = payload
                    if revision != self.owner.state_revision:
                        continue
                    self.status_var.set(f"Erreur de décodage : {error_name}")
                    self.progress_bar.stop()
                    self.progress_bar.configure(mode="determinate")
                    self._set_running(False)
                    self.phase_var.set(f"Erreur — {error_name}")
                    self.result.insert(tk.END, f"\n{detail}")
                    self.owner.auto_pipeline_active = False
                    self.owner.auto_pipeline_stage = ""
        except queue.Empty:
            pass
        except Exception as error:
            self.status_var.set(f"Erreur d’affichage : {error.__class__.__name__}: {error}")
            self.owner.auto_pipeline_active = False
            self.owner.auto_pipeline_stage = ""
        if self.window.winfo_exists():
            self.window.after(40, self._poll)


class QRReconstructorApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("QR Forensic — QR versions 1 à 4")
        screen_width = self.winfo_screenwidth()
        screen_height = self.winfo_screenheight()
        window_width = min(screen_width, 1500, max(1000, screen_width - 100))
        window_height = min(screen_height, 1000, max(760, screen_height - 100))
        self.geometry(f"{window_width}x{window_height}")
        self.minsize(min(1050, screen_width), min(720, screen_height))

        self.project = Project()
        activate_search_version(self.project.qr_version)
        self.project_path: Path | None = None
        self.last_checkpoint_save = 0.0
        self.state_revision = 0
        self.source_image: Image.Image | None = None
        self.probabilities = self._empty_probabilities()
        self.raw_probabilities = self._empty_probabilities()
        self.codeword_error_positions: set[int] = set()
        self.photo: ImageTk.PhotoImage | None = None
        self.drag_handle: int | None = None
        self.image_drag_origin: tuple[float, float] | None = None
        self.image_drag_quad: list[tuple[float, float]] | None = None
        self.image_transform_handle: str | None = None
        self.paint_value: int | None = None
        self.finder_point_mode = False
        self.anchor_mode = False
        self.undo_stack: list[tuple[int, int, int | None]] = []
        self.redo_stack: list[tuple[int, int, int | None]] = []
        self.search_stop = Event()
        self.search_thread: Thread | None = None
        self.auto_adjust_stop = Event()
        self.auto_adjust_thread: Thread | None = None
        self.auto_tone_thread: Thread | None = None
        self.finder_thread: Thread | None = None
        self.search_queue: queue.Queue[tuple[str, object]] = queue.Queue()
        self.last_matrix: list[list[int]] | None = None
        self.attempts_window: AttemptsWindow | None = None
        self.smart_window: SmartDecodeWindow | None = None
        self.auto_pipeline_active = False
        self.auto_pipeline_stage = ""
        self.alignment_chain_active = False
        self.alignment_ready = False
        self.correction_ready = False
        self.analysis_ready = False
        self.sampling_recalculation_id: str | None = None

        self._configure_theme()
        self._build_ui()
        self._bind_shortcuts()
        self.after(100, self._poll_search_queue)
        self.redraw()

    @property
    def grid_size(self) -> int:
        return get_spec(self.project.qr_version).grid_size

    def _empty_probabilities(self) -> list[list[float]]:
        size = get_spec(self.project.qr_version).grid_size
        return [[0.5 for _ in range(size)] for _ in range(size)]

    @staticmethod
    def _version_choice_label(version: int) -> str:
        size = get_spec(version).grid_size
        return f"Version {version} — {size}×{size}"

    def _activate_qr_version(self, version: int, announce: bool = True) -> None:
        self._cancel_sampling_recalculation()
        spec = get_spec(version)
        changed = self.project.qr_version != version
        self.project.qr_version = version
        activate_search_version(version)
        if changed:
            self.probabilities = self._empty_probabilities()
            self.raw_probabilities = self._empty_probabilities()
            self.project.probabilities = None
            self.project.manual.clear()
            self.project.candidates.clear()
            self.project.search_checkpoint = None
            self.codeword_error_positions.clear()
            self.undo_stack.clear()
            self.redo_stack.clear()
            if self.attempts_window is not None:
                self.attempts_window.clear()
            if self.smart_window is not None:
                try:
                    self.smart_window.window.destroy()
                except tk.TclError:
                    pass
                self.smart_window = None
            self.analysis_ready = False
            if hasattr(self, "cell_summary_var"):
                self.cell_summary_var.set("Cellules : lancez une première analyse")
            self.last_matrix = None
            self.state_revision += 1
        if hasattr(self, "detected_version_var"):
            self.detected_version_var.set(f"Choisi : QR v{version} · grille {spec.grid_size}×{spec.grid_size}")
        if announce and hasattr(self, "status_var"):
            self.status_var.set(f"QR version {version} sélectionné — grille {spec.grid_size}×{spec.grid_size}.")
        if hasattr(self, "canvas"):
            self._update_workflow_status()
            self.redraw()

    def _version_selection_changed(self, _event=None) -> None:
        selection = self.version_var.get()
        if selection.startswith("Version "):
            requested = int(selection.split()[1])
            previous = self.project.qr_version
            if not self._stop_codec_workers_and_wait():
                self.version_var.set(self._version_choice_label(previous))
                messagebox.showwarning(
                    "Changement de version",
                    "Le moteur de décodage ne s’est pas encore arrêté. Réessayez dans quelques secondes.",
                )
                return
            self._activate_qr_version(requested)
        else:
            self.detected_version_var.set("Type à détecter — cliquez sur Aligner")

    def _configure_theme(self) -> None:
        self.configure(background="#0b1220")
        style = ttk.Style(self)
        if "clam" in style.theme_names():
            style.theme_use("clam")
        style.configure(".", font=("Segoe UI", 9), background="#f4f7fb", foreground="#172033")
        style.configure("TFrame", background="#f4f7fb")
        style.configure("TLabel", background="#f4f7fb", foreground="#334155")
        style.configure("Header.TFrame", background="#0f172a")
        style.configure("HeaderTitle.TLabel", background="#0f172a", foreground="#f8fafc", font=("Segoe UI Semibold", 17))
        style.configure("HeaderSub.TLabel", background="#0f172a", foreground="#94a3b8", font=("Segoe UI", 9))
        style.configure("Sidebar.TFrame", background="#111c30")
        style.configure("SidebarTitle.TLabel", background="#111c30", foreground="#64748b", font=("Segoe UI Semibold", 9))
        style.configure("Nav.TButton", background="#111c30", foreground="#cbd5e1", borderwidth=0, padding=(14, 11), anchor=tk.W)
        style.map("Nav.TButton", background=[("active", "#1e293b")], foreground=[("active", "#ffffff")])
        style.configure("NavActive.TButton", background="#173f73", foreground="#e0f2fe", borderwidth=0, padding=(14, 11), anchor=tk.W)
        style.map("NavActive.TButton", background=[("active", "#1d4f91")])
        style.configure("Accent.TButton", background="#1684e8", foreground="white", borderwidth=0, padding=(13, 8), font=("Segoe UI Semibold", 9))
        style.map("Accent.TButton", background=[("active", "#0873cf"), ("pressed", "#075da8")])
        style.configure("Danger.TButton", foreground="#b42318")
        style.configure("TLabelframe", background="#ffffff", bordercolor="#dce4ef", relief="solid", borderwidth=1)
        style.configure("TLabelframe.Label", background="#ffffff", foreground="#172033", font=("Segoe UI Semibold", 10))
        style.configure("TButton", padding=(9, 6))
        style.configure("TCheckbutton", background="#ffffff")
        style.configure("Horizontal.TProgressbar", background="#1684e8", troughcolor="#e6edf5", borderwidth=0)

    def _build_ui(self) -> None:
        header = ttk.Frame(self, style="Header.TFrame", padding=(18, 12))
        header.pack(side=tk.TOP, fill=tk.X)
        brand = ttk.Frame(header, style="Header.TFrame")
        brand.pack(side=tk.LEFT)
        ttk.Label(brand, text="QR Forensic", style="HeaderTitle.TLabel").pack(anchor=tk.W)
        ttk.Label(brand, text="Reconstruction et diagnostic visuel", style="HeaderSub.TLabel").pack(anchor=tk.W)
        header_actions = ttk.Frame(header, style="Header.TFrame")
        header_actions.pack(side=tk.RIGHT)
        for text, command in (
            ("Ouvrir un projet", self.load_project),
            ("Sauvegarder", self.save_project),
            ("Exporter PNG", self.export_png),
        ):
            ttk.Button(header_actions, text=text, command=command).pack(side=tk.LEFT, padx=(6, 0))
        ttk.Button(header_actions, text="Réinitialiser", command=self.reset_application).pack(side=tk.LEFT, padx=(6, 0))

        body = ttk.Frame(self)
        body.pack(fill=tk.BOTH, expand=True)

        sidebar = ttk.Frame(body, style="Sidebar.TFrame", width=188, padding=(10, 18))
        sidebar.pack(side=tk.LEFT, fill=tk.Y)
        sidebar.pack_propagate(False)
        ttk.Label(sidebar, text="PARCOURS", style="SidebarTitle.TLabel").pack(anchor=tk.W, padx=10, pady=(0, 8))
        self.stage_buttons = []
        for stage_index, (text, command) in enumerate((
            ("01   Importer", self.open_image),
            ("02   Aligner", self.start_guided_alignment),
            ("03   Corriger", self.start_auto_tone),
            ("04   Analyser", self.start_analysis_optimization),
            ("05   Rechercher", self.start_search),
            ("06   Intelligent", lambda: self.show_smart_window(auto_start=False)),
            ("07   Auto", self.start_full_auto),
        )):
            button = ttk.Button(
                sidebar,
                text=text,
                command=lambda index=stage_index, action=command: self._run_stage_action(index, action),
                style="Nav.TButton",
            )
            button.pack(fill=tk.X, pady=1)
            self.stage_buttons.append(button)
        self.workflow_status_var = tk.StringVar(value="Étape 1 — importez la photo du QR code.")
        ttk.Label(
            sidebar,
            textvariable=self.workflow_status_var,
            style="SidebarTitle.TLabel",
            wraplength=150,
        ).pack(anchor=tk.W, padx=10, pady=(14, 0))
        ttk.Separator(sidebar).pack(fill=tk.X, padx=8, pady=16)
        ttk.Label(sidebar, text="OUTILS", style="SidebarTitle.TLabel").pack(anchor=tk.W, padx=10, pady=(0, 8))
        for text, command in (
            ("Voir les tentatives", self.show_attempts_window),
            ("Arrêter le calcul", self.stop_search),
        ):
            ttk.Button(sidebar, text=text, command=command, style="Nav.TButton").pack(fill=tk.X, pady=1)

        preview = ttk.Frame(body, padding=(14, 14, 7, 14))
        preview.pack(side=tk.LEFT, fill=tk.Y)
        preview_header = ttk.Frame(preview)
        preview_header.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(preview_header, text="Aperçu", font=("Segoe UI Semibold", 13), foreground="#172033").pack(side=tk.LEFT)
        ttk.Button(preview_header, text="Ajuster à la grille", command=self.fit_grid).pack(side=tk.RIGHT)
        self.version_var = tk.StringVar(value="Auto")
        version_combo = ttk.Combobox(
            preview_header,
            state="readonly",
            width=22,
            textvariable=self.version_var,
            values=("Auto",) + tuple(
                self._version_choice_label(version) for version in SUPPORTED_VERSIONS
            ),
        )
        version_combo.pack(side=tk.RIGHT, padx=(0, 8))
        version_combo.bind("<<ComboboxSelected>>", self._version_selection_changed)
        ttk.Label(preview_header, text="Type / grille :").pack(side=tk.RIGHT, padx=(0, 4))
        self.detected_version_var = tk.StringVar(value="Type à détecter — cliquez sur Aligner")
        ttk.Label(preview_header, textvariable=self.detected_version_var).pack(side=tk.RIGHT, padx=(0, 8))
        self.move_image_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            preview_header,
            text="Déplacer l’image",
            variable=self.move_image_var,
            command=self._update_canvas_cursor,
        ).pack(side=tk.RIGHT, padx=(0, 8))

        self.canvas = tk.Canvas(
            preview,
            width=DISPLAY_SIZE + CANVAS_PAD * 2,
            height=DISPLAY_SIZE + CANVAS_PAD * 2,
            background="#dce4ee",
            highlightthickness=1,
            highlightbackground="#c8d3e1",
        )
        self.canvas.pack()
        self.canvas.bind("<ButtonPress-1>", self._left_press)
        self.canvas.bind("<B1-Motion>", self._left_motion)
        self.canvas.bind("<ButtonRelease-1>", self._left_release)
        self.canvas.bind("<ButtonPress-3>", self._right_press)
        self.canvas.bind("<B3-Motion>", self._right_motion)
        self.canvas.bind("<ButtonRelease-3>", lambda _event: setattr(self, "paint_value", None))
        self.canvas.bind("<Shift-Button-1>", self._reset_cell_event)
        self.canvas.bind("<Motion>", self._hover)
        self.canvas.bind("<MouseWheel>", self._zoom_image_event)

        lower_panel = ttk.Frame(preview)
        lower_panel.pack(fill=tk.X, pady=(8, 0))
        result_box = ttk.LabelFrame(lower_panel, text="Résultat", padding=8)
        result_box.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(8, 0))
        self.result_text = tk.Text(
            result_box, width=34, height=8, wrap=tk.WORD, relief=tk.FLAT,
            background="#f8fafc", foreground="#172033", insertbackground="#172033",
            font=("Cascadia Mono", 9), padx=8, pady=8,
        )
        self.result_text.pack(fill=tk.BOTH, expand=True)
        self.status_var = tk.StringVar(value=f"Décodeur : {decoder_name() or 'non installé'}")
        ttk.Label(result_box, textvariable=self.status_var, wraplength=300).pack(fill=tk.X, pady=(5, 0))

        panel = ttk.Frame(body, padding=(7, 14, 14, 14))
        panel.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        settings_host = ttk.Frame(panel)
        settings_host.pack(fill=tk.BOTH, expand=True)
        self.settings_canvas = tk.Canvas(settings_host, highlightthickness=0, background="#f4f7fb")
        settings_scrollbar = ttk.Scrollbar(settings_host, orient=tk.VERTICAL, command=self.settings_canvas.yview)
        self.settings_canvas.configure(yscrollcommand=settings_scrollbar.set)
        settings_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
        self.settings_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        settings_panel = ttk.Frame(self.settings_canvas, padding=(0, 0, 5, 0))
        settings_window = self.settings_canvas.create_window((0, 0), window=settings_panel, anchor=tk.NW)
        settings_panel.bind(
            "<Configure>",
            lambda _event: self.settings_canvas.configure(scrollregion=self.settings_canvas.bbox("all")),
        )
        self.settings_canvas.bind(
            "<Configure>",
            lambda event: self.settings_canvas.itemconfigure(settings_window, width=event.width),
        )

        transform = ttk.LabelFrame(settings_panel, text="Image et perspective", padding=8)
        transform.pack(fill=tk.X, pady=(0, 8))
        self.opacity_var = tk.DoubleVar(value=self.project.opacity * 100)
        self.threshold_var = tk.IntVar(value=self.project.threshold)
        self.contrast_var = tk.DoubleVar(value=self.project.contrast * 100)
        self.sharpness_var = tk.DoubleVar(value=self.project.sharpness * 100)
        self.color_var = tk.DoubleVar(value=self.project.color_intensity * 100)
        self.grayscale_var = tk.BooleanVar(value=self.project.grayscale)
        self.binary_preview_var = tk.BooleanVar(value=self.project.binary_preview)
        self.margin_var = tk.IntVar(value=self.project.cell_margin)
        self.anchor_radius_var = tk.DoubleVar(value=self.project.anchor_radius * DISPLAY_SIZE)
        self.show_estimates_var = tk.BooleanVar(value=True)
        self.show_heatmap_var = tk.BooleanVar(value=False)
        self.show_codeword_map_var = tk.BooleanVar(value=False)
        self._scale_row(transform, "Transparence", self.opacity_var, 0, 100, self._controls_changed)
        self._scale_row(transform, "Couleur", self.color_var, 0, 200, self._controls_changed)
        self._scale_row(transform, "Contraste", self.contrast_var, 25, 300, self._controls_changed)
        self._scale_row(transform, "Netteté", self.sharpness_var, 0, 400, self._controls_changed)
        self._scale_row(transform, "Seuil gris", self.threshold_var, 0, 255, self._sampling_controls_changed)
        self._scale_row(transform, "Marge cellule", self.margin_var, 0, 8, self._sampling_controls_changed)
        self.cell_summary_var = tk.StringVar(value="Cellules : lancez une première analyse")
        ttk.Label(
            transform, textvariable=self.cell_summary_var,
            font=("Segoe UI Semibold", 9), foreground="#245b84",
        ).pack(anchor=tk.W, pady=(2, 4))
        tone_modes = ttk.Frame(transform)
        tone_modes.pack(fill=tk.X, pady=(2, 3))
        ttk.Checkbutton(
            tone_modes,
            text="Niveaux de gris",
            variable=self.grayscale_var,
            command=self._controls_changed,
        ).pack(side=tk.LEFT)
        ttk.Checkbutton(
            tone_modes,
            text="Noir/blanc au seuil",
            variable=self.binary_preview_var,
            command=self._controls_changed,
        ).pack(side=tk.LEFT, padx=8)
        ttk.Button(tone_modes, text="Auto image", command=self.start_auto_tone).pack(side=tk.LEFT)

        fine = ttk.LabelFrame(transform, text="Ajustement fin", padding=5)
        fine.pack(fill=tk.X, pady=4)
        self.position_step_var = tk.DoubleVar(value=1.0)
        self.rotation_step_var = tk.DoubleVar(value=0.10)
        self.scale_step_var = tk.DoubleVar(value=0.25)
        step_row = ttk.Frame(fine)
        step_row.pack(fill=tk.X)
        for label, variable, increment, width in (
            ("Pas px", self.position_step_var, 0.1, 6),
            ("Rotation °", self.rotation_step_var, 0.05, 6),
            ("Échelle %", self.scale_step_var, 0.05, 6),
        ):
            ttk.Label(step_row, text=label).pack(side=tk.LEFT, padx=(0, 2))
            ttk.Spinbox(step_row, from_=0.05, to=20, increment=increment, textvariable=variable, width=width).pack(side=tk.LEFT, padx=(0, 6))

        nudges = ttk.Frame(fine)
        nudges.pack(fill=tk.X, pady=3)
        for text, action in (
            ("←", lambda: self._fine_move(-1, 0)),
            ("→", lambda: self._fine_move(1, 0)),
            ("↑", lambda: self._fine_move(0, -1)),
            ("↓", lambda: self._fine_move(0, 1)),
            ("−", lambda: self._fine_scale(-1)),
            ("+", lambda: self._fine_scale(1)),
            ("⟲", lambda: self._fine_rotate(-1)),
            ("⟳", lambda: self._fine_rotate(1)),
        ):
            ttk.Button(nudges, text=text, width=3, command=action).pack(side=tk.LEFT, padx=1)

        corner_row = ttk.Frame(fine)
        corner_row.pack(fill=tk.X)
        self.corner_var = tk.StringVar(value="1 — haut gauche")
        corner_combo = ttk.Combobox(
            corner_row,
            state="readonly",
            width=18,
            textvariable=self.corner_var,
            values=("1 — haut gauche", "2 — haut droit", "3 — bas droit", "4 — bas gauche"),
        )
        corner_combo.pack(side=tk.LEFT, padx=(0, 4))
        corner_combo.bind("<<ComboboxSelected>>", lambda _event: self.redraw())
        for text, dx, dy in (("←", -1, 0), ("→", 1, 0), ("↑", 0, -1), ("↓", 0, 1)):
            ttk.Button(corner_row, text=text, width=3, command=lambda x=dx, y=dy: self._fine_corner(x, y)).pack(side=tk.LEFT, padx=1)
        self.corner_coords_var = tk.StringVar(value="x=0.00  y=0.00")
        ttk.Label(fine, textvariable=self.corner_coords_var).pack(anchor=tk.W)
        ttk.Button(
            fine,
            text="Rapatrier les poignées hors cadre",
            command=self.recover_handles,
        ).pack(anchor=tk.W, pady=(3, 0))
        ttk.Button(
            fine,
            text="Placer les 3 centres repères",
            command=self.start_manual_finder_points,
        ).pack(anchor=tk.W, pady=(3, 0))
        anchor_box = ttk.LabelFrame(fine, text="Points d’ancrage · déformation locale", padding=6)
        anchor_box.pack(fill=tk.X, pady=(6, 2))
        ttk.Label(
            anchor_box,
            text="Influence faible : correction locale · influence forte : déformation plus répartie.",
            wraplength=400,
        ).pack(anchor=tk.W)
        self._scale_row(
            anchor_box, "Influence douce px", self.anchor_radius_var, 24, 240,
            self._controls_changed,
        )
        anchors_row = ttk.Frame(anchor_box)
        anchors_row.pack(fill=tk.X, pady=(4, 0))
        ttk.Button(
            anchors_row,
            text="Ajouter un point d’ancrage",
            command=self.start_anchor_mode,
        ).pack(side=tk.LEFT)
        ttk.Button(
            anchors_row,
            text="Retirer le dernier",
            command=self.remove_last_anchor,
        ).pack(side=tk.LEFT, padx=3)
        ttk.Button(
            anchors_row,
            text="Effacer les ancrages",
            command=self.clear_anchors,
        ).pack(side=tk.LEFT)
        self.anchor_status_var = tk.StringVar(value="Aucun point d’ancrage local.")
        ttk.Label(anchor_box, textvariable=self.anchor_status_var, wraplength=410).pack(anchor=tk.W, pady=(3, 0))
        ttk.Label(
            anchor_box,
            text="Cliquez dans la grille pour poser l’ancrage. Échap annule.",
        ).pack(anchor=tk.W)
        ttk.Checkbutton(
            transform,
            text="Afficher les estimations",
            variable=self.show_estimates_var,
            command=self.redraw,
        ).pack(anchor=tk.W)
        ttk.Checkbutton(
            transform,
            text="Carte thermique de confiance",
            variable=self.show_heatmap_var,
            command=self.redraw,
        ).pack(anchor=tk.W)
        ttk.Checkbutton(
            transform,
            text="Carte des erreurs par codeword",
            variable=self.show_codeword_map_var,
            command=self.redraw,
        ).pack(anchor=tk.W)
        ttk.Label(transform, text="Thermique : vert=sûr  orange=ambigu  rouge=contradiction").pack(anchor=tk.W)
        ttk.Label(transform, text="Codewords : vert=fiable  orange=douteux  rouge=faible  violet=corrigé/ciblé").pack(anchor=tk.W)
        ttk.Label(
            transform,
            text="Rouge : perspective · Bleu : déplacer · Violet : rotation · Vert : échelle.",
        ).pack(anchor=tk.W)

        edit = ttk.LabelFrame(settings_panel, text="Édition des cellules", padding=8)
        edit.pack(fill=tk.X, pady=(0, 8))
        ttk.Label(edit, text="Clic gauche : noir  •  clic droit : blanc  •  Maj+clic : automatique").pack(anchor=tk.W)
        buttons = ttk.Frame(edit)
        buttons.pack(fill=tk.X, pady=4)
        ttk.Button(buttons, text="Annuler", command=self.undo).pack(side=tk.LEFT)
        ttk.Button(buttons, text="Rétablir", command=self.redo).pack(side=tk.LEFT, padx=4)
        ttk.Button(buttons, text="Effacer corrections", command=self.clear_manual).pack(side=tk.LEFT)

        search_box = ttk.LabelFrame(lower_panel, text="Recherche", padding=8)
        search_box.pack(side=tk.LEFT, fill=tk.BOTH)
        self.variable_limit_var = tk.IntVar(value=16)
        self.format_limit_var = tk.IntVar(value=3)
        self.worker_count_var = tk.IntVar(value=max(1, min(4, (cpu_count() or 2) - 1)))
        self.accept_binary_var = tk.BooleanVar(value=False)
        self.continue_results_var = tk.BooleanVar(value=True)
        self._scale_row(search_box, "Cellules variables", self.variable_limit_var, 1, 22, None)
        self._scale_row(search_box, "Formats testés", self.format_limit_var, 1, 8, None)
        self._scale_row(
            search_box,
            "Processus CPU",
            self.worker_count_var,
            1,
            max(1, min(8, cpu_count() or 1)),
            None,
        )
        ttk.Checkbutton(
            search_box,
            text="Accepter explicitement les données binaires",
            variable=self.accept_binary_var,
            command=self._controls_changed,
        ).pack(anchor=tk.W)
        ttk.Checkbutton(
            search_box,
            text="Continuer après chaque résultat trouvé",
            variable=self.continue_results_var,
            command=self._controls_changed,
        ).pack(anchor=tk.W)
        ttk.Button(
            search_box,
            text="Reprendre la recherche sauvegardée",
            command=self.resume_search,
        ).pack(anchor=tk.W, pady=(3, 0))
        self.progress_var = tk.DoubleVar(value=0)
        self.progress = ttk.Progressbar(search_box, variable=self.progress_var, maximum=100)
        self.progress.pack(fill=tk.X, pady=4)
        self.search_label = ttk.Label(search_box, text="Recherche inactive")
        self.search_label.pack(anchor=tk.W)
        self._update_workflow_status()


    def _scale_row(self, parent, label, variable, start, end, command) -> None:
        row = ttk.Frame(parent)
        row.pack(fill=tk.X)
        ttk.Label(row, text=label, width=18).pack(side=tk.LEFT)
        scale = ttk.Scale(row, from_=start, to=end, variable=variable, command=command)
        scale.pack(side=tk.LEFT, fill=tk.X, expand=True)
        ttk.Label(row, textvariable=variable, width=5).pack(side=tk.LEFT)

    def _bind_shortcuts(self) -> None:
        self.bind("<Control-z>", lambda _event: self.undo())
        self.bind("<Control-y>", lambda _event: self.redo())
        self.bind("<Control-o>", lambda _event: self.open_image())
        self.bind("<Control-s>", lambda _event: self.save_project())
        self.bind("g", lambda _event: self.show_estimates_var.set(not self.show_estimates_var.get()) or self.redraw())
        self.bind("<Left>", lambda _event: self._fine_move(-1, 0))
        self.bind("<Right>", lambda _event: self._fine_move(1, 0))
        self.bind("<Up>", lambda _event: self._fine_move(0, -1))
        self.bind("<Down>", lambda _event: self._fine_move(0, 1))
        self.bind("<Control-Left>", lambda _event: self._fine_corner(-1, 0))
        self.bind("<Control-Right>", lambda _event: self._fine_corner(1, 0))
        self.bind("<Control-Up>", lambda _event: self._fine_corner(0, -1))
        self.bind("<Control-Down>", lambda _event: self._fine_corner(0, 1))
        self.bind("<Escape>", self.cancel_interaction_modes)

    @property
    def quad(self) -> list[tuple[float, float]]:
        return [(point[0] * DISPLAY_SIZE, point[1] * DISPLAY_SIZE) for point in self.project.quad]

    @quad.setter
    def quad(self, points: list[tuple[float, float]]) -> None:
        self.project.quad = [[x / DISPLAY_SIZE, y / DISPLAY_SIZE] for x, y in points]
        self.state_revision += 1
        self.last_matrix = None
        self.codeword_error_positions.clear()
        self.analysis_ready = False
        self._update_workflow_status()

    def open_image(self) -> None:
        path = filedialog.askopenfilename(
            title="Importer une image",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.tif *.tiff *.webp"), ("Tous les fichiers", "*.*")],
        )
        if not path:
            return
        self._load_image(path)
        self.fit_grid()
        self.status_var.set(f"Image : {Path(path).name}")

    def _load_image(self, path: str, reset_analysis: bool = True) -> None:
        self._cancel_sampling_recalculation()
        with Image.open(path) as source:
            source.load()
            self.source_image = source.convert("RGBA")
        self.project.image_path = str(Path(path).resolve())
        if reset_analysis:
            # Every new image gets a fresh type proposal.  Keeping a manual
            # version from the previous image would restrict auto-detection.
            self.version_var.set("Auto")
            self.detected_version_var.set("Type à détecter — cliquez sur Aligner")
            self.probabilities = self._empty_probabilities()
            self.raw_probabilities = self._empty_probabilities()
            self.codeword_error_positions.clear()
            self.project.finder_points = []
            self.project.anchors = []
            if hasattr(self, "cell_summary_var"):
                self.cell_summary_var.set("Cellules : lancez une première analyse")
        self.finder_point_mode = False
        self.anchor_mode = False
        if hasattr(self, "anchor_status_var"):
            self.anchor_status_var.set(
                f"{len(self.project.anchors)} ancrage(s) actif(s)." if self.project.anchors
                else "Aucun point d’ancrage local."
            )
        self.state_revision += 1
        self.last_matrix = None
        self.alignment_ready = False
        self.correction_ready = False
        self.analysis_ready = False
        self._update_workflow_status()

    def fit_grid(self) -> None:
        self.quad = [(0, 0), (DISPLAY_SIZE, 0), (DISPLAY_SIZE, DISPLAY_SIZE), (0, DISPLAY_SIZE)]
        self.redraw()

    def _commit_aligned_image(self) -> bool:
        """Make the current rectified view the source for subsequent fine edits."""
        if self.source_image is None:
            return False
        step = {
            "quad": [[float(x), float(y)] for x, y in self.project.quad],
            "anchors": [dict(anchor) for anchor in self.project.anchors],
        }
        try:
            aligned = warp_to_square(
                self.source_image,
                DISPLAY_SIZE,
                self.quad,
                opacity=1.0,
                anchors=self.project.anchors,
            )
        except ValueError:
            return False
        previous = self.source_image
        self.source_image = aligned
        previous.close()
        self.project.alignment_history.append(step)
        self.project.anchors.clear()
        self.quad = [
            (0.0, 0.0),
            (DISPLAY_SIZE, 0.0),
            (DISPLAY_SIZE, DISPLAY_SIZE),
            (0.0, DISPLAY_SIZE),
        ]
        self.anchor_status_var.set("Aucun point d’ancrage local.")
        return True

    @staticmethod
    def _replay_alignment_history(image: Image.Image, project: Project) -> Image.Image:
        current = image
        for step in project.alignment_history:
            quad = [
                (float(point[0]) * DISPLAY_SIZE, float(point[1]) * DISPLAY_SIZE)
                for point in step["quad"]
            ]
            aligned = warp_to_square(
                current,
                DISPLAY_SIZE,
                quad,
                opacity=1.0,
                anchors=step.get("anchors") or (),
            )
            current.close()
            current = aligned
        return current

    def reset_application(self) -> None:
        if not messagebox.askyesno(
            "Réinitialiser QR Forensic",
            "Effacer l’image, les réglages, les corrections et les résultats pour revenir à l’état initial ?",
        ):
            return
        if not self._stop_codec_workers_and_wait():
            messagebox.showwarning(
                "Réinitialisation",
                "Le moteur de décodage est toujours actif. Réessayez dans quelques secondes.",
            )
            return
        self._cancel_sampling_recalculation()
        self.state_revision += 1  # Ignore every result still queued by an old worker.
        if self.source_image is not None:
            self.source_image.close()
        for child in (self.attempts_window, self.smart_window):
            if child is not None:
                try:
                    child.window.destroy()
                except tk.TclError:
                    pass

        self.project = Project()
        activate_search_version(self.project.qr_version)
        self.project_path = None
        self.source_image = None
        self.probabilities = self._empty_probabilities()
        self.raw_probabilities = self._empty_probabilities()
        self.codeword_error_positions.clear()
        self.last_matrix = None
        self.attempts_window = None
        self.smart_window = None
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.drag_handle = None
        self.image_drag_origin = None
        self.image_drag_quad = None
        self.image_transform_handle = None
        self.paint_value = None
        self.finder_point_mode = False
        self.anchor_mode = False
        self.alignment_ready = False
        self.correction_ready = False
        self.analysis_ready = False
        self.auto_pipeline_active = False
        self.auto_pipeline_stage = ""
        self.alignment_chain_active = False
        self._set_active_stage(-1)

        self.opacity_var.set(self.project.opacity * 100)
        self.threshold_var.set(self.project.threshold)
        self.contrast_var.set(self.project.contrast * 100)
        self.sharpness_var.set(self.project.sharpness * 100)
        self.color_var.set(self.project.color_intensity * 100)
        self.grayscale_var.set(self.project.grayscale)
        self.binary_preview_var.set(self.project.binary_preview)
        self.margin_var.set(self.project.cell_margin)
        self.anchor_radius_var.set(self.project.anchor_radius * DISPLAY_SIZE)
        self.show_estimates_var.set(True)
        self.show_heatmap_var.set(False)
        self.show_codeword_map_var.set(False)
        self.version_var.set("Auto")
        self.detected_version_var.set("Type à détecter — cliquez sur Aligner")
        self.move_image_var.set(False)
        self.position_step_var.set(1.0)
        self.rotation_step_var.set(0.10)
        self.scale_step_var.set(0.25)
        self.corner_var.set("1 — haut gauche")
        self.variable_limit_var.set(16)
        self.format_limit_var.set(3)
        self.worker_count_var.set(max(1, min(4, (cpu_count() or 2) - 1)))
        self.accept_binary_var.set(False)
        self.continue_results_var.set(True)
        self.progress_var.set(0)
        self.anchor_status_var.set("Aucun point d’ancrage local.")
        self.cell_summary_var.set("Cellules : lancez une première analyse")
        self.search_label.configure(text="Recherche inactive")
        self.result_text.delete("1.0", tk.END)
        self.status_var.set(f"Décodeur : {decoder_name() or 'non installé'}")
        self._update_canvas_cursor()
        self._update_workflow_status()
        self.redraw()

    def transform_quad(self, dx=0.0, dy=0.0, scale=1.0, angle=0.0) -> None:
        points = self.quad
        center_x = sum(x for x, _ in points) / 4
        center_y = sum(y for _, y in points) / 4
        radians = math.radians(angle)
        transformed = []
        for x, y in points:
            local_x, local_y = (x - center_x) * scale, (y - center_y) * scale
            rotated_x = local_x * math.cos(radians) - local_y * math.sin(radians)
            rotated_y = local_x * math.sin(radians) + local_y * math.cos(radians)
            transformed.append((center_x + rotated_x + dx, center_y + rotated_y + dy))
        self.quad = transformed
        self.redraw()

    def _selected_corner_index(self) -> int:
        try:
            return max(0, min(3, int(self.corner_var.get().split()[0]) - 1))
        except (ValueError, IndexError):
            return 0

    def _fine_move(self, direction_x: int, direction_y: int) -> None:
        step = max(0.01, float(self.position_step_var.get()))
        self.transform_quad(dx=direction_x * step, dy=direction_y * step)

    def _fine_rotate(self, direction: int) -> None:
        step = max(0.01, float(self.rotation_step_var.get()))
        self.transform_quad(angle=direction * step)

    def _fine_scale(self, direction: int) -> None:
        percent = max(0.01, float(self.scale_step_var.get())) / 100.0
        self.transform_quad(scale=1.0 + direction * percent)

    def _fine_corner(self, direction_x: int, direction_y: int) -> None:
        step = max(0.01, float(self.position_step_var.get()))
        points = self.quad
        index = self._selected_corner_index()
        x, y = points[index]
        points[index] = (x + direction_x * step, y + direction_y * step)
        self.quad = points
        self.redraw()

    @staticmethod
    def _visible_handle_point(point: tuple[float, float]) -> tuple[float, float]:
        """Keep an off-canvas handle reachable without altering its real position."""
        x, y = point
        return (
            min(DISPLAY_SIZE, max(0.0, x)),
            min(DISPLAY_SIZE, max(0.0, y)),
        )

    def recover_handles(self) -> None:
        original = self.quad
        if all(0.0 <= x <= DISPLAY_SIZE and 0.0 <= y <= DISPLAY_SIZE for x, y in original):
            self.status_var.set("Toutes les poignées sont déjà dans la zone visible.")
            return

        min_x = min(x for x, _ in original)
        max_x = max(x for x, _ in original)
        min_y = min(y for _, y in original)
        max_y = max(y for _, y in original)
        width = max_x - min_x
        height = max_y - min_y

        # Clamping each corner independently can merge two handles and create a
        # degenerate perspective. Preserve the whole quadrilateral instead.
        scale = min(
            1.0,
            DISPLAY_SIZE / width if width > 0 else 1.0,
            DISPLAY_SIZE / height if height > 0 else 1.0,
        )
        if scale < 1.0:
            scaled_width = width * scale
            scaled_height = height * scale
            offset_x = (DISPLAY_SIZE - scaled_width) / 2.0
            offset_y = (DISPLAY_SIZE - scaled_height) / 2.0
            points = [
                ((x - min_x) * scale + offset_x, (y - min_y) * scale + offset_y)
                for x, y in original
            ]
        else:
            shift_x = -min_x if min_x < 0 else (DISPLAY_SIZE - max_x if max_x > DISPLAY_SIZE else 0.0)
            shift_y = -min_y if min_y < 0 else (DISPLAY_SIZE - max_y if max_y > DISPLAY_SIZE else 0.0)
            points = [(x + shift_x, y + shift_y) for x, y in original]

        self.quad = points
        self.status_var.set("Les poignées ont été rapatriées en conservant la forme de la perspective.")
        self.redraw()

    def _controls_changed(self, _value=None) -> None:
        self.project.opacity = self.opacity_var.get() / 100.0
        self.project.threshold = int(self.threshold_var.get())
        self.project.contrast = self.contrast_var.get() / 100.0
        self.project.sharpness = self.sharpness_var.get() / 100.0
        self.project.color_intensity = self.color_var.get() / 100.0
        self.project.grayscale = bool(self.grayscale_var.get())
        self.project.binary_preview = bool(self.binary_preview_var.get())
        self.project.accept_binary_payloads = bool(self.accept_binary_var.get())
        self.project.continue_after_results = bool(self.continue_results_var.get())
        self.project.cell_margin = int(self.margin_var.get())
        self.project.anchor_radius = max(0.02, min(0.60, self.anchor_radius_var.get() / DISPLAY_SIZE))
        for anchor in self.project.anchors:
            anchor["radius"] = self.project.anchor_radius
        self.state_revision += 1
        self.last_matrix = None
        self.codeword_error_positions.clear()
        self.analysis_ready = False
        self._update_workflow_status()
        self.redraw()

    def _sampling_controls_changed(self, _value=None) -> None:
        """Debounce threshold/margin edits and refresh an existing analysis."""
        should_recalculate = self.analysis_ready or self.sampling_recalculation_id is not None
        if self.smart_window is not None:
            # A running smart decode owns a snapshot of the former sampling.
            # Its revision will be ignored, and stopping avoids wasting CPU.
            self.smart_window.stop()
        self._controls_changed(_value)
        if not should_recalculate or self.source_image is None:
            return
        self._cancel_sampling_recalculation()
        self.cell_summary_var.set("Cellules : recalcul en cours…")
        self._show_busy("Recalcul des cellules blanches, noires et incertaines…")
        self.sampling_recalculation_id = self.after(220, self._recalculate_sampling_analysis)

    def _cancel_sampling_recalculation(self) -> None:
        if self.sampling_recalculation_id is None:
            return
        try:
            self.after_cancel(self.sampling_recalculation_id)
        except tk.TclError:
            pass
        self.sampling_recalculation_id = None
        self._hide_busy()

    def _recalculate_sampling_analysis(self) -> None:
        self.sampling_recalculation_id = None
        if self.source_image is not None:
            self.analyze()

    def _update_workflow_status(self) -> None:
        if not hasattr(self, "workflow_status_var"):
            return
        if self.source_image is None:
            text = "Étape 1 — importez la photo du QR code."
        elif not self.alignment_ready:
            text = "Étape 2 — détectez les repères, ou placez manuellement leurs trois centres."
        elif not self.correction_ready:
            text = "Étape 3 — appliquez la correction automatique de l’image."
        elif not self.analysis_ready:
            text = "Étape 4 — recherchez la meilleure marge et le meilleur seuil."
        else:
            text = "Grille analysée — lancez Rechercher ou Intelligent."
        self.workflow_status_var.set(text)
        # Search and smart decoding require a current probability matrix.
        for index in (4, 5):
            if index < len(self.stage_buttons):
                self.stage_buttons[index].configure(
                    state=tk.NORMAL if self.analysis_ready else tk.DISABLED
                )
        processing_busy = self._alignment_processing_busy()
        for index in (1, 2, 3):
            if index < len(self.stage_buttons):
                self.stage_buttons[index].configure(
                    state=tk.DISABLED if processing_busy else tk.NORMAL
                )

    def _alignment_processing_busy(self) -> bool:
        return any(
            worker is not None and worker.is_alive()
            for worker in (self.finder_thread, self.auto_tone_thread, self.auto_adjust_thread)
        )

    def _reject_parallel_alignment_action(self, title: str) -> bool:
        if not self._alignment_processing_busy():
            return False
        messagebox.showinfo(
            title,
            "Un cadrage, une correction ou une analyse est déjà en cours. Attendez sa fin ou utilisez Arrêter.",
        )
        return True

    def _run_stage_action(self, active_stage: int, action: Callable[[], object]) -> object:
        """Highlight only the workflow action explicitly clicked by the user."""
        self._set_active_stage(active_stage)
        return action()

    def _set_active_stage(self, active_stage: int) -> None:
        for index, button in enumerate(getattr(self, "stage_buttons", [])):
            button.configure(style="NavActive.TButton" if index == active_stage else "Nav.TButton")

    def _show_busy(self, message: str) -> None:
        self.status_var.set(message)
        if hasattr(self, "search_label"):
            self.search_label.configure(text=message)
        if not hasattr(self, "busy_card"):
            self.busy_card = tk.Frame(
                self, background="#101b2d", highlightbackground="#38bdf8",
                highlightthickness=2,
            )
            inner = tk.Frame(self.busy_card, background="#101b2d", padx=28, pady=20)
            inner.pack(fill=tk.BOTH, expand=True)
            tk.Label(
                inner, text="QR FORENSIC", background="#101b2d", foreground="#38bdf8",
                font=("Segoe UI Semibold", 9),
            ).pack()
            self.busy_message_var = tk.StringVar(value=message)
            tk.Label(
                inner, textvariable=self.busy_message_var, background="#101b2d",
                foreground="white", font=("Segoe UI Semibold", 14), wraplength=440,
            ).pack(pady=(7, 12))
            self.busy_progress = ttk.Progressbar(inner, mode="indeterminate", length=360)
            self.busy_progress.pack()
            tk.Label(
                inner, text="Le traitement continue en arrière-plan…",
                background="#101b2d", foreground="#9fb4ca", font=("Segoe UI", 9),
            ).pack(pady=(9, 0))
        self.busy_message_var.set(message)
        self.busy_card.place(relx=0.5, rely=0.5, anchor=tk.CENTER)
        self.busy_card.lift()
        self.busy_progress.start(12)
        self.update_idletasks()

    def _hide_busy(self) -> None:
        if hasattr(self, "busy_card"):
            self.busy_progress.stop()
            self.busy_card.place_forget()

    def _update_busy(self, message: str) -> None:
        if hasattr(self, "busy_card") and self.busy_card.winfo_ismapped():
            self.busy_message_var.set(message)

    def start_guided_decode(self) -> None:
        if self.source_image is None:
            self.open_image()
            if self.source_image is None:
                return
        if not self.analysis_ready:
            self.analyze()
        if self.analysis_ready:
            self.show_smart_window(auto_start=True)

    def _warped(self, size: int, opacity: float | None = None) -> Image.Image | None:
        if self.source_image is None:
            return None
        scale = size / DISPLAY_SIZE
        quad = [(x * scale, y * scale) for x, y in self.quad]
        try:
            return warp_to_square(
                self.source_image,
                size,
                quad,
                self.project.opacity if opacity is None else opacity,
                contrast=self.project.contrast,
                sharpness=self.project.sharpness,
                color_intensity=self.project.color_intensity,
                grayscale=self.project.grayscale,
                binary_threshold=self.project.threshold if self.project.binary_preview else None,
                anchors=self.project.anchors,
            )
        except ValueError:
            self.status_var.set("Perspective invalide : repositionnez les quatre poignées.")
            return None

    def _continuous_analysis_warp(self) -> Image.Image | None:
        """Warp without binary preview so threshold edits always affect sampling."""
        if self.source_image is None:
            return None
        scale = ANALYSIS_SIZE / DISPLAY_SIZE
        quad = [(x * scale, y * scale) for x, y in self.quad]
        try:
            return warp_to_square(
                self.source_image,
                ANALYSIS_SIZE,
                quad,
                opacity=1.0,
                contrast=self.project.contrast,
                sharpness=self.project.sharpness,
                color_intensity=self.project.color_intensity,
                grayscale=self.project.grayscale,
                binary_threshold=None,
                anchors=self.project.anchors,
            )
        except ValueError:
            self.status_var.set("Perspective invalide : repositionnez les quatre poignées.")
            return None

    def redraw(self) -> None:
        self.canvas.delete("all")
        background = Image.new("RGBA", (DISPLAY_SIZE, DISPLAY_SIZE), "white")
        warped = self._warped(DISPLAY_SIZE)
        if warped is not None:
            background.alpha_composite(warped)
        self.photo = ImageTk.PhotoImage(background)
        self.canvas.create_image(CANVAS_PAD, CANVAS_PAD, image=self.photo, anchor=tk.NW)

        cell = DISPLAY_SIZE / self.grid_size
        manual = self.project.manual_cells()
        if self.show_heatmap_var.get():
            for row in range(self.grid_size):
                for col in range(self.grid_size):
                    probability = self.raw_probabilities[row][col]
                    expected = manual.get((row, col), INVARIANTS.get((row, col)))
                    contradiction = expected is not None and (
                        (expected == 1 and probability <= self.project.white_confidence)
                        or (expected == 0 and probability >= self.project.black_confidence)
                    )
                    confidence = abs(probability - 0.5) * 2.0
                    color = "#e53935" if contradiction else ("#2ecc71" if confidence >= 0.60 else "#f39c12")
                    x1, y1 = CANVAS_PAD + col * cell, CANVAS_PAD + row * cell
                    self.canvas.create_rectangle(
                        x1, y1, x1 + cell, y1 + cell,
                        fill=color, outline="", stipple="gray50",
                    )
        if self.show_codeword_map_var.get() and self.analysis_ready:
            confidences: dict[int, list[float]] = {}
            for (row, col), codeword_index in CODEWORD_INDEX_BY_CELL.items():
                confidences.setdefault(codeword_index, []).append(
                    abs(self.raw_probabilities[row][col] - 0.5) * 2.0
                )
            scores = {
                index: sum(sorted(values)[: min(3, len(values))]) / min(3, len(values))
                for index, values in confidences.items() if values
            }
            for (row, col), codeword_index in CODEWORD_INDEX_BY_CELL.items():
                score = scores.get(codeword_index, 0.0)
                if codeword_index in self.codeword_error_positions:
                    color = "#8b5cf6"
                elif score < 0.25:
                    color = "#ef4444"
                elif score < 0.55:
                    color = "#f59e0b"
                else:
                    color = "#22c55e"
                x1, y1 = CANVAS_PAD + col * cell, CANVAS_PAD + row * cell
                self.canvas.create_rectangle(
                    x1, y1, x1 + cell, y1 + cell,
                    fill=color, outline=color, stipple="gray50",
                )
        if self.show_estimates_var.get():
            for row in range(self.grid_size):
                for col in range(self.grid_size):
                    x1, y1 = CANVAS_PAD + col * cell, CANVAS_PAD + row * cell
                    x2, y2 = x1 + cell, y1 + cell
                    key = (row, col)
                    if key in INVARIANTS:
                        color = "#000000" if INVARIANTS[key] else "#ffffff"
                        self.canvas.create_rectangle(x1, y1, x2, y2, fill=color, outline="", stipple="gray50")
                    elif key in manual:
                        color = "#000000" if manual[key] else "#ffffff"
                        self.canvas.create_rectangle(x1, y1, x2, y2, fill=color, outline="#00a050", width=2)
                    else:
                        probability = self.probabilities[row][col]
                        if probability >= self.project.black_confidence:
                            color = "#111111"
                        elif probability <= self.project.white_confidence:
                            color = "#ffffff"
                        else:
                            color = "#f0a020"
                        radius = 3 if color != "#f0a020" else 4
                        cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
                        self.canvas.create_oval(cx-radius, cy-radius, cx+radius, cy+radius, fill=color, outline="#666")

        for index in range(self.grid_size + 1):
            coordinate = CANVAS_PAD + index * cell
            self.canvas.create_line(CANVAS_PAD, coordinate, CANVAS_PAD + DISPLAY_SIZE, coordinate, fill="#555")
            self.canvas.create_line(coordinate, CANVAS_PAD, coordinate, CANVAS_PAD + DISPLAY_SIZE, fill="#555")

        for index, point in enumerate(self.project.finder_points):
            x, y = point[0] * DISPLAY_SIZE, point[1] * DISPLAY_SIZE
            cx, cy = CANVAS_PAD + x, CANVAS_PAD + y
            radius = 11
            self.canvas.create_oval(
                cx-radius, cy-radius, cx+radius, cy+radius,
                fill="#00b7ff", outline="white", width=3,
                tags=("finder-reference",),
            )
            self.canvas.create_text(
                cx, cy, text=str(index + 1), fill="white",
                font=("TkDefaultFont", 9, "bold"), tags=("finder-reference",),
            )

        for index, anchor in enumerate(self.project.anchors):
            try:
                target_x, target_y = anchor["target"]
                cx = CANVAS_PAD + float(target_x) * DISPLAY_SIZE
                cy = CANVAS_PAD + float(target_y) * DISPLAY_SIZE
            except (KeyError, TypeError, ValueError, IndexError):
                continue
            self.canvas.create_line(cx-12, cy, cx+12, cy, fill="#00d5c8", width=3)
            self.canvas.create_line(cx, cy-12, cx, cy+12, fill="#00d5c8", width=3)
            self.canvas.create_oval(cx-6, cy-6, cx+6, cy+6, fill="#006c68", outline="white", width=2)
            self.canvas.create_text(
                cx + 10, cy - 10, text=f"A{index + 1}", fill="#006c68",
                font=("TkDefaultFont", 9, "bold"), anchor=tk.SW,
            )

        selected_corner = self._selected_corner_index()
        handle_order = [index for index in range(4) if index != selected_corner] + [selected_corner]
        for index in handle_order:
            x, y = self.quad[index]
            visible_x, visible_y = self._visible_handle_point((x, y))
            outside = (visible_x, visible_y) != (x, y)
            cx, cy = CANVAS_PAD + visible_x, CANVAS_PAD + visible_y
            self.canvas.create_oval(
                cx-HANDLE_RADIUS, cy-HANDLE_RADIUS, cx+HANDLE_RADIUS, cy+HANDLE_RADIUS,
                fill="#ff9f20" if index == selected_corner else ("#9b4dca" if outside else "#e03030"),
                outline="#ffe65a" if outside else "white", width=3 if outside else 2,
                tags=(f"handle-{index}",),
            )

        if self.source_image is not None and self.alignment_ready:
            handle_specs = {
                "move": ("#0ea5e9", "✥"),
                "rotate": ("#8b5cf6", "⟳"),
                "scale": ("#10b981", "↔"),
            }
            for name, point in self._image_transform_handles().items():
                x, y = self._visible_handle_point(point)
                cx, cy = CANVAS_PAD + x, CANVAS_PAD + y
                color, symbol = handle_specs[name]
                self.canvas.create_oval(
                    cx - 12, cy - 12, cx + 12, cy + 12,
                    fill=color, outline="white", width=2,
                    tags=(f"image-{name}", "image-transform"),
                )
                self.canvas.create_text(
                    cx, cy, text=symbol, fill="white",
                    font=("Segoe UI Symbol", 11, "bold"),
                    tags=(f"image-{name}", "image-transform"),
                )
        selected_x, selected_y = self.quad[selected_corner]
        outside_note = " — hors cadre, accessible au bord" if self._visible_handle_point((selected_x, selected_y)) != (selected_x, selected_y) else ""
        self.corner_coords_var.set(
            f"Coin {selected_corner + 1} : x={selected_x:.2f} px  y={selected_y:.2f} px{outside_note}"
        )

    def analyze(self) -> None:
        if self.source_image is None:
            messagebox.showinfo("Analyse", "Importez d’abord une image.")
            return
        self._controls_changed()
        self._show_busy("Analyse en cours…")
        warped = self._continuous_analysis_warp()
        if warped is None:
            self._hide_busy()
            return
        self.raw_probabilities = analyze_cells(
            warped,
            self.project.threshold,
            self.project.cell_margin,
        )
        self.probabilities = [row[:] for row in self.raw_probabilities]
        for (row, col), value in INVARIANTS.items():
            self.probabilities[row][col] = float(value)
        self.project.probabilities = [row[:] for row in self.probabilities]
        self.last_matrix = None
        self.analysis_ready = True
        self.alignment_ready = True
        if self.smart_window is not None:
            try:
                if self.smart_window.window.winfo_exists():
                    self.smart_window.refresh_from_owner()
                    self.smart_window.status_var.set(
                        "Seuil et marge actualisés — relancez le décodage intelligent."
                    )
            except tk.TclError:
                self.smart_window = None
        self._update_workflow_status()
        editable_probabilities = [
            self.probabilities[row][col]
            for row in range(self.grid_size) for col in range(self.grid_size)
            if (row, col) not in INVARIANTS and (row, col) not in self.project.manual_cells()
        ]
        black = sum(value >= self.project.black_confidence for value in editable_probabilities)
        white = sum(value <= self.project.white_confidence for value in editable_probabilities)
        uncertain = len(editable_probabilities) - black - white
        summary = f"Cellules : {black} noires · {white} blanches · {uncertain} incertaines"
        self.cell_summary_var.set(summary)
        self.status_var.set(f"Analyse terminée — {summary.removeprefix('Cellules : ')}")
        self.redraw()
        self._hide_busy()

    def intelligent_sampling_variants(self) -> list[tuple[str, list[list[float]]]]:
        """Build nearby image samplings used by the extended smart decoder."""
        if self.source_image is None or not self.analysis_ready:
            return []
        warped = self._continuous_analysis_warp()
        if warped is None:
            return []
        current = (self.project.threshold, self.project.cell_margin)
        variants: list[tuple[str, list[list[float]]]] = []
        for threshold, margin in intelligent_sampling_candidates(*current):
            if (threshold, margin) == current:
                continue
            probabilities = analyze_cells(warped, threshold, margin, self.grid_size)
            for (row, col), value in INVARIANTS.items():
                probabilities[row][col] = float(value)
            variants.append((f"seuil {threshold} · marge {margin}", probabilities))
        return variants

    def _cell_at(self, event) -> tuple[int, int] | None:
        x, y = event.x - CANVAS_PAD, event.y - CANVAS_PAD
        if not (0 <= x < DISPLAY_SIZE and 0 <= y < DISPLAY_SIZE):
            return None
        return int(y * self.grid_size / DISPLAY_SIZE), int(x * self.grid_size / DISPLAY_SIZE)

    def _nearest_handle(self, event) -> int | None:
        x, y = event.x - CANVAS_PAD, event.y - CANVAS_PAD
        selected = self._selected_corner_index()
        order = [selected] + [index for index in range(4) if index != selected]
        for index in order:
            hx, hy = self._visible_handle_point(self.quad[index])
            if math.hypot(x-hx, y-hy) <= HANDLE_RADIUS * 2:
                return index
        return None

    def _image_transform_handles(self) -> dict[str, tuple[float, float]]:
        points = self.quad
        center = (
            sum(x for x, _ in points) / 4.0,
            sum(y for _, y in points) / 4.0,
        )
        top = ((points[0][0] + points[1][0]) / 2.0, (points[0][1] + points[1][1]) / 2.0)
        right = ((points[1][0] + points[2][0]) / 2.0, (points[1][1] + points[2][1]) / 2.0)
        return {"move": center, "rotate": top, "scale": right}

    def _nearest_image_transform_handle(self, event) -> str | None:
        if self.source_image is None or not self.alignment_ready:
            return None
        x, y = event.x - CANVAS_PAD, event.y - CANVAS_PAD
        for name, (handle_x, handle_y) in self._image_transform_handles().items():
            visible_x, visible_y = self._visible_handle_point((handle_x, handle_y))
            if math.hypot(x - visible_x, y - visible_y) <= 15:
                return name
        return None

    def _left_press(self, event) -> None:
        if self.finder_point_mode:
            self._add_manual_finder_point(event)
            return
        if self.anchor_mode:
            self._add_anchor(event)
            return
        transform_handle = self._nearest_image_transform_handle(event)
        if transform_handle is not None:
            self._begin_manual_geometry_edit()
            self.image_transform_handle = transform_handle
            self.image_drag_origin = (event.x - CANVAS_PAD, event.y - CANVAS_PAD)
            self.image_drag_quad = self.quad
            self.canvas.configure(cursor="fleur" if transform_handle == "move" else "exchange")
            return
        handle = self._nearest_handle(event)
        if handle is not None:
            self._begin_manual_geometry_edit()
            self.drag_handle = handle
            return
        if self.move_image_var.get() and self.source_image is not None:
            self._begin_manual_geometry_edit()
            self.image_drag_origin = (event.x, event.y)
            self.image_drag_quad = self.quad
            self.canvas.configure(cursor="fleur")
            return
        self.paint_value = 1
        self._paint_event(event, 1)

    def _left_motion(self, event) -> None:
        if self.drag_handle is not None:
            points = self.quad
            # The real perspective corner may intentionally leave the grid to
            # crop or enlarge the QR. redraw() keeps a reachable proxy on the
            # nearest border, so this position must not be clamped here.
            points[self.drag_handle] = (event.x - CANVAS_PAD, event.y - CANVAS_PAD)
            self.quad = points
            self.redraw()
        elif self.image_drag_origin is not None and self.image_drag_quad is not None:
            current = (event.x - CANVAS_PAD, event.y - CANVAS_PAD)
            if self.image_transform_handle == "rotate":
                center_x = sum(x for x, _ in self.image_drag_quad) / 4.0
                center_y = sum(y for _, y in self.image_drag_quad) / 4.0
                start_angle = math.atan2(self.image_drag_origin[1] - center_y, self.image_drag_origin[0] - center_x)
                current_angle = math.atan2(current[1] - center_y, current[0] - center_x)
                angle = current_angle - start_angle
                cosine, sine = math.cos(angle), math.sin(angle)
                self.quad = [
                    (
                        center_x + (x - center_x) * cosine - (y - center_y) * sine,
                        center_y + (x - center_x) * sine + (y - center_y) * cosine,
                    )
                    for x, y in self.image_drag_quad
                ]
            elif self.image_transform_handle == "scale":
                center_x = sum(x for x, _ in self.image_drag_quad) / 4.0
                center_y = sum(y for _, y in self.image_drag_quad) / 4.0
                start_distance = math.hypot(
                    self.image_drag_origin[0] - center_x,
                    self.image_drag_origin[1] - center_y,
                )
                current_distance = math.hypot(current[0] - center_x, current[1] - center_y)
                scale = max(0.10, current_distance / max(1.0, start_distance))
                self.quad = [
                    (center_x + (x - center_x) * scale, center_y + (y - center_y) * scale)
                    for x, y in self.image_drag_quad
                ]
            else:
                dx = current[0] - self.image_drag_origin[0]
                dy = current[1] - self.image_drag_origin[1]
                self.quad = [(x + dx, y + dy) for x, y in self.image_drag_quad]
            self.redraw()
        elif self.paint_value is not None:
            self._paint_event(event, self.paint_value)

    def _left_release(self, _event) -> None:
        self.drag_handle = None
        self.image_drag_origin = None
        self.image_drag_quad = None
        self.image_transform_handle = None
        self.paint_value = None
        self._update_canvas_cursor()

    def _begin_manual_geometry_edit(self) -> None:
        self.auto_adjust_stop.set()
        self.auto_pipeline_active = False
        self.auto_pipeline_stage = ""

    def _update_canvas_cursor(self) -> None:
        if hasattr(self, "canvas"):
            self.canvas.configure(cursor="fleur" if self.move_image_var.get() else "")

    def _zoom_image_event(self, event) -> str | None:
        if not self.move_image_var.get() or self.source_image is None:
            return None
        self._begin_manual_geometry_edit()
        self.transform_quad(scale=1.025 if event.delta > 0 else 1.0 / 1.025)
        return "break"

    def start_anchor_mode(self) -> bool:
        if self.source_image is None:
            messagebox.showinfo("Points d’ancrage", "Importez d’abord une image.")
            return False
        self.finder_point_mode = False
        self.anchor_mode = True
        self.drag_handle = None
        self.paint_value = None
        self.status_var.set("Cliquez sur la zone de l’image à verrouiller. Échap annule.")
        self.anchor_status_var.set(
            f"Placement actif — influence douce {self.anchor_radius_var.get():.0f} px. Cliquez dans la grille."
        )
        return True

    def _add_anchor(self, event) -> None:
        x, y = event.x - CANVAS_PAD, event.y - CANVAS_PAD
        if not (0 <= x <= DISPLAY_SIZE and 0 <= y <= DISPLAY_SIZE):
            self.status_var.set("Le point d’ancrage doit être placé dans la grille.")
            return
        if self.source_image is None:
            return
        try:
            source_x, source_y = source_point_for_anchored_output(
                self.source_image.size,
                DISPLAY_SIZE,
                self.quad,
                (x, y),
                self.project.anchors,
            )
        except ValueError as error:
            self.status_var.set(f"Impossible de placer l’ancrage : {error}")
            return
        if not (-0.02 <= source_x <= 1.02 and -0.02 <= source_y <= 1.02):
            self.status_var.set("Ce point ne recouvre pas l’image source ; choisissez une zone visible.")
            return
        self.project.anchors.append({
            "source": [source_x, source_y],
            "target": [x / DISPLAY_SIZE, y / DISPLAY_SIZE],
            "radius": max(0.02, min(0.60, self.anchor_radius_var.get() / DISPLAY_SIZE)),
        })
        self.anchor_mode = False
        self.state_revision += 1
        self.analysis_ready = False
        self.last_matrix = None
        self.anchor_status_var.set(
            f"{len(self.project.anchors)} ancrage(s) actif(s). La cible A{len(self.project.anchors)} reste fixe."
        )
        self.status_var.set("Ancrage ajouté ; vous pouvez maintenant déplacer les poignées rouges.")
        self._update_workflow_status()
        self.redraw()

    def remove_last_anchor(self) -> None:
        self.anchor_mode = False
        if not self.project.anchors:
            self.anchor_status_var.set("Aucun point d’ancrage local.")
            return
        self.project.anchors.pop()
        self.state_revision += 1
        self.analysis_ready = False
        self.last_matrix = None
        self.anchor_status_var.set(
            f"{len(self.project.anchors)} ancrage(s) actif(s)." if self.project.anchors
            else "Aucun point d’ancrage local."
        )
        self._update_workflow_status()
        self.redraw()

    def clear_anchors(self) -> None:
        self.anchor_mode = False
        if not self.project.anchors:
            return
        self.project.anchors.clear()
        self.state_revision += 1
        self.analysis_ready = False
        self.last_matrix = None
        self.anchor_status_var.set("Aucun point d’ancrage local.")
        self._update_workflow_status()
        self.redraw()

    def cancel_interaction_modes(self, _event=None) -> str:
        if self.anchor_mode:
            self.anchor_mode = False
            self.anchor_status_var.set(
                f"{len(self.project.anchors)} ancrage(s) actif(s)." if self.project.anchors
                else "Aucun point d’ancrage local."
            )
            self.status_var.set("Placement du point d’ancrage annulé.")
            return "break"
        return self.cancel_manual_finder_points(_event)

    def start_manual_finder_points(self) -> bool:
        """Collect finder centers and use them as an affine pre-alignment."""
        if self.source_image is None:
            messagebox.showinfo("Trois repères", "Importez d’abord une image.")
            return False
        self.stop_search()
        self.anchor_mode = False
        self.project.finder_points = []
        self.finder_point_mode = True
        self.drag_handle = None
        self.paint_value = None
        self.state_revision += 1
        self.last_matrix = None
        self.status_var.set("Point 1/3 : cliquez au centre du repère haut-gauche.")
        self.search_label.configure(text="Placement manuel des trois centres de repères…")
        self.redraw()
        return True

    def cancel_manual_finder_points(self, _event=None) -> str:
        if self.finder_point_mode:
            self.finder_point_mode = False
            self.project.finder_points = []
            self.state_revision += 1
            self.status_var.set("Placement des trois repères annulé.")
            self.redraw()
        return "break"

    def _add_manual_finder_point(self, event) -> None:
        x, y = event.x - CANVAS_PAD, event.y - CANVAS_PAD
        if not (0 <= x <= DISPLAY_SIZE and 0 <= y <= DISPLAY_SIZE):
            self.status_var.set("Cliquez dans l’image, au centre du repère demandé.")
            return
        self.project.finder_points.append([x / DISPLAY_SIZE, y / DISPLAY_SIZE])
        self.state_revision += 1
        count = len(self.project.finder_points)
        if count < 3:
            next_name = "haut-droit" if count == 1 else "bas-gauche"
            self.status_var.set(f"Point {count + 1}/3 : cliquez au centre du repère {next_name}.")
            self.redraw()
            return

        observed = [
            (point[0] * DISPLAY_SIZE, point[1] * DISPLAY_SIZE)
            for point in self.project.finder_points
        ]
        try:
            aligned_quad = align_quad_from_finder_centers(self.quad, observed, DISPLAY_SIZE)
        except ValueError as error:
            self.finder_point_mode = False
            self.project.finder_points = []
            self.status_var.set(f"Trois repères invalides : {error}")
            self.redraw()
            return

        self.finder_point_mode = False
        self.quad = aligned_quad
        self.alignment_ready = True
        # Once aligned, these are the three normalized target centers. Keeping
        # them visible makes the reference used by the optimizer explicit.
        self.project.finder_points = [
            [3.5 / self.grid_size, 3.5 / self.grid_size],
            [(self.grid_size - 3.5) / self.grid_size, 3.5 / self.grid_size],
            [3.5 / self.grid_size, (self.grid_size - 3.5) / self.grid_size],
        ]
        self.state_revision += 1
        self.status_var.set("Pré-alignement obtenu avec les trois points ; optimisation fine lancée.")
        self.search_label.configure(text="Trois points appliqués — démarrage de l’auto-ajustement fin…")
        self.redraw()
        self.after(50, self.start_auto_adjust)

    def _right_press(self, event) -> None:
        if self.move_image_var.get():
            return
        self.paint_value = 0
        self._paint_event(event, 0)

    def _right_motion(self, event) -> None:
        if not self.move_image_var.get() and self.paint_value is not None:
            self._paint_event(event, 0)

    def _reset_cell_event(self, event) -> str:
        if self.move_image_var.get():
            return "break"
        cell = self._cell_at(event)
        if cell:
            self._set_manual(*cell, None)
        return "break"

    def _paint_event(self, event, value: int) -> None:
        cell = self._cell_at(event)
        if cell:
            self._set_manual(*cell, value)

    def _set_manual(self, row: int, col: int, value: int | None, record=True) -> None:
        if (row, col) in INVARIANTS:
            return
        previous = self.project.manual_cells().get((row, col))
        if previous == value:
            return
        if record:
            self.undo_stack.append((row, col, previous))
            self.redo_stack.clear()
        self.project.set_manual(row, col, value)
        self.codeword_error_positions.clear()
        self.state_revision += 1
        self.last_matrix = None
        self.redraw()

    def undo(self) -> None:
        if not self.undo_stack:
            return
        row, col, previous = self.undo_stack.pop()
        current = self.project.manual_cells().get((row, col))
        self.redo_stack.append((row, col, current))
        self._set_manual(row, col, previous, record=False)

    def redo(self) -> None:
        if not self.redo_stack:
            return
        row, col, value = self.redo_stack.pop()
        current = self.project.manual_cells().get((row, col))
        self.undo_stack.append((row, col, current))
        self._set_manual(row, col, value, record=False)

    def clear_manual(self) -> None:
        if self.project.manual and messagebox.askyesno("Corrections", "Effacer toutes les corrections manuelles ?"):
            self.project.manual.clear()
            self.undo_stack.clear()
            self.redo_stack.clear()
            self.state_revision += 1
            self.last_matrix = None
            self.redraw()

    def _hover(self, event) -> None:
        transform_handle = self._nearest_image_transform_handle(event)
        if transform_handle is not None:
            labels = {
                "move": "Déplacer l’image",
                "rotate": "Faire pivoter l’image",
                "scale": "Redimensionner l’image",
            }
            self.canvas.configure(cursor="fleur" if transform_handle == "move" else "exchange")
            self.status_var.set(f"Poignée : {labels[transform_handle]}.")
            return
        if self.move_image_var.get():
            self.status_var.set("Déplacement actif — glissez pour déplacer, utilisez la molette pour zoomer.")
            return
        self.canvas.configure(cursor="")
        cell = self._cell_at(event)
        if not cell:
            return
        row, col = cell
        manual = self.project.manual_cells().get(cell)
        if cell in INVARIANTS:
            state = f"fixe {'noir' if INVARIANTS[cell] else 'blanc'}"
        elif manual is not None:
            state = f"manuel {'noir' if manual else 'blanc'}"
        else:
            state = f"P(noir)={self.probabilities[row][col]:.3f}"
        self.status_var.set(f"Cellule ligne {row+1}, colonne {col+1} — {state}")

    def current_matrix(self, force_best_format=True) -> list[list[int]]:
        matrix = make_matrix(self.probabilities, self.project.manual_cells())
        if force_best_format:
            matrix = apply_format(
                matrix,
                rank_formats(self.probabilities, self.project.manual_cells())[0],
            )
        return matrix

    def decode_current(self) -> None:
        if decoder_name() is None:
            messagebox.showerror("Décodeur", "Installez zxing-cpp ou opencv-python-headless.")
            return
        self.show_attempts_window(clear=True)
        base = make_matrix(self.probabilities, self.project.manual_cells())
        formats = rank_formats(self.probabilities, self.project.manual_cells())[:8]
        candidates = [(None, base)] + [(value, apply_format(base, value)) for value in formats]
        best: tuple[DecodeResult, list[list[int]]] | None = None
        for attempt, (format_bits, matrix) in enumerate(candidates, start=1):
            result = decode_matrix(matrix)
            assessment = result.assessment if result else None
            self.attempts_window.append(
                AttemptSnapshot(
                    attempt=attempt,
                    variant=0,
                    total_variants=1,
                    format_bits=format_bits,
                    status=(
                        "texte plausible" if assessment and assessment.plausible
                        else "binaire accepté" if assessment and self.project.accept_binary_payloads
                        else "binaire ignoré" if assessment
                        else "échec"
                    ),
                    matrix=[row[:] for row in matrix],
                    payload_preview=assessment.display_text if assessment else "",
                    raw_hex=assessment.raw_hex if assessment else "",
                    plausibility=assessment.score if assessment else 0.0,
                    corrected_count=result.corrected_count if result else 0,
                    confidence=result.confidence if result else 0.0,
                    format_match=(
                        1.0 - rank_formats(self.probabilities, self.project.manual_cells()).index(format_bits) / 31.0
                        if format_bits is not None else 0.5
                    ),
                    parameters={
                        "threshold": self.project.threshold,
                        "margin": self.project.cell_margin,
                        "contrast": self.project.contrast,
                        "sharpness": self.project.sharpness,
                    },
                )
            )
            if result and (assessment.plausible or self.project.accept_binary_payloads):
                if best is None or assessment.score > best[0].assessment.score:
                    best = result, [row[:] for row in matrix]
                if not self.project.continue_after_results:
                    break
        if best:
            self._show_result(*best)
            return
        self.result_text.delete("1.0", tk.END)
        self.result_text.insert(tk.END, "Aucun contenu textuel plausible pour la matrice actuelle. Les candidats binaires restent dans Tentatives.")

    def _search_signature(self, variable_limit: int, format_limit: int) -> str:
        payload = {
            "qr_version": self.project.qr_version,
            "probabilities": self.probabilities,
            "manual": self.project.manual,
            "variable_limit": variable_limit,
            "format_limit": format_limit,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def resume_search(self) -> bool:
        return self.start_search(resume=True)

    def start_search(self, from_hybrid: bool = False, resume: bool = False) -> bool:
        if not self.analysis_ready:
            messagebox.showinfo("Recherche", "Lancez d’abord l’étape Analyser.")
            return False
        if not self.auto_pipeline_active:
            self._set_active_stage(4)
        if decoder_name() is None:
            messagebox.showerror("Décodeur", "Installez les dépendances avec : pip install -r requirements.txt")
            return False
        if self.search_thread and self.search_thread.is_alive():
            return False
        self.search_stop.clear()
        limit = int(self.variable_limit_var.get())
        format_limit = int(self.format_limit_var.get())
        worker_count = int(self.worker_count_var.get())
        signature = self._search_signature(limit, format_limit)
        start_variant = 0
        if resume:
            checkpoint = self.project.search_checkpoint
            if not checkpoint:
                messagebox.showinfo("Reprise", "Aucun point de reprise n’est sauvegardé dans ce projet.")
                return False
            if checkpoint.get("signature") != signature:
                messagebox.showwarning(
                    "Reprise",
                    "La grille, les corrections ou les réglages de recherche ont changé. Le point de reprise n’est plus compatible.",
                )
                return False
            start_variant = max(0, int(checkpoint.get("next_variant", 0)))
        else:
            self.project.search_checkpoint = {
                "signature": signature,
                "next_variant": 0,
                "total": 1 << limit,
            }
        self.show_attempts_window(clear=not resume)
        self._show_busy("Recherche en masse en cours…")
        self.progress_var.set(0)
        prefix = "Relais hybride" if from_hybrid else "Préparation"
        self.search_label.configure(
            text=(
                f"{prefix} : reprise à {start_variant:,} — " if start_variant else f"{prefix} : "
            ) + f"2^{limit} variantes × {format_limit} formats × {worker_count} processus…"
        )
        search_started = perf_counter()
        revision = self.state_revision
        search_parameters = {
            "threshold": self.project.threshold,
            "margin": self.project.cell_margin,
            "contrast": self.project.contrast,
            "sharpness": self.project.sharpness,
            "variable_cells": limit,
            "format_limit": format_limit,
            "workers": worker_count,
        }
        if from_hybrid and self.auto_pipeline_active:
            self.auto_pipeline_stage = "search"

        def progress(done, total, attempts):
            elapsed = max(0.001, perf_counter() - search_started)
            processed = max(0, done - start_variant)
            self.search_queue.put(("progress", (revision, done, total, attempts, processed / elapsed)))

        def attempt(snapshot: AttemptSnapshot):
            snapshot.parameters.update(search_parameters)
            self.search_queue.put(("attempt", (revision, snapshot)))

        def checkpoint(next_variant: int, total: int) -> None:
            self.search_queue.put(("checkpoint", (revision, signature, next_variant, total)))

        def worker():
            try:
                outcome = search_variants(
                    self.probabilities,
                    self.project.manual_cells(),
                    limit,
                    self.search_stop,
                    progress,
                    attempt_callback=attempt,
                    format_limit=format_limit,
                    worker_count=worker_count,
                    accept_binary=self.project.accept_binary_payloads,
                    continue_after_results=self.project.continue_after_results,
                    start_variant=start_variant,
                    checkpoint_callback=checkpoint,
                )
                self.search_queue.put(("done", (revision, outcome, perf_counter() - search_started)))
            except Exception as error:
                self.search_queue.put(("search_error", (revision, error.__class__.__name__, str(error))))

        self.search_thread = Thread(target=worker, daemon=True)
        self.search_thread.start()
        return True

    def stop_search(self) -> None:
        self.search_stop.set()
        self.auto_adjust_stop.set()
        self.auto_pipeline_active = False
        self.auto_pipeline_stage = ""
        if self.anchor_mode:
            self.anchor_mode = False
            self.anchor_status_var.set(
                f"{len(self.project.anchors)} ancrage(s) actif(s)." if self.project.anchors
                else "Aucun point d’ancrage local."
            )
        if self.finder_point_mode:
            self.finder_point_mode = False
            self.project.finder_points = []
            self.state_revision += 1
            self.status_var.set("Placement des trois repères annulé.")
            self.redraw()
        if self.smart_window is not None:
            self.smart_window.stop()
        self.after(100, self._update_workflow_status)
        self.after(500, self._update_workflow_status)

    def _stop_codec_workers_and_wait(self, timeout: float = 5.0) -> bool:
        """Stop workers that use the mutable QR layout before changing version."""
        self.stop_search()
        deadline = perf_counter() + max(0.0, timeout)
        workers = [self.search_thread]
        if self.smart_window is not None:
            workers.append(self.smart_window.worker)
        for worker in workers:
            if worker is None or not worker.is_alive():
                continue
            worker.join(timeout=max(0.0, deadline - perf_counter()))
        return not any(worker is not None and worker.is_alive() for worker in workers)

    def start_full_auto(self) -> None:
        if self.source_image is None:
            self.open_image()
            if self.source_image is None:
                return
        busy = (
            (self.search_thread and self.search_thread.is_alive())
            or (self.finder_thread and self.finder_thread.is_alive())
            or (self.auto_adjust_thread and self.auto_adjust_thread.is_alive())
            or (self.auto_tone_thread and self.auto_tone_thread.is_alive())
            or (self.smart_window and self.smart_window.worker and self.smart_window.worker.is_alive())
        )
        if busy:
            messagebox.showinfo("Tout automatique", "Un traitement est déjà en cours. Utilisez Arrêter avant de relancer.")
            return
        self.auto_pipeline_active = True
        self.auto_pipeline_stage = "finder"
        self._set_active_stage(6)
        self.result_text.delete("1.0", tk.END)
        self.result_text.insert(tk.END, "Traitement entièrement automatique en cours…")
        self.search_label.configure(text="Auto — étape 1/5 : alignement sur les repères")
        if not self.start_finder_alignment():
            self.auto_pipeline_active = False
            self.auto_pipeline_stage = ""

    def start_guided_alignment(self) -> bool:
        """Detect finder markers and refine the perspective automatically."""
        if self.source_image is None:
            messagebox.showinfo("Alignement", "Importez d’abord une image.")
            return False
        self.alignment_chain_active = True
        if not self.start_finder_alignment():
            self.alignment_chain_active = False
            return False
        return True

    def start_finder_alignment(self) -> bool:
        if self.source_image is None:
            messagebox.showinfo("Alignement", "Importez d’abord une image.")
            return False
        if self._reject_parallel_alignment_action("Alignement"):
            return False
        if not self.auto_pipeline_active:
            self._set_active_stage(1)
        self._show_busy("Cadrage automatique en cours…")
        self.auto_adjust_stop.clear()
        image = prepare_source_image(
            self.source_image,
            contrast=self.project.contrast,
            sharpness=self.project.sharpness,
            color_intensity=self.project.color_intensity,
            grayscale=self.project.grayscale,
            binary_threshold=self.project.threshold if self.project.binary_preview else None,
        )
        revision = self.state_revision
        threshold = int(self.threshold_var.get())
        current_quad = self.quad
        requested_versions = (
            SUPPORTED_VERSIONS
            if self.version_var.get() == "Auto"
            else (int(self.version_var.get().split()[1]),)
        )
        margin = max(0, round(self.project.cell_margin * 250 / ANALYSIS_SIZE))
        self.progress_var.set(0)
        self.search_label.configure(text="Cadrage en cours — détection des trois repères de position…")

        def worker() -> None:
            try:
                ranked_candidates = []
                for version in requested_versions:
                    spec = get_spec(version)
                    corners = detect_qr_corners(image, threshold, module_count=spec.grid_size)
                    if corners is None:
                        continue
                    destination = source_qr_to_destination_quad(corners, image.size, DISPLAY_SIZE)
                    candidate_small = [(x * 250 / DISPLAY_SIZE, y * 250 / DISPLAY_SIZE) for x, y in destination]
                    current_small = [(x * 250 / DISPLAY_SIZE, y * 250 / DISPLAY_SIZE) for x, y in current_quad]
                    candidate_score = alignment_score(
                        image, 250, candidate_small, threshold, margin, self.project.anchors, spec,
                    )
                    current_score = alignment_score(
                        image, 250, current_small, threshold, margin, self.project.anchors, spec,
                    )
                    ranked_candidates.append(
                        (candidate_score, current_score, version, destination, corners)
                    )
                if not ranked_candidates:
                    self.search_queue.put(("finder_done", (revision, None)))
                    return
                ranked_candidates.sort(reverse=True)
                candidate_score, current_score, version, destination, corners = ranked_candidates[0]
                ambiguous = (
                    len(ranked_candidates) > 1
                    and candidate_score - ranked_candidates[1][0] < 0.025
                )
                if candidate_score < 0.60 or candidate_score <= current_score + 0.01:
                    self.search_queue.put(("finder_rejected", (revision, candidate_score, current_score, version, ambiguous)))
                    return
                self.search_queue.put(("finder_done", (revision, (destination, corners, candidate_score, version, ambiguous))))
            except Exception as error:
                self.search_queue.put(("operation_error", (revision, "Détection des repères", error.__class__.__name__, str(error))))

        self.finder_thread = Thread(target=worker, daemon=True)
        self.finder_thread.start()
        self._update_workflow_status()
        return True

    def start_auto_tone(self) -> bool:
        if self.source_image is None:
            messagebox.showinfo("Auto image", "Importez d’abord une image.")
            return False
        if self._reject_parallel_alignment_action("Correction"):
            return False
        if not self.auto_pipeline_active:
            self._set_active_stage(2)
        self._show_busy("Correction de l’image en cours…")
        self.auto_adjust_stop.clear()
        if self.auto_pipeline_active:
            self.auto_pipeline_stage = "tone"
        revision = self.state_revision
        image = self.source_image.copy()
        evaluation_size = 125
        scale = evaluation_size / DISPLAY_SIZE
        quad = [(x * scale, y * scale) for x, y in self.quad]
        margin = self.project.cell_margin
        self.progress_var.set(0)
        self.search_label.configure(text="Optimisation automatique du seuil, contraste et de la netteté…")

        def progress(done: int, total: int, score: float) -> None:
            self.search_queue.put(("tone_progress", (revision, done, total, score)))

        def worker() -> None:
            try:
                outcome = optimize_tonal_settings(
                    image,
                    evaluation_size,
                    quad,
                    margin=margin,
                    stop_event=self.auto_adjust_stop,
                    progress=progress,
                    anchors=self.project.anchors,
                    optimize_sampling=False,
                )
                self.search_queue.put(("tone_done", (revision, outcome)))
            except Exception as error:
                self.search_queue.put(("operation_error", (revision, "Auto image", error.__class__.__name__, str(error))))

        self.auto_tone_thread = Thread(target=worker, daemon=True)
        self.auto_tone_thread.start()
        self._update_workflow_status()
        return True

    def start_analysis_optimization(self) -> bool:
        """Optimize the sampling threshold and margin, then analyze the grid."""
        if self.source_image is None:
            messagebox.showinfo("Analyse", "Importez d’abord une image.")
            return False
        if self._reject_parallel_alignment_action("Analyse"):
            return False
        if not self.auto_pipeline_active:
            self._set_active_stage(3)
        self._show_busy("Analyse en cours — recherche du seuil et de la marge…")
        self.auto_adjust_stop.clear()
        if self.auto_pipeline_active:
            self.auto_pipeline_stage = "analysis"
        revision = self.state_revision
        image = self.source_image.copy()
        evaluation_size = ANALYSIS_SIZE
        scale = evaluation_size / DISPLAY_SIZE
        quad = [(x * scale, y * scale) for x, y in self.quad]
        self.progress_var.set(0)
        self.search_label.configure(text="Analyse — optimisation de la marge et du seuil gris…")

        def progress(done: int, total: int, score: float) -> None:
            self.search_queue.put(("analysis_progress", (revision, done, total, score)))

        def worker() -> None:
            try:
                outcome = optimize_sampling_settings(
                    image,
                    evaluation_size,
                    quad,
                    contrast=self.project.contrast,
                    sharpness=self.project.sharpness,
                    binary=self.project.binary_preview,
                    current_threshold=self.project.threshold,
                    current_margin=self.project.cell_margin,
                    stop_event=self.auto_adjust_stop,
                    progress=progress,
                    anchors=self.project.anchors,
                )
                self.search_queue.put(("analysis_done", (revision, outcome)))
            except Exception as error:
                self.search_queue.put(("operation_error", (revision, "Analyse optimisée", error.__class__.__name__, str(error))))

        self.auto_tone_thread = Thread(target=worker, daemon=True)
        self.auto_tone_thread.start()
        self._update_workflow_status()
        return True

    def start_auto_adjust(self) -> bool:
        if self.source_image is None:
            messagebox.showinfo("Auto-ajustement", "Importez d’abord une image.")
            return False
        if self._reject_parallel_alignment_action("Auto-ajustement"):
            return False
        if self.auto_pipeline_active:
            self.auto_pipeline_stage = "adjust"
        self._show_busy("Cadrage fin en cours…")
        self._controls_changed()
        self.auto_adjust_stop.clear()
        evaluation_size = 250
        scale = evaluation_size / DISPLAY_SIZE
        initial_quad = [(x * scale, y * scale) for x, y in self.quad]
        image = prepare_source_image(
            self.source_image,
            contrast=self.project.contrast,
            sharpness=self.project.sharpness,
            color_intensity=self.project.color_intensity,
            grayscale=self.project.grayscale,
            binary_threshold=self.project.threshold if self.project.binary_preview else None,
        )
        revision = self.state_revision
        threshold = self.project.threshold
        margin = max(0, round(self.project.cell_margin * evaluation_size / ANALYSIS_SIZE))
        self.progress_var.set(0)
        self.search_label.configure(text="Auto-ajustement des motifs invariants…")

        def progress(done: int, total: int, score: float) -> None:
            self.search_queue.put(("auto_progress", (revision, done, total, score)))

        def worker() -> None:
            try:
                outcome = auto_adjust_quad(
                    image,
                    initial_quad,
                    evaluation_size,
                    threshold,
                    margin,
                    self.auto_adjust_stop,
                    progress,
                    anchors=self.project.anchors,
                )
                self.search_queue.put(("auto_done", (revision, outcome, scale)))
            except Exception as error:
                self.search_queue.put(("operation_error", (revision, "Auto-ajustement", error.__class__.__name__, str(error))))

        self.auto_adjust_thread = Thread(target=worker, daemon=True)
        self.auto_adjust_thread.start()
        self._update_workflow_status()
        return True

    def show_attempts_window(self, clear: bool = False) -> None:
        created = False
        if self.attempts_window is None or not self.attempts_window.window.winfo_exists():
            self.attempts_window = AttemptsWindow(self)
            created = True
        if clear:
            self.attempts_window.clear()
            self.project.candidates = []
        elif created and self.project.candidates:
            self.attempts_window.load_candidate_records(self.project.candidates)
        self.attempts_window.show()

    def show_smart_window(self, auto_start: bool = False) -> None:
        if not self.analysis_ready:
            messagebox.showinfo("Intelligent", "Lancez d’abord l’étape Analyser.")
            return
        if not self.auto_pipeline_active:
            self._set_active_stage(5)
        if self.smart_window is None or not self.smart_window.window.winfo_exists():
            self.smart_window = SmartDecodeWindow(self)
        else:
            self.smart_window.refresh_from_owner()
        self.smart_window.show()
        if auto_start:
            self.smart_window.start_all_decode()

    def _poll_search_queue(self) -> None:
        try:
            for _ in range(50):
                kind, payload = self.search_queue.get_nowait()
                if kind in {
                    "tone_done", "analysis_done", "finder_done", "finder_rejected",
                    "auto_done", "operation_error", "done", "search_error",
                }:
                    self._hide_busy()
                    self.after(50, self._update_workflow_status)
                if kind == "progress":
                    revision, done, total, attempts, rate = payload
                    if revision != self.state_revision:
                        continue
                    self.progress_var.set(done * 100 / max(1, total))
                    unique = self.attempts_window.unique_candidate_count if self.attempts_window else 0
                    if rate <= 0:
                        self.search_label.configure(
                            text=(
                                f"Démarrage des {self.worker_count_var.get()} processus — "
                                f"{done:,}/{total:,} variantes — {attempts:,} validations initiales"
                            )
                        )
                    else:
                        remaining = max(0, total - done) / rate
                        self._update_busy(
                            f"Recherche en masse — {done:,}/{total:,} variantes · reste {self._format_duration(remaining)}"
                        )
                        self.search_label.configure(
                            text=(
                                f"{done:,}/{total:,} variantes — {rate:,.0f}/s — "
                                f"reste {self._format_duration(remaining)} — {attempts:,} validations — "
                                f"{unique} candidat(s) unique(s)"
                            )
                        )
                elif kind == "checkpoint":
                    revision, signature, next_variant, total = payload
                    if revision != self.state_revision:
                        continue
                    self.project.search_checkpoint = {
                        "signature": signature,
                        "next_variant": int(next_variant),
                        "total": int(total),
                    }
                    if self.project_path and perf_counter() - self.last_checkpoint_save >= 5.0:
                        self.project.probabilities = [row[:] for row in self.probabilities]
                        if self.attempts_window:
                            self.project.candidates = self.attempts_window.candidate_records()
                        self.project.save(self.project_path)
                        self.last_checkpoint_save = perf_counter()
                elif kind == "attempt":
                    revision, snapshot = payload
                    if revision != self.state_revision:
                        continue
                    if self.attempts_window is None:
                        self.attempts_window = AttemptsWindow(self)
                    self.attempts_window.append(snapshot)
                elif kind == "auto_progress":
                    revision, done, total, score = payload
                    if revision != self.state_revision:
                        continue
                    self.progress_var.set(min(100, done * 100 / max(1, total)))
                    self.search_label.configure(text=f"Auto-ajustement — score {score*100:.2f} % — {done}/{total}")
                    self._update_busy(f"Cadrage fin — {done}/{total} · score {score*100:.1f} %")
                elif kind == "tone_progress":
                    revision, done, total, score = payload
                    if revision != self.state_revision:
                        continue
                    self.progress_var.set(min(100, done * 100 / max(1, total)))
                    self.search_label.configure(
                        text=f"Auto image — meilleur score {score*100:.2f} % — {done}/{total}"
                    )
                    self._update_busy(f"Correction de l’image — {done}/{total} · score {score*100:.1f} %")
                elif kind == "analysis_progress":
                    revision, done, total, score = payload
                    if revision != self.state_revision:
                        continue
                    self.progress_var.set(min(100, done * 100 / max(1, total)))
                    self.search_label.configure(
                        text=f"Analyse — seuil/marge, score {score*100:.2f} % — {done}/{total}"
                    )
                    self._update_busy(f"Analyse seuil/marge — {done}/{total} · score {score*100:.1f} %")
                elif kind == "tone_done":
                    revision, outcome = payload
                    if revision != self.state_revision:
                        if self.auto_pipeline_stage == "tone":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                        continue
                    threshold, contrast, sharpness, binary, margin, score, stopped = outcome
                    if stopped:
                        self.search_label.configure(text="Optimisation de l’image arrêtée.")
                        self.auto_pipeline_active = False
                        self.auto_pipeline_stage = ""
                        continue
                    self.threshold_var.set(threshold)
                    self.contrast_var.set(round(contrast * 100))
                    self.sharpness_var.set(round(sharpness * 100))
                    self.margin_var.set(min(8, max(0, round(margin))))
                    self.color_var.set(100)
                    self.grayscale_var.set(True)
                    self.binary_preview_var.set(binary)
                    self._controls_changed()
                    self.correction_ready = True
                    self._update_workflow_status()
                    self.progress_var.set(100)
                    mode = "noir/blanc" if binary else "niveaux de gris"
                    self.search_label.configure(
                        text=(
                            f"Auto image : seuil {threshold}, contraste {contrast:.2f}, "
                            f"netteté {sharpness:.2f}, "
                            f"{mode}, score {score*100:.2f} %"
                        )
                    )
                    if self.auto_pipeline_active and self.auto_pipeline_stage == "tone":
                        if score < AUTO_QUALITY_MINIMUM:
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                            self.search_label.configure(text="Auto interrompu — correction insuffisamment fiable.")
                            self.status_var.set("L’image nécessite une correction manuelle avant de poursuivre.")
                        else:
                            self.search_label.configure(text="Auto — étape 3/5 : optimisation du seuil et de la marge")
                            self.after(10, self.start_analysis_optimization)
                elif kind == "analysis_done":
                    revision, outcome = payload
                    if revision != self.state_revision:
                        if self.auto_pipeline_stage == "analysis":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                        continue
                    threshold, margin, score, stopped = outcome
                    if stopped:
                        self.search_label.configure(text="Analyse optimisée arrêtée.")
                        self.auto_pipeline_active = False
                        self.auto_pipeline_stage = ""
                        continue
                    self.threshold_var.set(threshold)
                    self.margin_var.set(margin)
                    self._controls_changed()
                    self.analyze()
                    self.progress_var.set(100)
                    self.search_label.configure(
                        text=f"Analyse prête — seuil {threshold}, marge {margin}, score {score*100:.2f} %"
                    )
                    if self.auto_pipeline_active and self.auto_pipeline_stage == "analysis":
                        if score < AUTO_QUALITY_MINIMUM:
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                            self.search_label.configure(text="Auto interrompu — cadrage ou analyse insuffisamment fiable.")
                            self.status_var.set("Ajustez manuellement l’image avant de poursuivre.")
                        else:
                            self.auto_pipeline_stage = "search"
                            self.search_label.configure(text="Auto — étape 4/5 : recherche en masse")
                            self.after(10, self.start_search)
                elif kind == "finder_done":
                    revision, finder_payload = payload
                    if revision != self.state_revision:
                        if self.auto_pipeline_stage == "finder":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                        continue
                    if finder_payload is None:
                        self.search_label.configure(text="Repères non détectés — ajustez le seuil gris.")
                        self.status_var.set("Impossible d’identifier trois motifs 1:1:3:1:1 cohérents.")
                        self.alignment_chain_active = False
                        if self.auto_pipeline_stage == "finder":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                    else:
                        points, _source_corners, score, version, ambiguous = finder_payload
                        self._activate_qr_version(version, announce=False)
                        # Turn the automatic estimate into an explicit,
                        # editable proposal. Programmatic selection does not
                        # trigger the combobox callback a second time.
                        self.version_var.set(self._version_choice_label(version))
                        self.detected_version_var.set(
                            f"Détecté : QR standard v{version} · grille {self.grid_size}×{self.grid_size}"
                        )
                        self.quad = points
                        self.alignment_ready = True
                        self._update_workflow_status()
                        self.progress_var.set(100)
                        self.search_label.configure(
                            text=f"QR v{version} détecté — trois repères, score {score*100:.1f} %."
                        )
                        self.status_var.set(
                            (
                                f"Version probablement {version}, résultat ambigu : vérifiez le sélecteur manuel."
                                if ambiguous else
                                f"QR version {version} ({self.grid_size}×{self.grid_size}) — alignement géométrique terminé."
                            )
                        )
                        self.redraw()
                    if finder_payload is not None and (
                        (self.auto_pipeline_active and self.auto_pipeline_stage == "finder")
                        or self.alignment_chain_active
                    ):
                        if self.auto_pipeline_active:
                            self.auto_pipeline_stage = "adjust"
                        self.search_label.configure(text="Alignement — optimisation fine de la perspective")
                        self.after(10, self.start_auto_adjust)
                elif kind == "finder_rejected":
                    revision, candidate_score, current_score, version, ambiguous = payload
                    if revision != self.state_revision:
                        if self.auto_pipeline_stage == "finder":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                        continue
                    self._activate_qr_version(version, announce=False)
                    self.version_var.set(self._version_choice_label(version))
                    self.detected_version_var.set(
                        f"Proposé (faible confiance) : QR v{version} · grille {self.grid_size}×{self.grid_size}"
                    )
                    self.search_label.configure(
                        text=f"Détection rejetée ({candidate_score*100:.1f} %) — alignement actuel conservé ({current_score*100:.1f} %)."
                    )
                    self.status_var.set("Les repères candidats n’étaient pas assez cohérents avec les motifs QR invariants.")
                    self.alignment_ready = True
                    self._update_workflow_status()
                    if self.auto_pipeline_active and self.auto_pipeline_stage == "finder":
                        if current_score < AUTO_QUALITY_MINIMUM:
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                            self.search_label.configure(text="Auto interrompu — image insuffisamment cadrée.")
                        else:
                            self.auto_pipeline_stage = "adjust"
                            self.after(10, self.start_auto_adjust)
                    elif self.alignment_chain_active:
                        self.after(10, self.start_auto_adjust)
                elif kind == "auto_done":
                    revision, outcome, scale = payload
                    if revision != self.state_revision:
                        if self.auto_pipeline_stage == "adjust":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                        continue
                    points, initial_score, final_score, stopped = outcome
                    if not stopped:
                        self.quad = [(x / scale, y / scale) for x, y in points]
                        rebased = self._commit_aligned_image()
                        self.alignment_ready = True
                        self.redraw()
                        self.progress_var.set(100)
                        self.search_label.configure(
                            text=f"Auto-ajustement terminé : {initial_score*100:.2f} % → {final_score*100:.2f} %"
                        )
                        if rebased:
                            self.status_var.set(
                                "Alignement appliqué : les poignées agissent maintenant sur l’image rectifiée."
                            )
                        if self.auto_pipeline_active and self.auto_pipeline_stage == "adjust":
                            if final_score < AUTO_QUALITY_MINIMUM:
                                self.auto_pipeline_active = False
                                self.auto_pipeline_stage = ""
                                self.search_label.configure(text="Auto interrompu — cadrage insuffisamment fiable.")
                            else:
                                self.auto_pipeline_stage = "tone"
                                self.search_label.configure(text="Auto — étape 2/5 : correction de l’image")
                                self.after(10, self.start_auto_tone)
                        self.alignment_chain_active = False
                    else:
                        self.search_label.configure(
                            text=f"Auto-ajustement arrêté — meilleur score {final_score*100:.2f} %"
                        )
                        self.auto_pipeline_active = False
                        self.auto_pipeline_stage = ""
                        self.alignment_chain_active = False
                elif kind == "operation_error":
                    revision, operation, error_name, detail = payload
                    if revision != self.state_revision:
                        continue
                    self.search_label.configure(text=f"{operation} interrompu : {error_name}")
                    self.status_var.set(detail or "Erreur interne du traitement.")
                    self.auto_pipeline_active = False
                    self.auto_pipeline_stage = ""
                elif kind == "done":
                    revision, outcome, elapsed = payload
                    if revision != self.state_revision:
                        if self.auto_pipeline_stage == "search":
                            self.auto_pipeline_active = False
                            self.auto_pipeline_stage = ""
                        continue
                    outcome: SearchOutcome
                    checkpoint = self.project.search_checkpoint
                    if checkpoint:
                        total = int(checkpoint.get("total", outcome.next_variant))
                        if outcome.next_variant >= total:
                            self.project.search_checkpoint = None
                        else:
                            checkpoint["next_variant"] = int(outcome.next_variant)
                    rate = outcome.tested_variants / max(0.001, elapsed)
                    continue_auto = self.auto_pipeline_active and self.auto_pipeline_stage == "search" and not outcome.stopped
                    if outcome.result and outcome.matrix:
                        self._show_result(outcome.result, outcome.matrix)
                        self.search_label.configure(
                            text=(
                                f"Recherche terminée — {outcome.result_count} résultat(s), "
                                f"dont {outcome.binary_count} binaire(s) — {rate:,.0f} variantes/s"
                            )
                        )
                        self.progress_var.set(100)
                    elif outcome.stopped:
                        self.search_label.configure(
                            text=f"Recherche arrêtée — {outcome.attempts:,} validations — {rate:,.0f} variantes/s"
                        )
                    else:
                        self.search_label.configure(
                            text=(
                                f"Aucun résultat plausible après {outcome.attempts:,} validations — "
                                f"{outcome.binary_count} candidat(s) binaire(s) conservé(s) — {rate:,.0f} variantes/s"
                            )
                        )
                    if continue_auto:
                        self.auto_pipeline_active = True
                        self.auto_pipeline_stage = "smart"
                        self.search_label.configure(text="Auto — étape 5/5 : moteur intelligent")
                        self.after(10, lambda: self.show_smart_window(auto_start=True))
                    else:
                        self.auto_pipeline_active = False
                        self.auto_pipeline_stage = ""
                elif kind == "search_error":
                    revision, error_name, error_message = payload
                    if revision != self.state_revision:
                        continue
                    self.search_label.configure(text=f"Erreur de recherche : {error_name}")
                    self.result_text.delete("1.0", tk.END)
                    self.result_text.insert(
                        tk.END,
                        f"La recherche s’est interrompue avant le premier lot.\n\n{error_name}: {error_message}",
                    )
                    self.auto_pipeline_active = False
                    self.auto_pipeline_stage = ""
        except queue.Empty:
            pass
        except Exception as error:
            self.search_label.configure(text=f"Erreur d’affichage des résultats : {error.__class__.__name__}")
            self.status_var.set(str(error))
        self.after(100, self._poll_search_queue)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        seconds = max(0, int(round(seconds)))
        hours, remainder = divmod(seconds, 3600)
        minutes, seconds = divmod(remainder, 60)
        return f"{hours:d}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:d}:{seconds:02d}"

    def _show_result(self, result: DecodeResult, matrix: list[list[int]]) -> None:
        self.last_matrix = [row[:] for row in matrix]
        assessment = result.assessment
        self.result_text.delete("1.0", tk.END)
        self.result_text.insert(
            tk.END,
            f"{assessment.display_text}\n\n"
            f"Type : {assessment.kind} — {assessment.reason}\n"
            f"Plausibilité : {assessment.score * 100:.0f} %\n"
            f"HEX : {assessment.raw_hex or '(aucun octet brut fourni)'}",
        )
        if self.auto_pipeline_active:
            self.search_label.configure(text="Tout automatique terminé — QR décodé avec succès.")
        self.auto_pipeline_active = False
        self.auto_pipeline_stage = ""
        self.bell()

    def save_project(self) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".qrproj.json", filetypes=[("Projet QR", "*.qrproj.json"), ("JSON", "*.json")])
        if not path:
            return
        self._controls_changed()
        self.project.probabilities = [row[:] for row in self.probabilities]
        if self.attempts_window:
            self.project.candidates = self.attempts_window.candidate_records()
        self.project.save(path)
        self.project_path = Path(path)
        self.status_var.set(f"Projet sauvegardé : {Path(path).name}")

    def load_project(self) -> None:
        path = filedialog.askopenfilename(filetypes=[("Projet QR", "*.qrproj.json *.json")])
        if not path:
            return
        pending_image: Image.Image | None = None
        try:
            pending_project = Project.load(path)
            if pending_project.image_path and Path(pending_project.image_path).exists():
                with Image.open(pending_project.image_path) as source:
                    source.load()
                    pending_image = source.convert("RGBA")
                pending_image = self._replay_alignment_history(pending_image, pending_project)
            if not self._stop_codec_workers_and_wait():
                if pending_image is not None:
                    pending_image.close()
                messagebox.showwarning(
                    "Projet",
                    "Le moteur de décodage est toujours actif. Réessayez dans quelques secondes.",
                )
                return
            self._cancel_sampling_recalculation()
            previous_image = self.source_image
            self.project = pending_project
            activate_search_version(self.project.qr_version)
            self.project_path = Path(path)
            self.source_image = pending_image
            if previous_image is not None:
                previous_image.close()
            self.codeword_error_positions.clear()
            self.version_var.set(self._version_choice_label(self.project.qr_version))
            self.detected_version_var.set(
                f"Projet : QR v{self.project.qr_version} · grille {self.grid_size}×{self.grid_size}"
            )
            self.finder_point_mode = False
            self.undo_stack.clear()
            self.redo_stack.clear()
            self.opacity_var.set(self.project.opacity * 100)
            self.threshold_var.set(self.project.threshold)
            self.contrast_var.set(self.project.contrast * 100)
            self.sharpness_var.set(self.project.sharpness * 100)
            self.color_var.set(self.project.color_intensity * 100)
            self.grayscale_var.set(self.project.grayscale)
            self.binary_preview_var.set(self.project.binary_preview)
            self.accept_binary_var.set(self.project.accept_binary_payloads)
            self.continue_results_var.set(self.project.continue_after_results)
            self.margin_var.set(self.project.cell_margin)
            self.anchor_radius_var.set(self.project.anchor_radius * DISPLAY_SIZE)
            self.anchor_mode = False
            self.anchor_status_var.set(
                f"{len(self.project.anchors)} ancrage(s) actif(s)." if self.project.anchors
                else "Aucun point d’ancrage local."
            )
            if self.project.probabilities:
                self.probabilities = [row[:] for row in self.project.probabilities]
                self.raw_probabilities = [row[:] for row in self.project.probabilities]
                self.analysis_ready = True
                self.alignment_ready = True
                self.correction_ready = True
            else:
                self.probabilities = self._empty_probabilities()
                self.raw_probabilities = self._empty_probabilities()
            self.state_revision += 1
            self.last_matrix = None
            if self.attempts_window:
                self.attempts_window.load_candidate_records(self.project.candidates)
            self._update_workflow_status()
            self.redraw()
        except Exception as error:
            if pending_image is not None and self.source_image is not pending_image:
                pending_image.close()
            messagebox.showerror("Projet", f"Impossible d’ouvrir le projet :\n{error}")

    def export_png(self) -> None:
        path = filedialog.asksaveasfilename(defaultextension=".png", filetypes=[("PNG", "*.png")])
        if not path:
            return
        matrix = self.last_matrix or self.current_matrix()
        matrix_image(matrix, module_size=24).save(path)
        self.status_var.set(f"QR exporté : {Path(path).name}")


def run() -> None:
    QRReconstructorApp().mainloop()
