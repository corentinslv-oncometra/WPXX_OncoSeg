"""Organ HU and a cancer-specific lesion mask for one exam.

Détecter sends the organ task and the cancer lesion task to a private Kaggle
GPU. Set ONCOMETRA_TOTALSEG_DEVICE=cpu before `python -m app.oncometra` to keep
that detection on the local processor. scripts/run.ps1 selects Kaggle. The
cohort page can send every CT exam of one cohort, one after another. An
existing DICOM SEG tumor stays in place so the automatic lesion can be compared
with it.
"""

from __future__ import annotations

from functools import lru_cache
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time

import numpy as np
import SimpleITK as sitk

from app.services.storage import DATA_ROOT

logger = logging.getLogger(__name__)
ORGAN_TASK = "total"
_status_lock = threading.Lock()
_status: dict[str, dict] = {}
_runs: dict[str, int] = {}
_cancel_events: dict[str, threading.Event] = {}
_run_devices: dict[str, str] = {}
_active_case: str | None = None
# Open tasks only. Kidney cysts are not a tumor model and are intentionally absent.
_LESION_TASKS = (
    (("hepatocellular", "hepat", "liver", "hcc"), "liver_lesions", ("lesion", "tumor")),
    (("lung", "pulm", "nsclc", "sclc", "bronch"), "lung_nodules", ("nodule",)),
)


def autoseg_root() -> Path:
    return DATA_ROOT / "autoseg"


def series_result_dir(series_uid: str) -> Path:
    return autoseg_root() / series_uid


