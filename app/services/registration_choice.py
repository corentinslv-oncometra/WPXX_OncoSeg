"""Pick, for each organ that contains a lesion, the warp that overlaps it best.

Suivre runs the affine-and-demons pipeline and uniGradICON on that organ alone.
Higher Dice wins. The same Dice, at the two decimals stored by the follow-up,
keeps the smaller Hausdorff 95. Equal scores keep the pipeline warp. A lesion
is moved by the warp of the organ that covers it, and numbering is unchanged.
"""

from __future__ import annotations

import logging
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import numpy as np
import SimpleITK as sitk

from app.services.lesion_tracking import (
    Exam, LesionTrackingError, OrganAgreement, SimpleItkAnatomyRegistrar, _cancer_organ_mask, _sitk_image,
    organ_agreement, split_lesions_by_organ,
)
from app.services.storage import DATA_ROOT
from app.services.unigradicon_compare import _safe, register_command, warp_command, write_cancer_mask

logger = logging.getLogger(__name__)

PIPELINE = "pipeline"
UNIGRADICON = "unigradicon"


def _organ_phrase(organ: str) -> str:
    names = {
        "lung": "des poumons", "liver": "du foie", "spleen": "de la rate", "pancreas": "du pancréas",
        "kidney_left": "du rein gauche", "kidney_right": "du rein droit", "stomach": "de l’estomac",
        "colon": "du côlon", "heart": "du cœur", "brain": "du cerveau",
    }
    return names.get(organ, "de l’organe")


def better_registration(candidate: OrganAgreement | None, current: OrganAgreement | None) -> bool:
    """True when the candidate organ overlap should replace the current warp."""
    candidate_dice = _shown_dice(candidate)
    current_dice = _shown_dice(current)
    if candidate_dice is None:
        return False
    if current_dice is None or candidate_dice > current_dice:
        return True
    if candidate_dice < current_dice:
        return False
    candidate_distance = _shown_hd95(candidate)
    current_distance = _shown_hd95(current)
    if candidate_distance is None:
        return False
    if current_distance is None:
        return True
    return candidate_distance < current_distance


