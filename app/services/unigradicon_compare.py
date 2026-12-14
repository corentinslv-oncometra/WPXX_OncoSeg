"""Compare an organ registration with uniGradICON on the same pair.

The follow-up uses these commands when it chooses between its own warp and
uniGradICON. The standalone script uses them to score a saved tracking file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import SimpleITK as sitk

from app.services.exam_autoseg import mask_matches_image, series_result_dir
from app.services.lesion_followup import chosen_cases, patient_token
from app.services.lesion_tracking import LesionTrackingError, _target_mask, organ_agreement
from app.services.storage import DATA_ROOT


@dataclass(frozen=True)
class SavedPair:
    """One follow-up registration already stored in tracking.json."""

    patient: str
    organ: str
    moving_time: str
    fixed_time: str
    pipeline_dice: float | None
    pipeline_hd95: float | None
    fixed_image: Path | None
    moving_image: Path | None
    fixed_organs: Path | None
    moving_organs: Path | None
    moving_lesions: Path | None = None
    problem: str = ""

    @property
    def ready(self) -> bool:
        return not self.problem and all((
            self.fixed_image, self.moving_image, self.fixed_organs, self.moving_organs,
        ))


def pairs_for_patient(patient: str, cancer: str, cases: list, tracking: dict) -> list[SavedPair]:
    """Alignments in one tracking file, resolved to the series the follow-up kept."""
    index = chosen_cases(cases, cancer)
    rows: list[SavedPair] = []
    for item in tracking.get("alignments") or []:
        if not isinstance(item, dict):
            continue
        moving_time = str(item.get("time_id") or "")
        fixed_time = str(item.get("fixed_time_id") or "")
        if not moving_time or not fixed_time:
            continue
        organ = str(item.get("organ") or "")
        moving = index.get(moving_time)
        fixed = index.get(fixed_time)
        problem = ""
        fixed_paths = _exam_files(fixed) if fixed is not None else None
        moving_paths = _exam_files(moving) if moving is not None else None
        if fixed is None or moving is None:
            problem = "Cette paire n’est plus celle que le suivi choisirait aujourd’hui."
        elif fixed_paths is None or moving_paths is None:
            problem = "L’image ou le masque d’organes manque pour un des deux examens."
        elif not organ:
            problem = "Le suivi n’a pas enregistré l’organe comparé."
        rows.append(SavedPair(
            patient=patient,
            organ=organ,
            moving_time=moving_time,
            fixed_time=fixed_time,
            pipeline_dice=_optional_float(item.get("dice")),
            pipeline_hd95=_optional_float(item.get("hd95_mm")),
            fixed_image=None if fixed_paths is None else fixed_paths[0],
            moving_image=None if moving_paths is None else moving_paths[0],
            fixed_organs=None if fixed_paths is None else fixed_paths[1],
            moving_organs=None if moving_paths is None else moving_paths[1],
            moving_lesions=None if moving_paths is None else moving_paths[2],
            problem=problem,
        ))
    return rows


def register_command(
    executable: str,
    fixed_image: Path,
    moving_image: Path,
    fixed_mask: Path,
    moving_mask: Path,
    transform: Path,
    io_iterations: str,
) -> list[str]:
    """uniGradICON command that registers inside the cancer-organ masks."""
    return [
        executable,
        "--fixed", str(fixed_image),
        "--fixed_modality", "ct",
        "--fixed_mask", str(fixed_mask),
        "--moving", str(moving_image),
        "--moving_modality", "ct",
        "--moving_mask", str(moving_mask),
        "--transform_out", str(transform),
        "--io_iterations", io_iterations,
        "--input_masking",
    ]


def warp_command(
    executable: str,
    fixed_image: Path,
    moving_organs: Path,
    transform: Path,
    warped_organs: Path,
) -> list[str]:
    """Warp the organ label map. Nearest neighbour keeps the label integers."""
    return [
        executable,
        "--fixed", str(fixed_image),
        "--moving", str(moving_organs),
        "--transform", str(transform),
        "--warped_moving_out", str(warped_organs),
        "--nearest_neighbor",
    ]


def write_cancer_mask(organs_path: Path, image_path: Path, organ: str, dest: Path) -> None:
    """Binary mask of the cancer organ, on the CT grid uniGradICON requires."""
    image = sitk.ReadImage(str(image_path))
    organs = sitk.ReadImage(str(organs_path))
    if not mask_matches_image(image, organs):
        raise LesionTrackingError(f"Le masque d’organes n’est pas sur la grille de {image_path.name}.")
    labels = np.rint(sitk.GetArrayFromImage(organs)).astype(np.int32)
    mask = _target_mask(labels, organ)
    if not np.any(mask):
        raise LesionTrackingError(f"L’organe {organ} est absent de {organs_path.parent.name}.")
    written = sitk.GetImageFromArray(mask.astype(np.uint8))
    written.CopyInformation(image)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(written, str(dest), True)


def measure_warp(fixed_organs: Path, warped_organs: Path, organ: str):
    """Dice and Hausdorff 95 of the cancer organ, with the follow-up's own function."""
    fixed = sitk.ReadImage(str(fixed_organs))
    warped = sitk.ReadImage(str(warped_organs))
    if not mask_matches_image(fixed, warped):
        raise LesionTrackingError("Le masque déformé n’est pas sur la grille de l’examen précédent.")
    spacing = tuple(float(value) for value in fixed.GetSpacing())
    fixed_labels = np.rint(sitk.GetArrayFromImage(fixed)).astype(np.int32)
    warped_labels = np.rint(sitk.GetArrayFromImage(warped)).astype(np.int32)
    return organ_agreement("moving", "fixed", fixed_labels, warped_labels, spacing, organ)