def _retire_fast_organs(stored: Path) -> None:
    """Drop a local --fast organ mask so the next run uses the full task."""
    organs = stored / "organs.nii.gz"
    table = stored / "hu.json"
    if not organs.is_file() or not table.is_file():
        return
    try:
        payload = json.loads(table.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if payload.get("organ_mode") == "fast" and payload.get("device") == "cpu":
        organs.unlink()


def segmentation_device() -> str:
    forced = (os.environ.get("ONCOMETRA_TOTALSEG_DEVICE") or os.environ.get("ONCORADAR_TOTALSEG_DEVICE") or "").strip().lower()
    if forced in {"cpu", "gpu", "mps", "kaggle"}:
        return forced
    return "kaggle"


def lesion_task_for_cancer(cancer: str) -> tuple[str, tuple[str, ...]] | None:
    folded = (cancer or "").lower()
    for needles, task, labels in _LESION_TASKS:
        if any(needle in folded for needle in needles):
            return task, labels
    return None


def hu_rows(ct: np.ndarray, labels: np.ndarray, names: dict[int, str], voxel_mm3: float) -> list[dict]:
    rows = []
    for label_id, name in names.items():
        values = ct[labels == int(label_id)]
        if values.size < 8:
            continue
        values = values.astype(np.float64, copy=False)
        rows.append({
            "name": str(name),
            "label": str(name).replace("_", " "),
            "voxels": int(values.size),
            "volume_mm3": round(float(values.size) * voxel_mm3, 1),
            "hu_mean": round(float(values.mean()), 1),
            "hu_median": round(float(np.median(values)), 1),
            "hu_std": round(float(values.std()), 1),
            "hu_min": round(float(values.min()), 1),
            "hu_max": round(float(values.max()), 1),
            "hu_p05": round(float(np.percentile(values, 5)), 1),
            "hu_p25": round(float(np.percentile(values, 25)), 1),
            "hu_p75": round(float(np.percentile(values, 75)), 1),
            "hu_p95": round(float(np.percentile(values, 95)), 1),
        })
    rows.sort(key=lambda item: item["label"].lower())
    return rows


def binary_labels(labels: np.ndarray, names: dict[int, str], needles: tuple[str, ...]) -> np.ndarray:
    mask = np.zeros(labels.shape, dtype=np.uint8)
    for label_id, name in names.items():
        folded = str(name).lower()
        if any(needle in folded for needle in needles) and "vessel" not in folded:
            mask[labels == int(label_id)] = 1
    return mask


def totalseg_python() -> Path:
    path = Path(__file__).resolve().parents[2] / ".venv-totalseg" / "Scripts" / "python.exe"
    if not path.is_file():
        raise FileNotFoundError("TotalSegmentator n’est pas installé dans .venv-totalseg.")
    return path


def totalseg_cli() -> Path:
    folder = totalseg_python().parent
    for name in ("TotalSegmentator.exe", "TotalSegmentator.cmd", "totalsegmentator.exe"):
        path = folder / name
        if path.is_file():
            return path
    raise FileNotFoundError("La commande TotalSegmentator est introuvable.")


@lru_cache(maxsize=4)
def class_names(task: str) -> dict[int, str]:
    script = Path(__file__).resolve().parent / "ts_class_map.py"
    completed = subprocess.run(
        [str(totalseg_python()), str(script), task],
        check=True, capture_output=True, text=True,
    )
    payload = json.loads(completed.stdout)
    return {int(key): str(value) for key, value in payload.items()}


def on_reference_grid(reference, moving):
    if mask_matches_image(reference, moving):
        return moving
    return sitk.Resample(moving, reference, sitk.Transform(), sitk.sitkNearestNeighbor, 0, moving.GetPixelID())


def mask_matches_image(reference, moving) -> bool:
    """True when both volumes share the exam grid. A foreign mask must not be resampled onto it."""
    return (
        tuple(int(n) for n in moving.GetSize()) == tuple(int(n) for n in reference.GetSize())
        and np.allclose(moving.GetOrigin(), reference.GetOrigin(), atol=1e-2)
        and np.allclose(moving.GetSpacing(), reference.GetSpacing(), atol=1e-3)
        and np.allclose(moving.GetDirection(), reference.GetDirection(), atol=1e-4)
    )


def _image_header(path: Path):
    reader = sitk.ImageFileReader()
    reader.SetFileName(str(path))
    reader.ReadImageInformation()
    return reader


def discard_foreign_mask(image: Path, mask: Path) -> bool:
    """Delete a mask that is not on this exam's grid. Returns True when the file was removed."""
    if not image.is_file() or not mask.is_file():
        return False
    exam = _image_header(image)
    moving = _image_header(mask)
    same = (
        tuple(int(n) for n in moving.GetSize()) == tuple(int(n) for n in exam.GetSize())
        and np.allclose(moving.GetOrigin(), exam.GetOrigin(), atol=1e-2)
        and np.allclose(moving.GetSpacing(), exam.GetSpacing(), atol=1e-3)
        and np.allclose(moving.GetDirection(), exam.GetDirection(), atol=1e-4)
    )
    if same:
        return False
    mask.unlink()
    return True


def load_organ_table(case_dir: Path) -> dict | None:
    path = case_dir / "organs.json"
    if not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else None


def attach_stored_result(case_id: str) -> None:
    """Copy the organ table onto the case. The segmentation file is never replaced."""
    from app.db import SessionLocal
    from app.oncometra import image_directory
    from app.oncometra_models import WorkspaceCase

    with SessionLocal() as db:
        case = db.get(WorkspaceCase, case_id)
        if case is None:
            return
        source = dict(case.source or {})
    uid = str(source.get("series_instance_uid") or "")
    stored = series_result_dir(uid)
    table = stored / "hu.json"
    if not uid or not table.is_file():
        return
    folder = image_directory(case)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "organs.json").write_text(table.read_text(encoding="utf-8"), encoding="utf-8")


def dice_score(prediction, reference) -> float | None:
    """Overlap of the detected lesion and the reference segment. 1 is a perfect match."""
    predicted = np.asarray(prediction).astype(bool)
    truth = np.asarray(reference).astype(bool)
    if predicted.shape != truth.shape:
        return None
    denominator = int(predicted.sum()) + int(truth.sum())
    if denominator == 0:
        return None
    return 2 * int(np.logical_and(predicted, truth).sum()) / denominator


def _reference_mask(folder: Path, image):
    path = folder / "reference.nii.gz"
    if not path.is_file():
        return None
    mask = sitk.GetArrayFromImage(on_reference_grid(image, sitk.ReadImage(str(path))))
    if mask.shape != tuple(reversed(image.GetSize())):
        return None
    return mask > 0


