#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""Interface graphique de sauvegarde avec rsync et vérification facultative."""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


APP_NAME = "Sauvegarde rsync"
CONFIG_FILENAME = "config_sauvegarde.json"
PROGRESS_RE = re.compile(r"(\d{1,3})%")


def script_directory() -> Path:
    """Retourne le dossier contenant le script."""
    try:
        return Path(__file__).resolve().parent
    except NameError:
        return Path.cwd()


CONFIG_PATH = script_directory() / CONFIG_FILENAME


def load_config() -> dict:
    """Charge la configuration ou retourne les valeurs par défaut."""
    default = {
        "sources": [],
        "destination": "",
        "verify_after_backup": False,
        "verification_method": "size_date",
    }

    if not CONFIG_PATH.exists():
        return default

    try:
        with CONFIG_PATH.open("r", encoding="utf-8") as config_file:
            data = json.load(config_file)

        if not isinstance(data, dict):
            return default

        method = data.get("verification_method", "size_date")
        if method not in ("size_date", "checksum"):
            method = "size_date"

        sources = data.get("sources", [])
        if not isinstance(sources, list):
            sources = []

        return {
            "sources": sources,
            "destination": data.get("destination", ""),
            "verify_after_backup": bool(
                data.get("verify_after_backup", False)
            ),
            "verification_method": method,
        }
    except (OSError, json.JSONDecodeError, AttributeError):
        return default


def save_config(
    sources: list[str],
    destination: str,
    verify_after_backup: bool,
    verification_method: str,
) -> None:
    """Enregistre la configuration à côté du script."""
    data = {
        "sources": sources,
        "destination": destination,
        "verify_after_backup": verify_after_backup,
        "verification_method": verification_method,
    }
    temporary_path = CONFIG_PATH.with_suffix(".tmp")

    with temporary_path.open("w", encoding="utf-8") as config_file:
        json.dump(data, config_file, ensure_ascii=False, indent=2)

    temporary_path.replace(CONFIG_PATH)


def format_duration(seconds: float) -> str:
    """Formate une durée en heures, minutes et secondes."""
    total_seconds = max(0, int(seconds))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    if hours:
        return f"{hours} h {minutes:02d} min {seconds:02d} s"
    if minutes:
        return f"{minutes} min {seconds:02d} s"
    return f"{seconds} s"


def unique_destination_name(parent: Path, folder_name: str) -> str:
    """Évite les collisions si des sources portent le même nom."""
    candidate = folder_name
    number = 2

    while (parent / candidate).exists():
        candidate = f"{folder_name}_{number}"
        number += 1

    return candidate


def is_rsync_error_line(line: str) -> bool:
    """Détermine si une ligne de sortie rsync semble signaler une erreur."""
    text = line.lower()
    indicators = (
        "rsync error:",
        "rsync:",
        "failed",
        "failure",
        "error",
        "denied",
        "vanished",
        "no such file",
        "cannot",
        "not found",
    )
    return any(indicator in text for indicator in indicators)


class BackupApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.root.title(APP_NAME)
        self.root.geometry("780x660")
        self.root.minsize(680, 560)

        config = load_config()
        self.sources: list[str] = [
            str(Path(path).expanduser())
            for path in config.get("sources", [])
            if isinstance(path, str)
        ]
        self.destination = str(config.get("destination", ""))

        self.events: queue.Queue = queue.Queue()
        self.backup_running = False

        self.verify_var = tk.BooleanVar(
            value=config.get("verify_after_backup", False)
        )
        self.verification_method_var = tk.StringVar(
            value=config.get("verification_method", "size_date")
        )

        self._build_interface()
        self._refresh_sources()
        self.destination_var.set(self.destination)
        self._update_verification_controls()

        self.root.after(100, self._process_events)
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _build_interface(self) -> None:
        main = ttk.Frame(self.root, padding=12)
        main.pack(fill="both", expand=True)

        ttk.Label(
            main,
            text="Dossiers à sauvegarder",
            font=("", 11, "bold"),
        ).pack(anchor="w")

        list_frame = ttk.Frame(main)
        list_frame.pack(fill="both", expand=True, pady=(6, 8))

        self.source_list = tk.Listbox(
            list_frame,
            selectmode=tk.EXTENDED,
            height=8,
            activestyle="dotbox",
        )
        self.source_list.pack(side="left", fill="both", expand=True)

        scrollbar = ttk.Scrollbar(
            list_frame,
            orient="vertical",
            command=self.source_list.yview,
        )
        scrollbar.pack(side="right", fill="y")
        self.source_list.configure(yscrollcommand=scrollbar.set)

        source_buttons = ttk.Frame(main)
        source_buttons.pack(fill="x", pady=(0, 12))

        ttk.Button(
            source_buttons,
            text="Ajouter un dossier",
            command=self._add_source,
        ).pack(side="left")

        ttk.Button(
            source_buttons,
            text="Retirer la sélection",
            command=self._remove_selected_sources,
        ).pack(side="left", padx=6)

        destination_frame = ttk.LabelFrame(
            main,
            text="Destination",
            padding=8,
        )
        destination_frame.pack(fill="x", pady=(0, 12))

        self.destination_var = tk.StringVar()
        ttk.Entry(
            destination_frame,
            textvariable=self.destination_var,
        ).pack(side="left", fill="x", expand=True)

        ttk.Button(
            destination_frame,
            text="Choisir…",
            command=self._choose_destination,
        ).pack(side="left", padx=(8, 0))

        verification_frame = ttk.LabelFrame(
            main,
            text="Vérification après la sauvegarde",
            padding=8,
        )
        verification_frame.pack(fill="x", pady=(0, 12))

        self.verify_checkbox = ttk.Checkbutton(
            verification_frame,
            text="Vérifier que les fichiers ont été correctement copiés",
            variable=self.verify_var,
            command=self._on_verification_option_changed,
        )
        self.verify_checkbox.pack(anchor="w")

        method_frame = ttk.Frame(verification_frame)
        method_frame.pack(fill="x", pady=(6, 0))

        ttk.Label(method_frame, text="Méthode :").pack(side="left")

        self.verification_method_combo = ttk.Combobox(
            method_frame,
            textvariable=self.verification_method_var,
            state="readonly",
            values=("Taille et date (rapide)", "Checksum (plus lent)"),
            width=28,
        )
        self.verification_method_combo.pack(side="left", padx=(8, 0))
        self.verification_method_combo.current(
            1 if self.verification_method_var.get() == "checksum" else 0
        )
        self.verification_method_combo.bind(
            "<<ComboboxSelected>>",
            self._on_verification_method_changed,
        )

        ttk.Label(
            verification_frame,
            text=(
                "Taille et date compare les métadonnées. "
                "Checksum compare le contenu des fichiers."
            ),
            wraplength=700,
        ).pack(anchor="w", pady=(6, 0))

        progress_frame = ttk.LabelFrame(
            main,
            text="Progression",
            padding=10,
        )
        progress_frame.pack(fill="x", pady=(0, 12))

        self.current_label_var = tk.StringVar(value="En attente")
        ttk.Label(
            progress_frame,
            textvariable=self.current_label_var,
        ).pack(anchor="w")

        self.current_progress = ttk.Progressbar(
            progress_frame,
            mode="determinate",
            maximum=100,
        )
        self.current_progress.pack(fill="x", pady=(4, 10))

        self.total_label_var = tk.StringVar(value="Sauvegarde totale : 0 %")
        ttk.Label(
            progress_frame,
            textvariable=self.total_label_var,
        ).pack(anchor="w")

        self.total_progress = ttk.Progressbar(
            progress_frame,
            mode="determinate",
            maximum=100,
        )
        self.total_progress.pack(fill="x", pady=(4, 4))

        self.status_var = tk.StringVar(value="Prêt")
        ttk.Label(main, textvariable=self.status_var).pack(anchor="w")

        self.start_button = ttk.Button(
            main,
            text="Lancer la sauvegarde",
            command=self._start_backup,
        )
        self.start_button.pack(anchor="e", pady=(12, 0))

    def _update_verification_controls(self) -> None:
        state = "readonly" if self.verify_var.get() else "disabled"
        self.verification_method_combo.configure(state=state)

    def _on_verification_option_changed(self) -> None:
        self._update_verification_controls()
        self._persist_config()

    def _on_verification_method_changed(self, _event=None) -> None:
        self.verification_method_var.set(
            "checksum"
            if self.verification_method_combo.current() == 1
            else "size_date"
        )
        self._persist_config()

    def _refresh_sources(self) -> None:
        self.source_list.delete(0, tk.END)
        for source in self.sources:
            self.source_list.insert(tk.END, source)

    def _persist_config(self) -> None:
        self.destination = self.destination_var.get().strip()
        method = self.verification_method_var.get()
        if method not in ("size_date", "checksum"):
            method = "size_date"

        try:
            save_config(
                self.sources,
                self.destination,
                self.verify_var.get(),
                method,
            )
        except OSError as exc:
            messagebox.showerror(
                "Erreur de configuration",
                f"Impossible d'enregistrer la configuration :\n{exc}",
            )

    def _add_source(self) -> None:
        selected = filedialog.askdirectory(
            title="Sélectionner un dossier source"
        )
        if not selected:
            return

        selected = str(Path(selected).expanduser().resolve())
        if selected not in self.sources:
            self.sources.append(selected)
            self._refresh_sources()
            self._persist_config()

    def _remove_selected_sources(self) -> None:
        selected_indices = list(self.source_list.curselection())
        if not selected_indices:
            return

        for index in reversed(selected_indices):
            del self.sources[index]

        self._refresh_sources()
        self._persist_config()

    def _choose_destination(self) -> None:
        selected = filedialog.askdirectory(
            title="Sélectionner le dossier de destination"
        )
        if selected:
            self.destination_var.set(
                str(Path(selected).expanduser().resolve())
            )
            self._persist_config()

    def _start_backup(self) -> None:
        if self.backup_running:
            return

        self.destination = self.destination_var.get().strip()

        if not self.sources:
            messagebox.showwarning(
                "Aucun dossier source",
                "Ajoutez au moins un dossier à sauvegarder.",
            )
            return

        if not self.destination:
            messagebox.showwarning(
                "Destination manquante",
                "Choisissez un dossier de destination.",
            )
            return

        missing = [
            source for source in self.sources
            if not Path(source).is_dir()
        ]
        if missing:
            messagebox.showerror(
                "Dossier source introuvable",
                "Les dossiers suivants n'existent pas :\n\n"
                + "\n".join(missing),
            )
            return

        if shutil.which("rsync") is None:
            messagebox.showerror(
                "rsync introuvable",
                "La commande rsync n'a pas été trouvée. "
                "Installez rsync et vérifiez qu'il est accessible depuis le PATH.",
            )
            return

        try:
            Path(self.destination).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            messagebox.showerror(
                "Destination inaccessible",
                f"Impossible de créer ou d'ouvrir le dossier :\n{exc}",
            )
            return

        self._persist_config()

        self.backup_running = True
        self.start_button.configure(state="disabled")
        self.current_progress["value"] = 0
        self.total_progress["value"] = 0
        self.current_label_var.set("Préparation…")
        self.total_label_var.set("Sauvegarde totale : 0 %")
        self.status_var.set("Sauvegarde en cours…")

        worker = threading.Thread(
            target=self._backup_worker,
            args=(
                list(self.sources),
                self.destination,
                self.verify_var.get(),
                self.verification_method_var.get(),
            ),
            daemon=True,
        )
        worker.start()

    def _backup_worker(
        self,
        sources: list[str],
        destination: str,
        verify_after_backup: bool,
        verification_method: str,
    ) -> None:
        start_time = time.time()
        timestamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        backup_root = Path(destination) / timestamp

        errors: list[str] = []
        error_details: list[str] = []
        source_results: list[dict] = []
        total_sources = len(sources)
        total_files = 0
        total_dirs = 0
        total_size = 0

        try:
            backup_root.mkdir(parents=True, exist_ok=False)
        except Exception as exc:
            self.events.put((
                "fatal",
                f"Impossible de créer le dossier de sauvegarde : {exc}",
            ))
            return

        for source_index, source in enumerate(sources):
            source_path = Path(source)
            target_name = unique_destination_name(
                backup_root,
                source_path.name or "racine",
            )
            target_path = backup_root / target_name

            try:
                target_path.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                message = f"Impossible de créer {target_path} : {exc}"
                errors.append(message)
                error_details.append(message)
                source_results.append({
                    "source": str(source_path),
                    "destination": str(target_path),
                    "return_code": -1,
                    "duration_seconds": 0,
                    "files": 0,
                    "directories": 0,
                    "bytes": 0,
                    "rsync_output": [message],
                    "verification": {
                        "enabled": verify_after_backup,
                        "method": verification_method,
                        "checked": 0,
                        "different": 0,
                        "return_code": None,
                    },
                })
                continue

            self.events.put((
                "source",
                source_index,
                total_sources,
                source_path.name or str(source_path),
                0,
            ))

            command = [
                "rsync",
                "-a",
                "--human-readable",
                "--info=progress2",
                "--stats",
                "--itemize-changes",
                "--out-format=%i|%n%L",
                "--",
                str(source_path) + os.sep,
                str(target_path) + os.sep,
            ]

            source_start = time.time()
            source_output: list[str] = []
            source_percent = 0
            return_code = -1
            files = 0
            dirs = 0
            size = 0

            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    bufsize=0,
                )

                assert process.stdout is not None
                buffer = ""

                # La progression de rsync peut être mise à jour avec des
                # retours chariot plutôt qu'avec des retours à la ligne.
                while True:
                    char = process.stdout.read(1)

                    if char == "" and process.poll() is not None:
                        break
                    if char == "":
                        continue

                    if char in ("\r", "\n"):
                        line = buffer.strip()
                        buffer = ""

                        if not line:
                            continue

                        source_output.append(line)
                        match = PROGRESS_RE.search(line)

                        if match:
                            source_percent = max(
                                0,
                                min(100, int(match.group(1))),
                            )
                            overall = (
                                (source_index + source_percent / 100)
                                / total_sources
                                * 100
                            )
                            self.events.put((
                                "progress",
                                source_index,
                                total_sources,
                                source_path.name or str(source_path),
                                source_percent,
                                overall,
                            ))
                    else:
                        buffer += char

                if buffer.strip():
                    source_output.append(buffer.strip())

                return_code = process.wait()
                output_text = "\n".join(source_output)

                files = self._extract_stat(
                    output_text,
                    "Number of regular files transferred",
                )
                dirs = self._extract_stat(
                    output_text,
                    "Number of created directories",
                )
                size = self._extract_size(output_text)

                total_files += files
                total_dirs += dirs
                total_size += size

                source_errors = [
                    line for line in source_output
                    if is_rsync_error_line(line)
                ]

                if return_code != 0:
                    errors.append(
                        f"{source_path} : rsync s'est terminé avec le "
                        f"code {return_code}."
                    )

                    if source_errors:
                        error_details.extend(
                            f"Source : {source_path}\n"
                            f"Message rsync : {line}"
                            for line in source_errors
                        )
                    else:
                        error_details.append(
                            f"Source : {source_path}\n"
                            f"rsync s'est terminé avec le code {return_code}, "
                            "sans préciser de fichier dans sa sortie."
                        )

                verification_result = {
                    "enabled": verify_after_backup,
                    "method": verification_method,
                    "checked": 0,
                    "different": 0,
                    "return_code": None,
                }

                if verify_after_backup and return_code == 0:
                    self.events.put((
                        "verification",
                        source_index,
                        total_sources,
                        source_path.name or str(source_path),
                    ))

                    (
                        verification_result,
                        verification_errors,
                        verification_details,
                    ) = self._verify_source(
                        source_path,
                        target_path,
                        verification_method,
                    )
                    errors.extend(verification_errors)
                    error_details.extend(verification_details)

                source_results.append({
                    "source": str(source_path),
                    "destination": str(target_path),
                    "return_code": return_code,
                    "duration_seconds": round(
                        time.time() - source_start,
                        2,
                    ),
                    "files": files,
                    "directories": dirs,
                    "bytes": size,
                    "rsync_output": source_output,
                    "verification": verification_result,
                })

                overall = (source_index + 1) / total_sources * 100
                self.events.put((
                    "progress",
                    source_index,
                    total_sources,
                    source_path.name or str(source_path),
                    100 if return_code == 0 else source_percent,
                    overall,
                ))

            except Exception as exc:
                message = f"{source_path} : {exc}"
                errors.append(message)
                error_details.append(
                    f"Source : {source_path}\n"
                    f"Erreur : {exc}\n"
                    f"{traceback.format_exc()}"
                )
                source_output.append(f"Erreur Python : {exc}")
                source_results.append({
                    "source": str(source_path),
                    "destination": str(target_path),
                    "return_code": return_code,
                    "duration_seconds": round(
                        time.time() - source_start,
                        2,
                    ),
                    "files": files,
                    "directories": dirs,
                    "bytes": size,
                    "rsync_output": source_output,
                    "verification": {
                        "enabled": verify_after_backup,
                        "method": verification_method,
                        "checked": 0,
                        "different": 0,
                        "return_code": None,
                    },
                })

        duration = time.time() - start_time
        report_path = backup_root / "rapport_sauvegarde.txt"
        error_log_path = backup_root / "rapport_erreur.log"

        try:
            self._write_report(
                log_path=report_path,
                backup_root=backup_root,
                started_at=datetime.fromtimestamp(start_time),
                duration=duration,
                sources=sources,
                source_results=source_results,
                total_files=total_files,
                total_dirs=total_dirs,
                total_size=total_size,
                errors=errors,
                verify_after_backup=verify_after_backup,
                verification_method=verification_method,
            )
        except Exception as exc:
            errors.append(f"Impossible d'écrire le rapport : {exc}")

        try:
            self._write_error_log(error_log_path, error_details)
        except Exception as exc:
            errors.append(
                f"Impossible d'écrire le journal d'erreurs : {exc}"
            )

        self.events.put((
            "finished",
            str(backup_root),
            str(report_path),
            str(error_log_path),
            duration,
            total_files,
            total_dirs,
            total_size,
            errors,
        ))

    @staticmethod
    def _verify_source(
        source_path: Path,
        target_path: Path,
        method: str,
    ) -> tuple[dict, list[str], list[str]]:
        """Compare la source et sa copie avec rsync en mode simulation."""
        command = [
            "rsync",
            "-ani",
            "--out-format=%i|%n",
        ]

        if method == "checksum":
            command.append("--checksum")

        command.extend([
            "--",
            str(source_path) + os.sep,
            str(target_path) + os.sep,
        ])

        errors: list[str] = []
        details: list[str] = []
        differing_paths: list[str] = []

        try:
            process = subprocess.run(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except Exception as exc:
            message = (
                f"Vérification impossible pour {source_path} : {exc}"
            )
            errors.append(message)
            details.append(
                f"Vérification de : {source_path}\nErreur : {exc}"
            )
            return (
                {
                    "enabled": True,
                    "method": method,
                    "checked": 0,
                    "different": 0,
                    "return_code": -1,
                },
                errors,
                details,
            )

        for line in process.stdout.splitlines():
            if "|" not in line:
                continue

            item_status, relative_path = line.split("|", 1)
            relative_path = relative_path.strip()

            if item_status.strip():
                differing_paths.append(relative_path)
                details.append(
                    f"Fichier différent ou manquant ({method}) : "
                    f"{source_path.name}/{relative_path}"
                )

        if process.returncode != 0:
            stderr_lines = [
                line.strip()
                for line in process.stderr.splitlines()
                if line.strip()
            ]
            errors.append(
                f"Échec de la vérification pour {source_path} "
                f"(code rsync {process.returncode})."
            )

            if stderr_lines:
                details.extend(
                    f"Erreur de vérification pour {source_path} : {line}"
                    for line in stderr_lines
                )
            else:
                details.append(
                    f"Vérification de : {source_path}\n"
                    f"rsync s'est terminé avec le code "
                    f"{process.returncode}."
                )

        if differing_paths:
            errors.append(
                f"{len(differing_paths)} fichier(s) différent(s) ou "
                f"manquant(s) après vérification de {source_path}."
            )

        return (
            {
                "enabled": True,
                "method": method,
                "checked": len(differing_paths),
                "different": len(differing_paths),
                "return_code": process.returncode,
            },
            errors,
            details,
        )

    @staticmethod
    def _extract_stat(output: str, label: str) -> int:
        pattern = re.compile(
            rf"^\s*{re.escape(label)}:\s*([\d,]+)",
            re.MULTILINE,
        )
        match = pattern.search(output)
        if not match:
            return 0
        return int(match.group(1).replace(",", ""))

    @staticmethod
    def _extract_size(output: str) -> int:
        pattern = re.compile(
            r"^\s*Total transferred file size:\s*([\d,]+)\s+bytes",
            re.MULTILINE,
        )
        match = pattern.search(output)
        if not match:
            return 0
        return int(match.group(1).replace(",", ""))

    @staticmethod
    def _write_error_log(log_path: Path, error_details: list[str]) -> None:
        """Écrit les erreurs de copie et les différences de vérification."""
        if error_details:
            lines = [
                "FICHIERS / ERREURS DE COPIE ET DE VÉRIFICATION",
                "=" * 48,
                "Les chemins ci-dessous sont ceux signalés par rsync.",
                "",
            ]
            for detail in error_details:
                lines.extend([detail, "-" * 48])
        else:
            lines = [
                "Aucune erreur de copie ou de vérification signalée.",
            ]

        with log_path.open("w", encoding="utf-8") as log_file:
            log_file.write("\n".join(lines) + "\n")

    @staticmethod
    def _write_report(
        log_path: Path,
        backup_root: Path,
        started_at: datetime,
        duration: float,
        sources: list[str],
        source_results: list[dict],
        total_files: int,
        total_dirs: int,
        total_size: int,
        errors: list[str],
        verify_after_backup: bool,
        verification_method: str,
    ) -> None:
        if verification_method == "checksum":
            method_label = "Checksum (comparaison du contenu)"
        else:
            method_label = "Taille et date"

        lines = [
            "RAPPORT DE SAUVEGARDE RSYNC",
            "=" * 32,
            f"Début : {started_at.strftime('%Y-%m-%d %H:%M:%S')}",
            f"Durée : {format_duration(duration)}",
            f"Dossier de sauvegarde : {backup_root}",
            f"Nombre de dossiers source : {len(sources)}",
            f"Nombre de fichiers transférés : {total_files}",
            f"Nombre de dossiers créés (selon rsync) : {total_dirs}",
            f"Taille transférée : {total_size:,} octets",
            (
                "Vérification après sauvegarde : "
                + ("Activée" if verify_after_backup else "Désactivée")
            ),
        ]

        if verify_after_backup:
            lines.append(f"Méthode de vérification : {method_label}")

        lines.extend([
            f"Nombre d'erreurs : {len(errors)}",
            "",
            "DÉTAIL PAR DOSSIER",
            "-" * 32,
        ])

        for result in source_results:
            lines.extend([
                f"Source : {result['source']}",
                f"Destination : {result['destination']}",
                f"Code rsync : {result['return_code']}",
                f"Durée : {format_duration(result['duration_seconds'])}",
                f"Fichiers transférés : {result['files']}",
                f"Dossiers créés : {result['directories']}",
                f"Taille transférée : {result['bytes']:,} octets",
                "",
                "SORTIE COMPLÈTE DE RSYNC",
                "-" * 32,
            ])

            rsync_output = result.get("rsync_output", [])
            if rsync_output:
                lines.extend(rsync_output)
            else:
                lines.append("(rsync n'a fourni aucune sortie.)")

            verification = result.get("verification", {})
            if verification.get("enabled"):
                lines.extend([
                    "",
                    f"Vérification : {method_label}",
                    "Fichiers différents ou manquants : "
                    f"{verification.get('different', 0)}",
                    "Code rsync de vérification : "
                    f"{verification.get('return_code')}",
                ])

            lines.extend(["", "=" * 72, ""])

        if errors:
            lines.extend(["RÉSUMÉ DES ERREURS", "-" * 32])
            lines.extend(f"- {error}" for error in errors)
        else:
            lines.append("Aucune erreur signalée.")

        with log_path.open("w", encoding="utf-8") as log_file:
            log_file.write("\n".join(lines) + "\n")

    def _process_events(self) -> None:
        try:
            while True:
                event = self.events.get_nowait()
                kind = event[0]

                if kind == "source":
                    _, index, total, name, percent = event
                    self.current_label_var.set(
                        f"Dossier {index + 1}/{total} : {name}"
                    )
                    self.current_progress["value"] = percent

                elif kind == "verification":
                    _, index, total, name = event
                    self.current_label_var.set(
                        f"Vérification {index + 1}/{total} : {name}"
                    )
                    self.status_var.set(
                        "Vérification des fichiers en cours…"
                    )

                elif kind == "progress":
                    _, index, total, name, current, overall = event
                    self.current_label_var.set(
                        f"Dossier {index + 1}/{total} : "
                        f"{name} — {current} %"
                    )
                    self.current_progress["value"] = current
                    self.total_progress["value"] = overall
                    self.total_label_var.set(
                        f"Sauvegarde totale : {overall:.1f} % "
                        f"({index + 1}/{total} dossiers)"
                    )

                elif kind == "fatal":
                    self.backup_running = False
                    self.start_button.configure(state="normal")
                    self.status_var.set("Échec")
                    messagebox.showerror("Erreur", event[1])

                elif kind == "finished":
                    (
                        _,
                        backup_root,
                        report_path,
                        error_log_path,
                        duration,
                        total_files,
                        total_dirs,
                        total_size,
                        errors,
                    ) = event

                    self.backup_running = False
                    self.start_button.configure(state="normal")
                    self.current_progress["value"] = 100
                    self.total_progress["value"] = 100
                    self.total_label_var.set(
                        "Sauvegarde totale : terminée"
                    )

                    summary = (
                        f"Durée : {format_duration(duration)}\n\n"
                        f"Fichiers transférés : {total_files}\n"
                        f"Dossiers créés : {total_dirs}\n"
                        f"Taille transférée : {total_size:,} octets\n\n"
                        f"Emplacement : {backup_root}\n"
                        f"Rapport : {report_path}\n"
                        f"Journal des erreurs : {error_log_path}"
                    )

                    if errors:
                        self.status_var.set(
                            f"Terminé avec {len(errors)} erreur(s)"
                        )
                        messagebox.showwarning(
                            "Sauvegarde terminée avec des erreurs",
                            summary + "\n\n" + "\n".join(errors),
                        )
                    else:
                        self.status_var.set(
                            "Sauvegarde terminée avec succès"
                        )
                        messagebox.showinfo(
                            "Sauvegarde terminée",
                            summary,
                        )

        except queue.Empty:
            pass

        self.root.after(100, self._process_events)

    def _on_close(self) -> None:
        if self.backup_running:
            if not messagebox.askyesno(
                "Sauvegarde en cours",
                "Une sauvegarde est en cours. Voulez-vous vraiment fermer "
                "le programme ?",
            ):
                return

        self._persist_config()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    BackupApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()