def work_dir(patient: str, moving_time: str) -> Path:
    return DATA_ROOT / "unigradicon-compare" / _safe(patient) / _safe(moving_time)


def load_tracking(token: str) -> dict | None:
    path = _tracking_file(token)
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def _tracking_file(token: str) -> Path:
    from app.services.lesion_followup import _tracking_dir
    return _tracking_dir(token) / "tracking.json"


def _exam_files(case) -> tuple[Path, Path, Path] | None:
    image = DATA_ROOT / "workspace" / "cases" / case.id / "image.nii.gz"
    source = case.source or {}
    organs = series_result_dir(str(source.get("series_instance_uid") or case.id)) / "organs.nii.gz"
    if not image.is_file() or not organs.is_file():
        return None
    return image, organs, organs.with_name("lesions.nii.gz")


def _optional_float(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _safe(value: str) -> str:
    cleaned = "".join(character if character.isalnum() or character in "-_" else "_" for character in value)
    return cleaned.strip("_") or "pair"


def patient_name(case) -> str:
    source = case.source or {}
    return str(source.get("local_patient") or case.patient_id)


def group_key(case) -> str:
    return patient_token(case)


def saved_pairs(needles: tuple[str, ...] = ()) -> list[SavedPair]:
    """Follow-up pairs already stored in tracking.json. A needle keeps matching patients."""
    grouped: dict[str, list] = {}
    cancers: dict[str, str] = {}
    for case in _opened_cases():
        grouped.setdefault(group_key(case), []).append(case)
        cancers[group_key(case)] = case.cancer
    rows: list[SavedPair] = []
    for token, cases in grouped.items():
        name = patient_name(cases[0])
        if needles and not any(needle.lower() in name.lower() for needle in needles):
            continue
        tracking = load_tracking(token)
        if not tracking:
            continue
        rows.extend(pairs_for_patient(name, cancers[token], cases, tracking))
    return rows


def _opened_cases() -> list:
    from app.db import SessionLocal
    from app.oncometra_models import WorkspaceCase, WorkspaceProject
    from sqlalchemy import select

    class Opened:
        def __init__(self, case, cancer: str):
            self.id = case.id
            self.project_id = case.project_id
            self.patient_id = case.patient_id
            self.modality = case.modality
            self.created_at = case.created_at
            self.source = dict(case.source or {})
            self.cancer = cancer

    with SessionLocal() as db:
        projects = {project.id: project.cancer_origin or "" for project in db.scalars(select(WorkspaceProject))}
        return [Opened(case, projects.get(case.project_id, "")) for case in db.scalars(select(WorkspaceCase))]