def organ_color(label_id: int) -> list[int]:
    """Stable distinct color. The same TotalSegmentator label keeps the same hue."""
    hue = (float(label_id) * 137.508) % 360.0
    saturation, value = 0.72, 0.95
    chroma = value * saturation
    match = chroma * (1 - abs((hue / 60.0) % 2 - 1))
    base = value - chroma
    sector = int(hue // 60) % 6
    red, green, blue = (
        (chroma, match, 0.0), (match, chroma, 0.0), (0.0, chroma, match),
        (0.0, match, chroma), (match, 0.0, chroma), (chroma, 0.0, match),
    )[sector]
    return [int(round((channel + base) * 255)) for channel in (red, green, blue)]


_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_PERCENT = re.compile(r"(?<!\d)(\d{1,3})(?:\.\d+)?\s*%")


def output_percent(line: str) -> int | None:
    """Read a tqdm percentage. Later bars in the same run are ignored by the caller."""
    match = _PERCENT.search(_ANSI.sub("", line))
    if match is None:
        return None
    value = int(match.group(1))
    return value if value <= 100 else None


def span_percent(low: int, high: int, inner: int) -> int:
    inner = max(0, min(100, int(inner)))
    return int(round(low + (high - low) * inner / 100))


def remote_percent(detail: str) -> int:
    """Coarse place of a Kaggle job. The notebook itself does not report a percentage."""
    if detail.startswith("Préparation du volume"):
        return 8
    if detail.startswith("Envoi du volume"):
        return 18
    if detail.startswith("Démarrage du notebook"):
        return 30
    if "QUEUED" in detail or "PENDING" in detail:
        return 40
    if "RUNNING" in detail:
        return 62
    if detail.startswith("Récupération"):
        return 88
    if detail.startswith("GPU Kaggle"):
        return 50
    return 12


def run_totalseg(task: str, source: Path, output: Path, *, fast: bool, on_progress=None) -> None:
    command = [str(totalseg_cli()), "-i", str(source), "-o", str(output), "-ta", task,
               "--ml", "--statistics", "--statistics_extra", "--device", "cpu"]
    if fast:
        command.append("--fast")
    output.parent.mkdir(parents=True, exist_ok=True)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
    pending = b""
    tail: list[str] = []
    try:
        assert process.stdout is not None
        while True:
            chunk = process.stdout.read(4096)
            if not chunk:
                break
            pending += chunk
            pieces = re.split(br"[\r\n]", pending)
            pending = pieces.pop()
            for piece in pieces:
                _read_progress(piece, tail, on_progress)
        if pending.strip():
            _read_progress(pending, tail, on_progress)
        code = process.wait()
    finally:
        if process.poll() is None:
            process.kill()
    if code:
        detail = tail[-1][:240] if tail else f"code {code}"
        raise RuntimeError(f"TotalSegmentator a échoué ({task}) : {detail}")


def _read_progress(piece: bytes, tail: list[str], on_progress) -> None:
    text = _ANSI.sub("", piece.decode("utf-8", "replace")).strip()
    if not text:
        return
    tail.append(text)
    del tail[:-8]
    percent = output_percent(text)
    if percent is not None and on_progress is not None:
        on_progress(percent)


def detection_status(case_id: str) -> dict:
    with _status_lock:
        current = _status.get(case_id)
        if current:
            payload = dict(current)
        else:
            payload = {"state": "idle", "detail": "", "error": "", "seeded": False, "percent": 0}
    started = payload.get("started_at")
    if started:
        end = payload.get("finished_at") or time.time()
        payload["elapsed_s"] = max(0, int(end - started))
    else:
        payload["elapsed_s"] = 0
    payload.setdefault("percent", 0)
    return payload


class DetectionCancelled(RuntimeError):
    """The reader stopped this detection."""


def _set_status(case_id: str, *, run_id: int | None = None, **fields) -> None:
    with _status_lock:
        if run_id is not None and _runs.get(case_id) != run_id:
            return
        current = dict(_status.get(case_id) or {"state": "idle", "detail": "", "error": "", "seeded": False, "percent": 0})
        if current.get("state") == "cancelled" and fields.get("state") != "cancelled":
            return
        if "percent" in fields and current.get("state") == "running" and fields.get("state", "running") == "running":
            fields["percent"] = max(int(current.get("percent") or 0), int(fields["percent"]))
        if fields.get("state") == "done":
            fields["percent"] = 100
            fields.setdefault("finished_at", time.time())
        elif fields.get("state") in {"error", "cancelled"}:
            fields.setdefault("finished_at", time.time())
        current.update(fields)
        _status[case_id] = current


def detection_device(requested: str | None = None) -> str:
    """A click chooses cpu or kaggle. An empty request keeps the process default."""
    text = (requested or "").strip().lower()
    if text in {"cpu", "kaggle"}:
        return text
    if text:
        raise RuntimeError("Mode de détection inconnu. Choisis local ou Kaggle.")
    return segmentation_device()


def start_detection(case_id: str, study_id: str, device: str | None = None) -> dict:
    global _active_case
    launch = False
    run_id = 0
    chosen = detection_device(device)
    with _status_lock:
        active = _status.get(_active_case or "", {})
        if _active_case and _active_case != case_id and active.get("state") == "running":
            raise RuntimeError("Une détection est déjà en cours sur un autre examen.")
        current = _status.get(case_id) or {}
        if current.get("state") != "running":
            _active_case = case_id
            run_id = _runs.get(case_id, 0) + 1
            _runs[case_id] = run_id
            _run_devices[case_id] = chosen
            _cancel_events[case_id] = threading.Event()
            detail = "Préparation de l’envoi vers un GPU Kaggle…" if chosen == "kaggle" else "Préparation de la détection locale…"
            _status[case_id] = {
                "state": "running", "detail": detail, "error": "", "seeded": False,
                "percent": 1, "started_at": time.time(), "device": chosen,
            }
            launch = True
    if launch:
        threading.Thread(target=_detect_worker, args=(case_id, study_id, run_id, chosen), daemon=True).start()
    return detection_status(case_id)


def cancel_detection(case_id: str) -> dict:
    """Stop the detection shown in the dialog and ask Kaggle to drop its notebook."""
    event = None
    with _status_lock:
        current = _status.get(case_id) or {}
        if current.get("state") == "running":
            event = _cancel_events.get(case_id)
            if event is not None:
                event.set()
            current.update({
                "state": "cancelled", "detail": "Détection annulée.", "error": "",
                "finished_at": time.time(),
            })
            _status[case_id] = current
    if event is not None and _run_devices.get(case_id) == "kaggle":
        threading.Thread(target=_cancel_remote, daemon=True).start()
    return detection_status(case_id)


def _cancel_remote() -> None:
    try:
        from app.services.kaggle_autoseg import cancel_remote_session
        cancel_remote_session()
    except Exception:
        logger.exception("Kaggle did not confirm the cancellation")


def _detect_worker(case_id: str, study_id: str, run_id: int, device: str) -> None:
    global _active_case
    from app.services.kaggle_autoseg import RemoteCancelled

    def report(target: str, **fields) -> None:
        _set_status(target, run_id=run_id, **fields)

    try:
        result = execute_case(case_id, study_id, report=report, device=device)
        if _cancel_events.get(case_id) is not None and _cancel_events[case_id].is_set():
            raise DetectionCancelled()
        _set_status(case_id, run_id=run_id, state="done", detail=result["detail"], error="", seeded=result["seeded"], dice=result.get("dice"))
    except (DetectionCancelled, RemoteCancelled):
        _set_status(case_id, run_id=run_id, state="cancelled", detail="Détection annulée.", error="", seeded=False)
    except Exception as error:
        if _cancel_events.get(case_id) is not None and _cancel_events[case_id].is_set():
            _set_status(case_id, run_id=run_id, state="cancelled", detail="Détection annulée.", error="", seeded=False)
        else:
            logger.exception("Automatic detection failed for %s", case_id)
            _set_status(case_id, run_id=run_id, state="error", detail="", error=str(error), seeded=False)
    finally:
        with _status_lock:
            if _active_case == case_id and _runs.get(case_id) == run_id:
                _active_case = None


def place_available_masks(case_id: str, study_id: str) -> None:
    """Put an already computed mask on this exam. A click never starts a segmentation."""
    folder = DATA_ROOT / "workspace" / "cases" / case_id
    if (folder / "organ_labels.nii.gz").is_file() and (folder / "organs.json").is_file():
        return
    execute_case(case_id, study_id, device="cpu", reuse_only=True, report=lambda _case, **_fields: None)


def execute_case(case_id: str, study_id: str, runner=None, report=None, device: str | None = None, reuse_only: bool = False) -> dict:
    """Segment one exam. An existing organ file is reused instead of running twice.

    reuse_only copies a mask that is already on this exam's grid. A missing or
    foreign mask stays where it is, and no segmentation is started.
    """
    from app.db import SessionLocal
    from app.oncometra_models import WorkspaceCase, WorkspaceProject

    runner = runner or run_totalseg
    report = report or (lambda _case, **_fields: None)
    with SessionLocal() as db:
        case = db.get(WorkspaceCase, case_id)
        if case is None:
            raise RuntimeError("Examen introuvable.")
        project = db.get(WorkspaceProject, case.project_id)
        source = dict(case.source or {})
        cancer = project.cancer_origin if project else ""
    folder = DATA_ROOT / "workspace" / "cases" / case_id
    image_path = folder / "image.nii.gz"
    if not image_path.is_file():
        raise RuntimeError("Le volume de cet examen est introuvable.")
    uid = str(source.get("series_instance_uid") or case_id)
    stored = series_result_dir(uid)
    stored.mkdir(parents=True, exist_ok=True)
    organs_path = stored / "organs.nii.gz"
    if reuse_only and not organs_path.is_file():
        return {"detail": "Aucun masque enregistré pour cet examen.", "seeded": False, "dice": None}
    image = sitk.ReadImage(str(image_path))
    if reuse_only and not mask_matches_image(image, sitk.ReadImage(str(organs_path))):
        return {"detail": "Aucun masque enregistré pour cet examen.", "seeded": False, "dice": None}
    if not reuse_only:
        discard_foreign_mask(image_path, organs_path)
        discard_foreign_mask(image_path, stored / "lesions.nii.gz")
    _retire_fast_organs(stored)
    chosen = lesion_task_for_cancer(cancer)
    has_lesions = chosen is not None
    organ_low, organ_high = (4, 46) if has_lesions else (4, 90)
    lesion_low, lesion_high = 48, 92
    sent = {"percent": 1}

    def emit(percent: int, detail: str) -> None:
        event = _cancel_events.get(case_id)
        if event is not None and event.is_set():
            raise DetectionCancelled()
        percent = max(sent["percent"], int(percent))
        sent["percent"] = percent
        report(case_id, state="running", detail=detail, error="", seeded=False, percent=percent)

    def segment(task: str, source_path: Path, output: Path, *, fast: bool, low: int, high: int, detail: str) -> None:
        peak = {"value": -1}

        def on_progress(inner: int) -> None:
            if inner <= peak["value"]:
                return
            peak["value"] = inner
            emit(span_percent(low, high, inner), detail)

        emit(low, detail)
        if runner is run_totalseg:
            run_totalseg(task, source_path, output, fast=fast, on_progress=on_progress)
        else:
            runner(task, source_path, output, fast=fast)
        emit(high, detail)

    remote = detection_device(device) == "kaggle"
    if remote:
        from app.services.kaggle_autoseg import ensure_remote_masks
        ensure_remote_masks(
            image_path, uid, chosen[0] if chosen else None, stored,
            report=lambda detail: emit(remote_percent(detail), detail),
            stop=_cancel_events.get(case_id),
        )
    if organs_path.is_file():
        emit(organ_high, "Organes déjà calculés.")
    elif remote:
        raise RuntimeError("Le GPU Kaggle n’a pas renvoyé le masque des organes.")
    else:
        segment(ORGAN_TASK, image_path, organs_path, fast=False, low=organ_low, high=organ_high, detail="Segmentation des organes…")
    names = class_names(ORGAN_TASK)
    labels = sitk.GetArrayFromImage(on_reference_grid(image, sitk.ReadImage(str(organs_path))))
    labels = np.rint(labels).astype(np.uint16)
    spacing = image.GetSpacing()
    voxel_mm3 = float(spacing[0] * spacing[1] * spacing[2])
    organ_labels = labels
    present = [int(value) for value in np.unique(organ_labels) if int(value) > 0]
    legend = [{"id": label_id, "name": names.get(label_id, f"label_{label_id}"),
               "label": names.get(label_id, f"Label {label_id}").replace("_", " "),
               "color": organ_color(label_id)} for label_id in present]
    tumor_task = None
    tumor_note = ""
    seeded = False
    lesion_mask = None
    seg_kept = bool(source.get("seg_used") or source.get("tumor_from_seg"))
    if chosen is None:
        tumor_note = "Aucun modèle ouvert de lésion ne correspond à ce type de cancer."
        if seg_kept:
            tumor_note += " Le segment SEG est conservé."
    else:
        tumor_task, needles = chosen
        lesions_path = stored / "lesions.nii.gz"
        lesions_fit = lesions_path.is_file() and (
            not reuse_only or mask_matches_image(image, sitk.ReadImage(str(lesions_path)))
        )
        if lesions_fit:
            emit(lesion_high, "Lésions déjà calculées.")
        elif reuse_only:
            lesions_path = None
        elif remote:
            raise RuntimeError("Le GPU Kaggle n’a pas renvoyé le masque des lésions.")
        else:
            try:
                segment(tumor_task, image_path, lesions_path, fast=False, low=lesion_low, high=lesion_high, detail="Segmentation des lésions…")
            except Exception as error:
                tumor_note = f"Organes prêts. La détection des lésions a échoué : {error}"
                if seg_kept:
                    tumor_note += " Le segment SEG est conservé."
                lesions_path = None
        if lesions_path and lesions_path.is_file():
            lesion_names = class_names(tumor_task)
            lesion_labels = np.rint(sitk.GetArrayFromImage(on_reference_grid(
                image, sitk.ReadImage(str(lesions_path))))).astype(np.uint16)
            mask = binary_labels(lesion_labels, lesion_names, needles)
            if int(mask.sum()):
                lesion_mask = mask
                tumor = sitk.GetImageFromArray(mask.astype(np.uint8))
                tumor.CopyInformation(image)
                sitk.WriteImage(tumor, str(stored / "tumor.nii.gz"), True)
                outcome = _record_ai_lesion(study_id, mask)
                seeded = outcome == "added"
                tumor_note = f"Lésions proposées par {tumor_task}."
                if seeded:
                    tumor_note += " La lésion « AI lesion detection » a été ajoutée."
                elif outcome == "covered":
                    tumor_note += " Elle est déjà couverte par une lésion enregistrée."
                else:
                    tumor_note += " La lésion « AI lesion detection » est affichée avec les organes."
                if seg_kept:
                    tumor_note += " Le segment SEG est conservé pour la comparaison."
            else:
                tumor_note = f"La tâche {tumor_task} n’a trouvé aucune lésion."
                if seg_kept:
                    tumor_note += " Le segment SEG est conservé."
    dice = None
    if lesion_mask is not None and seg_kept:
        reference = _reference_mask(folder, image)
        if reference is not None:
            dice = dice_score(lesion_mask, reference)
            if dice is not None:
                shown = f"{dice:.2f}".replace(".", ",")
                tumor_note += f" Score Dice {shown} par rapport au segment SEG."
    if lesion_mask is not None:
        labels = organ_labels.copy()
        labels[lesion_mask > 0] = np.uint16(65000)
        legend.append({"id": 65000, "name": "lesion", "label": AI_LESION_NAME, "color": [0, 188, 255]})
    volume = sitk.GetImageFromArray(labels)
    volume.CopyInformation(image)
    sitk.WriteImage(volume, str(folder / "organ_labels.nii.gz"), True)
    emit(96, "Calcul des unités Hounsfield…")
    payload = {
        "cancer": cancer, "organ_task": ORGAN_TASK, "organ_mode": "full", "device": "kaggle" if remote else "cpu",
        "tumor_task": tumor_task, "tumor_note": tumor_note, "dice": dice, "legend": legend,
        "organs": hu_rows(sitk.GetArrayFromImage(image), organ_labels, names, voxel_mm3),
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    (folder / "organs.json").write_text(text, encoding="utf-8")
    (stored / "hu.json").write_text(text, encoding="utf-8")
    detail = f"{len(present)} organes colorés. {tumor_note}"
    return {"detail": detail, "seeded": seeded, "dice": dice}


AI_LESION_NAME = "AI lesion detection"
AI_CYAN = [0, 188, 255]
_ai_column_sync: dict[str, tuple[int, int]] = {}
_ai_column_lock = threading.Lock()


def _ai_nodule(label):
    from app.services.nodules import new_nodule
    nodule = new_nodule(label)
    nodule["name"] = AI_LESION_NAME
    nodule["color"] = list(AI_CYAN)
    nodule["origin"] = "ai"
    return nodule


def _paint_ai_lesion(db, head, image, detected) -> str:
    """Paint the shared detection onto empty voxels. Another lesion is left in place."""
    from app.lung_api import current_mask, nodules_for, save_revision
    from app.services.nodules import MAX_NODULE_LABEL

    mask = current_mask(head, image)
    detected = np.asarray(detected) > 0
    if mask.shape != detected.shape or not int(detected.sum()):
        return "skipped"
    created = False
    if head.revision_id:
        nodules = nodules_for(db, head)
        existing = next((item for item in nodules if item.get("name") == AI_LESION_NAME or item.get("origin") == "ai"), None)
        if existing:
            label = int(existing["label"])
            existing["origin"] = "ai"
            existing["name"] = AI_LESION_NAME
            existing["color"] = list(AI_CYAN)
        else:
            from app.models import AnnotationRevision
            revision = db.get(AnnotationRevision, head.revision_id)
            used = [int(item["label"]) for item in nodules]
            if revision is not None:
                used.append(int((revision.details or {}).get("max_nodule_label") or 0))
            label = max(used, default=0) + 1
            if label > MAX_NODULE_LABEL:
                return "skipped"
            nodules = [*nodules, _ai_nodule(label)]
            created = True
    else:
        label = 1
        nodules = [_ai_nodule(label)]
        created = True
    paintable = detected & ((mask == 0) | (mask == label))
    current = mask == label
    if not created and np.array_equal(current, paintable):
        return "unchanged" if np.array_equal(current, detected) else "partial"
    if not int(paintable.sum()):
        return "covered"
    mask[mask == label] = 0
    paintable = detected & (mask == 0)
    if not int(paintable.sum()):
        return "covered"
    mask[paintable] = np.uint8(label)
    save_revision(db, head, image, mask, "ai-lesion",
                  {"source": AI_LESION_NAME, "nodule_label": label}, nodules, changed_nodule=label)
    if np.array_equal(paintable, detected):
        return "added" if created else "updated"
    return "partial"


def _record_ai_lesion(study_id: str, lesion_mask) -> str:
    """Add the detected lesion to the annotation list without replacing another lesion."""
    from fastapi import HTTPException
    from app.db import SessionLocal
    from app.lung_api import check_editable, image_for
    from app.models import AnnotationHead
    from app.oncometra import user_payload
    from app.oncometra_models import WorkspaceAssignment, WorkspaceUser

    with SessionLocal() as db:
        head = db.get(AnnotationHead, study_id)
        assignment = db.get(WorkspaceAssignment, study_id)
        user = db.get(WorkspaceUser, assignment.user_id) if assignment else None
        if head is None or user is None:
            return "skipped"
        try:
            check_editable(db, head)
            image = image_for(str(study_id))
        except HTTPException:
            return "skipped"
        db.info["annotation_actor"] = user_payload(user)
        try:
            return _paint_ai_lesion(db, head, image, np.asarray(lesion_mask) > 0)
        except HTTPException:
            return "skipped"


def ensure_shared_ai_lesion(db, study_id: str) -> None:
    """Fill this assignment from the exam's organ mask so every role sees the same AI lesion."""
    from fastapi import HTTPException
    from app.lung_api import check_editable, image_for
    from app.models import AnnotationHead
    from app.oncometra import image_directory
    from app.oncometra_models import WorkspaceAssignment, WorkspaceCase

    assignment = db.get(WorkspaceAssignment, study_id)
    case = db.get(WorkspaceCase, assignment.case_id) if assignment else None
    if case is None:
        return
    folder = image_directory(case)
    labels_path = folder / "organ_labels.nii.gz"
    table = load_organ_table(folder)
    if table is None or not labels_path.is_file():
        return
    if not any(int(item.get("id", 0)) == 65000 for item in table.get("legend") or []):
        return
    stamp = labels_path.stat()
    token = (stamp.st_mtime_ns, stamp.st_size)
    with _ai_column_lock:
        if _ai_column_sync.get(study_id) == token:
            return
    head = db.get(AnnotationHead, study_id)
    if head is None:
        return
    if head.revision_id:
        from app.lung_api import nodules_for
        nodules = nodules_for(db, head)
        present = next((item for item in nodules if item.get("origin") == "ai" or item.get("name") == AI_LESION_NAME), None)
        if present and int(present.get("voxel_count") or 0) > 0:
            with _ai_column_lock:
                _ai_column_sync[study_id] = token
            return
    try:
        check_editable(db, head)
        image = image_for(study_id)
    except HTTPException:
        return
    detected = sitk.GetArrayFromImage(sitk.ReadImage(str(labels_path))) == np.uint16(65000)
    if detected.shape != tuple(reversed(image.GetSize())) or not int(detected.sum()):
        return
    try:
        outcome = _paint_ai_lesion(db, head, image, detected)
    except HTTPException:
        db.rollback()
        return
    if outcome in {"added", "updated", "unchanged", "partial", "covered"}:
        with _ai_column_lock:
            _ai_column_sync[study_id] = token
    if outcome in {"added", "updated"}:
        db.refresh(head)


_DICE_NOTE = re.compile(r"\s*Score Dice[^.]+\.")


def _with_ai_color(legend: list) -> list:
    shown = []
    for item in legend:
        if int(item.get("id", 0)) == 65000:
            item = {**item, "color": AI_CYAN}
        shown.append(item)
    return shown


def _note_for_display(note: str, dice: float | None) -> str:
    text = note or ""
    if dice is None:
        text = _DICE_NOTE.sub("", text).strip()
    return text


def organ_overlay(case_dir: Path, *, seg_reference: bool = False) -> dict | None:
    table = load_organ_table(case_dir)
    labels = case_dir / "organ_labels.nii.gz"
    if not table or not labels.is_file() or not table.get("legend"):
        return None
    detected = any(int(item.get("id", 0)) == 65000 for item in table["legend"])
    dice = _dice_against_reference(case_dir) if detected and seg_reference else None
    return {
        "legend": _with_ai_color(table["legend"]), "encoding": "uint16-le",
        "tumor_note": _note_for_display(table.get("tumor_note") or "", dice),
        "ai_detected": detected, "dice": dice,
    }


def _dice_against_reference(case_dir: Path) -> float | None:
    labels_path = case_dir / "organ_labels.nii.gz"
    reference_path = case_dir / "reference.nii.gz"
    if not labels_path.is_file() or not reference_path.is_file():
        return None
    labels = sitk.ReadImage(str(labels_path))
    truth = sitk.GetArrayFromImage(on_reference_grid(labels, sitk.ReadImage(str(reference_path)))) > 0
    predicted = sitk.GetArrayFromImage(labels) == 65000
    return dice_score(predicted, truth)