class BestOrganRegistrar:
    """Run both registrations and hand the closer organ warp to the numbering."""

    backend_name = "choice"

    def __init__(
        self,
        *,
        work_root: Path | None = None,
        report=None,
        timeout: int | None = None,
        register_exe: Path | None = None,
        warp_exe: Path | None = None,
        weights: Path | None = None,
        affine_iterations: int = 80,
        demons_iterations: int = 25,
    ):
        self.organ = ""
        self.chosen_method = ""
        self.work_root = Path(work_root) if work_root is not None else DATA_ROOT / "unigradicon-followup"
        self._report = report
        self._timeout = 3600 if timeout is None else timeout
        self._register_exe = Path(register_exe) if register_exe is not None else _default_executable("register")
        self._warp_exe = Path(warp_exe) if warp_exe is not None else _default_executable("warp")
        self._weights = Path(weights) if weights is not None else _default_weights()
        self._pipeline = SimpleItkAnatomyRegistrar(
            affine_iterations=affine_iterations, demons_iterations=demons_iterations,
        )
        self._pair: tuple[Exam, Exam] | None = None
        self._transform: Path | None = None

    def warp_labels(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        """Warp each lesion with the organ that contains it. Organs without a lesion stay put."""
        groups = split_lesions_by_organ(labels, moving.organs, self.organ)
        self.agreements = []
        if not groups:
            return self._warp_one(fixed, moving, labels)
        canvas = np.zeros(np.asarray(labels).shape, np.uint16)
        for organ in sorted(groups):
            self.organ = organ
            piece = np.asarray(self._warp_one(fixed, moving, groups[organ]), dtype=np.uint16)
            free = canvas == 0
            canvas[free] = piece[free]
            if self._last_agreement is not None:
                self.agreements.append(self._last_agreement)
        return canvas

    def _warp_one(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        self._last_agreement = None
        if self.organ and self.organ != "organs":
            liver_labels = getattr(self._pipeline, "liver_labels", (5,))
            if _cancer_organ_mask(fixed, self.organ, liver_labels) is None or _cancer_organ_mask(moving, self.organ, liver_labels) is None:
                self.chosen_method = PIPELINE
                self._pair = (fixed, moving)
                self._transform = None
                return np.asarray(labels, dtype=np.uint16)
        self._pipeline.organ = self.organ
        phrase = _organ_phrase(self.organ)
        self._note(f"Recalage {phrase} par la pipeline, {moving.time_id} sur {fixed.time_id}…")
        pipeline_labels = self._pipeline.warp_labels(fixed, moving, labels)
        pipeline_organs = self._pipeline.resample_with_last(fixed, moving, np.asarray(moving.organs))
        pipeline_score = organ_agreement(
            moving.time_id, fixed.time_id, fixed.organs, pipeline_organs, fixed.spacing_mm, self.organ,
        )
        self._pair = (fixed, moving)
        self._transform = None
        self.chosen_method = PIPELINE
        self._chosen_organs = pipeline_organs
        try:
            self._note(f"Recalage {phrase} par uniGradICON, {moving.time_id} sur {fixed.time_id}…")
            icon_labels, icon_organs, transform = self._run_unigradicon(fixed, moving, labels)
            icon_score = organ_agreement(
                moving.time_id, fixed.time_id, fixed.organs, icon_organs, fixed.spacing_mm, self.organ,
            )
        except (LesionTrackingError, OSError, subprocess.TimeoutExpired) as error:
            logger.warning("uniGradICON non retenu pour %s : %s", moving.time_id, error)
            self._note(f"uniGradICON indisponible pour {moving.time_id}. La pipeline est conservée.")
            return self._keep(pipeline_labels, pipeline_score)
        logger.info(
            "Recalage %s : pipeline %s, uniGradICON %s",
            moving.time_id, _score_text(pipeline_score), _score_text(icon_score),
        )
        if better_registration(icon_score, pipeline_score):
            self.chosen_method = UNIGRADICON
            self._chosen_organs = icon_organs
            self._transform = transform
            self._note(f"uniGradICON retenu pour {moving.time_id}.")
            return self._keep(icon_labels, icon_score)
        self._note(f"Pipeline retenue pour {moving.time_id}.")
        return self._keep(pipeline_labels, pipeline_score)

    def _keep(self, labels: np.ndarray, agreement: OrganAgreement | None) -> np.ndarray:
        if agreement is not None and self.chosen_method:
            agreement = replace(agreement, method=self.chosen_method)
        self._last_agreement = agreement
        return labels

    def resample_with_last(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        """Resample another mask with the warp that was kept for this pair."""
        if self._pair != (fixed, moving):
            raise LesionTrackingError("Aucun recalage récent pour ces deux examens.")
        if self.chosen_method != UNIGRADICON:
            return self._pipeline.resample_with_last(fixed, moving, labels)
        if np.array_equal(np.asarray(labels), np.asarray(moving.organs)):
            return self._chosen_organs
        if self._transform is None:
            raise LesionTrackingError("La transformation uniGradICON de cette paire est absente.")
        return _read_labels(self._warp_mask(fixed, moving, labels, self._transform), fixed)

    def _run_unigradicon(self, fixed: Exam, moving: Exam, labels: np.ndarray):
        if not self._register_exe.is_file() or not self._warp_exe.is_file():
            raise OSError("uniGradICON n’est pas installé à côté du projet.")
        folder = self._work_folder(fixed, moving)
        folder.mkdir(parents=True, exist_ok=True)
        fixed_image = folder / "fixed.nii.gz"
        moving_image = folder / "moving.nii.gz"
        fixed_mask = folder / "fixed-organ.nii.gz"
        moving_mask = folder / "moving-organ.nii.gz"
        moving_organs = folder / "moving-organs.nii.gz"
        moving_labels = folder / "moving-labels.nii.gz"
        transform = folder / "transform.hdf5"
        warped_organs = folder / "warped-organs.nii.gz"
        warped_labels = folder / "warped-labels.nii.gz"
        _write(fixed.ct.astype(np.float32, copy=False), fixed, fixed_image)
        _write(moving.ct.astype(np.float32, copy=False), moving, moving_image)
        _write(np.asarray(moving.organs, dtype=np.uint16), moving, moving_organs)
        _write(np.asarray(labels, dtype=np.uint16), moving, moving_labels)
        write_cancer_mask(moving_organs, moving_image, self.organ or "organs", moving_mask)
        write_cancer_mask(_fixed_organs_path(fixed, folder), fixed_image, self.organ or "organs", fixed_mask)
        command = register_command(
            str(self._register_exe), fixed_image, moving_image, fixed_mask, moving_mask, transform, "None",
        )
        if self._weights.is_file():
            command.extend(["--network_weights", str(self._weights)])
        _run(command, self._timeout)
        _run(warp_command(str(self._warp_exe), fixed_image, moving_organs, transform, warped_organs), self._timeout)
        _run(warp_command(str(self._warp_exe), fixed_image, moving_labels, transform, warped_labels), self._timeout)
        return _read_labels(warped_labels, fixed), _read_labels(warped_organs, fixed), transform

    def _work_folder(self, fixed: Exam, moving: Exam) -> Path:
        organ = self.organ or "organs"
        return self.work_root / _safe(f"{fixed.time_id}__{moving.time_id}__{organ}")

    def _warp_mask(self, fixed: Exam, moving: Exam, labels: np.ndarray, transform: Path) -> Path:
        folder = self._work_folder(fixed, moving)
        source = folder / "resample-labels.nii.gz"
        dest = folder / "resample-warped.nii.gz"
        _write(np.asarray(labels, dtype=np.uint16), moving, source)
        _run(warp_command(
            str(self._warp_exe), folder / "fixed.nii.gz", source, transform, dest,
        ), self._timeout)
        return dest

    def _note(self, detail: str) -> None:
        if self._report is None:
            return
        self._report(detail)


def _fixed_organs_path(exam: Exam, folder: Path) -> Path:
    """Write the fixed organ labels so the cancer mask uses the CT grid."""
    dest = folder / "fixed-organs.nii.gz"
    _write(np.asarray(exam.organs, dtype=np.uint16), exam, dest)
    return dest


def _shown_dice(agreement: OrganAgreement | None) -> float | None:
    if agreement is None or agreement.dice is None:
        return None
    return round(float(agreement.dice), 2)


def _shown_hd95(agreement: OrganAgreement | None) -> float | None:
    if agreement is None or agreement.hd95_mm is None:
        return None
    return round(float(agreement.hd95_mm), 1)


def _score_text(agreement: OrganAgreement | None) -> str:
    dice = _shown_dice(agreement)
    distance = _shown_hd95(agreement)
    if dice is None or distance is None:
        return "absent"
    return f"{dice:.2f} / {distance:.1f} mm"


def _write(array: np.ndarray, exam: Exam, dest: Path) -> None:
    image = _sitk_image(array, exam)
    dest.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(image, str(dest), True)


def _read_labels(path: Path, fixed: Exam) -> np.ndarray:
    array = np.rint(sitk.GetArrayFromImage(sitk.ReadImage(str(path)))).astype(np.uint16)
    if array.shape != np.asarray(fixed.ct).shape:
        raise LesionTrackingError("Le masque déformé n’est pas sur la grille de l’examen précédent.")
    return array


def _run(command: list[str], timeout: int) -> None:
    completed = subprocess.run(
        command, check=False, capture_output=True, text=True, timeout=timeout,
        cwd=str(_project_root()),
    )
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"code {completed.returncode}"
        raise OSError(tail)


def _default_executable(kind: str) -> Path:
    env = os.environ.get(f"ONCOMETRA_UNIGRADICON_{kind.upper()}")
    if env:
        return Path(env)
    suffix = ".exe" if os.name == "nt" else ""
    return _project_root() / ".venv-unigradicon" / "Scripts" / f"unigradicon-{kind}{suffix}"


def _default_weights() -> Path:
    env = os.environ.get("ONCOMETRA_UNIGRADICON_WEIGHTS")
    if env:
        return Path(env)
    return _project_root() / "network_weights" / "unigradicon1.0" / "Step_2_final.trch"


def _project_root() -> Path:
    return Path(__file__).resolve().parents[2]
