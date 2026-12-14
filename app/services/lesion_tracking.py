"""Track lesions across time using the cancer organ as a stable coordinate system.

Each exam keeps its own lesion mask. Every component is numbered, whichever organ
it sits in. A follow-up is warped onto the previous exam by aligning the organ
of the cancer, then compared with that exam's lesions. Official ids are reused
when the lesion overlaps the previous mask or sits near its centroid.
"""

from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

import numpy as np
import SimpleITK as sitk
from scipy.ndimage import binary_erosion, label
from scipy.optimize import linear_sum_assignment
from scipy.spatial import cKDTree

from app.services.exam_autoseg import mask_matches_image

logger = logging.getLogger(__name__)

# TotalSegmentator task "total": liver is label 5, the five lung lobes are 10 to 14.
TOTAL_LIVER_LABEL = 5
LUNG_LABELS = (10, 11, 12, 13, 14)
# TotalSegmentator "total" ids. Lung lobes share one registration organ.
_ORGAN_NAME_BY_LABEL = {
    1: "spleen", 2: "kidney_right", 3: "kidney_left", 4: "gallbladder", 5: "liver",
    6: "stomach", 7: "pancreas", 8: "adrenal_gland_right", 9: "adrenal_gland_left",
    15: "esophagus", 16: "trachea", 17: "thyroid_gland", 18: "small_bowel", 19: "duodenum",
    20: "colon", 21: "urinary_bladder", 22: "prostate", 51: "heart", 90: "brain",
}
MIN_VOXELS = 4
DILATION_MM = 3.0
SIGMA_MM = 15.0
MAX_DISTANCE_MM = 25.0
MIN_DICE = 0.1
DICE_WEIGHT = 0.6
DISTANCE_WEIGHT = 0.4
RECIST_RESPONSE = 0.30
RECIST_PROGRESSION = 0.20
NOUVELLE = "nouvelle"
DISPARUE = "disparue"
STABLE = "stable"
REPONSE = "réponse"
PROGRESSION = "progression"
DIVISION = "division"
DIVISEE = "divisée"
FUSION = "fusion"
FUSIONNEE = "fusionnée"
# A daughter must lie mostly inside its parent, each piece must be a real share of that parent,
# and together the pieces must explain the parent. The same three ratios, reversed, define a fusion.
LINEAGE_CONTAINMENT = 0.5
LINEAGE_SHARE = 0.15
LINEAGE_COVER = 0.5
_NEIGHBOR_26 = np.ones((3, 3, 3), dtype=int)


class LesionTrackingError(RuntimeError):
    pass


@dataclass(frozen=True)
class Exam:
    """One timepoint. Arrays are z, y, x. Spacing and origin are x, y, z in millimetres."""

    time_id: str
    ct: np.ndarray
    organs: np.ndarray
    lesions: np.ndarray
    spacing_mm: tuple[float, float, float]
    origin_mm: tuple[float, float, float] = (0.0, 0.0, 0.0)
    direction: tuple[float, ...] = (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0)
    vessels: np.ndarray | None = None
    segments: np.ndarray | None = None


@dataclass(frozen=True)
class LesionView:
    """One lesion on the exam it is being compared with."""

    lesion_id: int
    mask: np.ndarray
    centroid_mm: tuple[float, float, float]
    alternate_mask: np.ndarray | None = None
    alternate_centroid_mm: tuple[float, float, float] | None = None


@dataclass(frozen=True)
class LesionRecord:
    lesion_id: int
    time_id: str
    status: str
    volume_cm3: float | None
    long_axis_3d_mm: float | None
    long_axis_axial_mm: float | None
    hu_mean: float | None
    couinaud: int | None
    axial_index: int | None = None
    z_mm: float | None = None
    registered_z_mm: float | None = None
    parent_ids: tuple[int, ...] = ()
    child_ids: tuple[int, ...] = ()
    event: str | None = None

    def as_dict(self) -> dict:
        return {
            "lesion_id": self.lesion_id,
            "time_id": self.time_id,
            "status": self.status,
            "volume_cm3": _round(self.volume_cm3),
            "long_axis_3d_mm": _round(self.long_axis_3d_mm),
            "long_axis_axial_mm": _round(self.long_axis_axial_mm),
            "hu_mean": _round(self.hu_mean),
            "couinaud": self.couinaud,
            "axial_index": self.axial_index,
            "z_mm": _round(self.z_mm),
            "registered_z_mm": _round(self.registered_z_mm),
            "parent_ids": list(self.parent_ids),
            "child_ids": list(self.child_ids),
            "event": self.event,
        }


@dataclass(frozen=True)
class OrganAgreement:
    """Overlap of one organ after this exam was warped onto the previous one."""

    time_id: str
    fixed_time_id: str
    organ: str
    dice: float | None
    hd95_mm: float | None
    method: str = ""

    def as_dict(self) -> dict:
        payload = {
            "time_id": self.time_id,
            "fixed_time_id": self.fixed_time_id,
            "organ": self.organ,
            "dice": None if self.dice is None else round(float(self.dice), 2),
            "hd95_mm": None if self.hd95_mm is None else round(float(self.hd95_mm), 1),
        }
        if self.method:
            payload["method"] = self.method
        return payload


@dataclass(frozen=True)
class TrackingResult:
    baseline: str
    backend: str
    labels: dict[str, np.ndarray]
    records: list[LesionRecord]
    alignments: list[OrganAgreement]
    settings: dict


class AnatomyRegistrar(Protocol):
    def warp_labels(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        """Resample moving instance labels onto the fixed exam with nearest neighbour."""


@dataclass
class _Tracked:
    lesion_id: int
    baseline_mask: np.ndarray
    latest_mask: np.ndarray
    baseline_axis_mm: float
    closed: bool = False
    mask_time_id: str = ""


def extract_instances(
    lesions: np.ndarray,
    organs: np.ndarray,
    spacing_mm: tuple[float, float, float],
    *,
    liver_labels: tuple[int, ...] = (TOTAL_LIVER_LABEL,),
    min_voxels: int = MIN_VOXELS,
    dilation_mm: float = DILATION_MM,
) -> np.ndarray:
    """Split every lesion into 3D components, whichever organ contains it.

    Voxels that touch by a face, an edge or a corner stay one component.
    A division is therefore invisible until the two parts no longer touch.
    """
    del organs, spacing_mm, liver_labels, dilation_mm
    tumor = np.asarray(lesions) > 0
    labeled, count = label(tumor, structure=_NEIGHBOR_26)
    if count == 0:
        return np.zeros(lesions.shape, dtype=np.uint16)
    counts = np.bincount(labeled.ravel())
    kept = [index for index, voxels in enumerate(counts) if index > 0 and voxels >= min_voxels]
    instances = np.zeros(labeled.shape, dtype=np.uint16)
    for new_id, old_id in enumerate(kept, start=1):
        instances[labeled == old_id] = new_id
    return instances


def assign_lesions(
    references: list[LesionView],
    candidates: list[LesionView],
    *,
    sigma_mm: float = SIGMA_MM,
    max_distance_mm: float = MAX_DISTANCE_MM,
    min_dice: float = MIN_DICE,
) -> list[tuple[int, int]]:
    """One-to-one pairs (reference id, candidate id) that clear the Dice or distance gate."""
    if not references or not candidates or sigma_mm <= 0:
        return []
    cost = np.ones((len(references), len(candidates)), dtype=float)
    for row, reference in enumerate(references):
        for column, candidate in enumerate(candidates):
            score, dice_score, distance = _best_score(reference, candidate, sigma_mm)
            if distance < max_distance_mm or dice_score > min_dice:
                cost[row, column] = 1.0 - score
    rows, columns = linear_sum_assignment(cost)
    pairs = []
    for row, column in zip(rows, columns):
        if cost[row, column] < 1.0:
            pairs.append((references[row].lesion_id, candidates[column].lesion_id))
    return pairs


def track(
    exams: list[Exam],
    *,
    registrar: AnatomyRegistrar | None = None,
    backend: str = "sitk",
    liver_labels: tuple[int, ...] = (TOTAL_LIVER_LABEL,),
    min_voxels: int = MIN_VOXELS,
    dilation_mm: float = DILATION_MM,
    sigma_mm: float = SIGMA_MM,
    max_distance_mm: float = MAX_DISTANCE_MM,
    min_dice: float = MIN_DICE,
    organ: str = "",
    report=None,
) -> TrackingResult:
    """Number lesions on the first exam, then match each later exam to the one before it."""
    if not exams:
        raise LesionTrackingError("Aucun examen à suivre.")
    if len({exam.time_id for exam in exams}) != len(exams):
        raise LesionTrackingError("Deux examens portent le même identifiant de temps.")
    if registrar is None:
        registrar = make_registrar(backend, liver_labels)
    if hasattr(registrar, "organ"):
        registrar.organ = organ
    baseline = exams[0]
    count = len(exams)

    def tell(step: int, detail: str) -> None:
        if report is not None:
            report(min(90, 8 + int(82 * step / count)), detail)

    tell(0, f"Numérotation des lésions du {baseline.time_id}…")
    _validate(baseline)
    local = extract_instances(
        baseline.lesions, baseline.organs, baseline.spacing_mm,
        liver_labels=liver_labels, min_voxels=min_voxels, dilation_mm=dilation_mm,
    )
    official, catalog = _open_catalog(local, baseline)
    labels = {baseline.time_id: official}
    records = [_record(item.lesion_id, baseline, official, NOUVELLE) for item in catalog]
    alignments: list[OrganAgreement] = []
    previous = baseline
    frame_shift = 0.0
    for index, exam in enumerate(exams[1:], start=1):
        tell(index, f"Recalage de l’anatomie du {exam.time_id} sur {previous.time_id}…")
        _validate(exam)
        labels[exam.time_id], born, frame_shift, agreement = _carry(
            exam, previous, catalog, registrar, liver_labels, min_voxels, dilation_mm,
            sigma_mm, max_distance_mm, min_dice, frame_shift, organ,
        )
        records.extend(born)
        alignments.extend(agreement or [])
        previous = exam
    if report is not None:
        report(92, "Écriture du suivi…")
    return TrackingResult(
        baseline=baseline.time_id,
        backend=_backend_name(registrar),
        labels=labels,
        records=records,
        alignments=alignments,
        settings={
            "sigma_mm": sigma_mm,
            "max_distance_mm": max_distance_mm,
            "min_dice": min_dice,
            "dilation_mm": dilation_mm,
            "min_voxels": min_voxels,
            "liver_labels": list(liver_labels),
            "times": [exam.time_id for exam in exams],
        },
    )


def load_exam(folder: Path) -> Exam:
    """Read one time folder. Organs, lesions and the optional extras must share the CT grid."""
    folder = Path(folder)
    for name in ("image.nii.gz", "organs.nii.gz", "lesions.nii.gz"):
        if not (folder / name).is_file():
            raise LesionTrackingError(f"{folder.name} : {name} est absent.")
    ct = sitk.ReadImage(str(folder / "image.nii.gz"))
    organs = _read_mask(folder / "organs.nii.gz", ct)
    lesions = _read_mask(folder / "lesions.nii.gz", ct)
    vessels = _read_mask(folder / "vessels.nii.gz", ct) if (folder / "vessels.nii.gz").is_file() else None
    segments = _read_mask(folder / "segments.nii.gz", ct) if (folder / "segments.nii.gz").is_file() else None
    return Exam(
        time_id=folder.name,
        ct=sitk.GetArrayFromImage(ct).astype(np.float32, copy=False),
        organs=_as_labels(organs),
        lesions=_as_labels(lesions),
        spacing_mm=tuple(float(value) for value in ct.GetSpacing()),
        origin_mm=tuple(float(value) for value in ct.GetOrigin()),
        direction=tuple(float(value) for value in ct.GetDirection()),
        vessels=None if vessels is None else _as_labels(vessels),
        segments=None if segments is None else _as_labels(segments),
    )


def track_folder(patient: Path, out: Path | None = None, **kwargs) -> TrackingResult:
    """Track every time folder that contains image.nii.gz and write masks plus tracking.json."""
    patient = Path(patient)
    if not patient.is_dir():
        raise LesionTrackingError(f"Dossier patient introuvable : {patient}")
    times = sorted(path for path in patient.iterdir() if path.is_dir() and (path / "image.nii.gz").is_file())
    if not times:
        raise LesionTrackingError(f"Aucun temps avec image.nii.gz dans {patient}.")
    exams = [load_exam(path) for path in times]
    result = track(exams, **kwargs)
    write_result(result, exams, Path(out) if out is not None else patient / "tracking")
    return result


def write_result(result: TrackingResult, exams: list[Exam], folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    geometry = {exam.time_id: exam for exam in exams}
    for time_id, labels in result.labels.items():
        image = _sitk_image(np.asarray(labels, dtype=np.uint16), geometry[time_id])
        sitk.WriteImage(image, str(folder / f"{_safe_name(time_id)}.nii.gz"), True)
    payload = {
        "baseline": result.baseline,
        "backend": result.backend,
        **result.settings,
        "lesions": [record.as_dict() for record in result.records],
        "alignments": [item.as_dict() for item in result.alignments],
    }
    (folder / "tracking.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def make_registrar(backend: str, liver_labels: tuple[int, ...] = (TOTAL_LIVER_LABEL,)) -> AnatomyRegistrar:
    if backend == "sitk":
        return SimpleItkAnatomyRegistrar(liver_labels=liver_labels)
    if backend == "ants":
        return AntsAnatomyRegistrar(liver_labels=liver_labels)
    raise LesionTrackingError("Recalage inconnu. Choisis sitk ou ants.")


class SimpleItkAnatomyRegistrar:
    """Affine alignment of every segmented organ, then a demons step inside that anatomy.

    The affine starts at the center of the cancer organ when both exams contain it.
    A missing organ keeps the center of the whole volume.
    """

    def __init__(self, *, liver_labels: tuple[int, ...] = (TOTAL_LIVER_LABEL,), affine_iterations: int = 80, demons_iterations: int = 25):
        self.liver_labels = liver_labels
        self.affine_iterations = affine_iterations
        self.demons_iterations = demons_iterations
        self.organ = ""

    def warp_labels(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        fixed_anatomy = _anatomy_image(fixed, self.liver_labels, self.organ)
        moving_anatomy = _anatomy_image(moving, self.liver_labels, self.organ)
        initial = _initial_affine(fixed_anatomy, moving_anatomy, fixed, moving, self.organ, self.liver_labels)
        affine = _optimize_affine(fixed_anatomy, moving_anatomy, initial, self.affine_iterations)
        anatomy = _sitk_image(_registration_mask(fixed, self.organ, self.liver_labels).astype(np.uint8), fixed)
        transform = _add_demons(fixed_anatomy, moving_anatomy, affine, self.demons_iterations, anatomy)
        self._last = (fixed, moving, fixed_anatomy, transform)
        return _resample_nearest(fixed, moving, labels, fixed_anatomy, transform)

    def resample_with_last(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        """Resample another mask with the transform just computed for this pair."""
        saved = getattr(self, "_last", None)
        if saved is None or saved[0] is not fixed or saved[1] is not moving:
            raise LesionTrackingError("Aucun recalage récent pour ces deux examens.")
        return _resample_nearest(fixed, moving, labels, saved[2], saved[3])


class AntsAnatomyRegistrar:
    """Same organ registration through ANTsPy SyN, used when antspyx is installed."""

    def __init__(self, *, liver_labels: tuple[int, ...] = (TOTAL_LIVER_LABEL,)):
        self.liver_labels = liver_labels
        self.organ = ""

    def warp_labels(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        try:
            import ants
        except ImportError as error:
            raise LesionTrackingError(
                "antspyx n’est pas installé. Installe-le avec pip install antspyx, ou laisse le recalage SimpleITK."
            ) from error
        placed = _place_on_organ(moving, fixed, self.organ, self.liver_labels)
        fixed_anatomy = _ants_image(ants, _anatomy_array(fixed, self.liver_labels, self.organ), fixed)
        moving_anatomy = _ants_image(ants, _anatomy_array(moving, self.liver_labels, self.organ), placed)
        anatomy = _ants_image(ants, _registration_mask(fixed, self.organ, self.liver_labels).astype(np.uint8), fixed)
        registration = ants.registration(fixed_anatomy, moving_anatomy, type_of_transform="SyNRA", mask=anatomy, verbose=False)
        self._last = (fixed, moving, ants, fixed_anatomy, registration["fwdtransforms"], placed.origin_mm)
        return _resample_ants(saved=self._last, labels=labels)

    def resample_with_last(self, fixed: Exam, moving: Exam, labels: np.ndarray) -> np.ndarray:
        """Resample another mask with the transform just computed for this pair."""
        saved = getattr(self, "_last", None)
        if saved is None or saved[0] is not fixed or saved[1] is not moving:
            raise LesionTrackingError("Aucun recalage récent pour ces deux examens.")
        return _resample_ants(saved=saved, labels=labels)


def _apply_lineage(exam, fixed, catalog, local, warped, official, references, candidates, frame_shift):
    """A split keeps the parent's number on every part. A fusion still receives a new number."""
    next_id = 1 + max((item.lesion_id for item in catalog), default=0)
    records = []
    claimed_references: set[int] = set()
    claimed_candidates: set[int] = set()
    for parent_id, daughter_ids in _splits(references, candidates):
        parent = _find(catalog, parent_id)
        union = np.zeros(warped.shape, dtype=bool)
        for local_id in daughter_ids:
            official[local == local_id] = parent_id
            union |= warped == local_id
        _remember(parent, exam, official == parent_id)
        records.append(_record(
            parent_id, exam, official, DIVISION,
            registered_z_mm=_registered_z(union, fixed, frame_shift), event=DIVISION,
        ))
        claimed_references.add(parent_id)
        claimed_candidates.update(daughter_ids)
    for child_local, parent_ids in _fusions(references, candidates, claimed_references, claimed_candidates):
        child_ids = (next_id,)
        official[local == child_local] = next_id
        _birth(catalog, exam, local, child_local, next_id)
        records.append(_record(
            next_id, exam, local, FUSION, registered_z_mm=_registered_z(warped == child_local, fixed, frame_shift),
            parent_ids=tuple(parent_ids), event=FUSION, measured_id=child_local,
        ))
        for parent_id in parent_ids:
            parent = _find(catalog, parent_id)
            parent.closed = True
            parent.latest_mask = np.zeros(parent.latest_mask.shape, dtype=bool)
            records.append(LesionRecord(
                parent_id, exam.time_id, FUSIONNEE, 0.0, None, None, None, None,
                child_ids=child_ids, event=FUSION,
            ))
            claimed_references.add(parent_id)
        claimed_candidates.add(child_local)
        next_id += 1
    return records, claimed_references, claimed_candidates, next_id


def _birth(catalog, exam, local, local_id, official_id):
    native = local == local_id
    catalog.append(_Tracked(
        official_id, native, native, _axis(local, local_id, exam), mask_time_id=exam.time_id,
    ))


def _remember(item: _Tracked, exam: Exam, native: np.ndarray) -> None:
    """Keep the lesion as it is on this exam, so the next date can be compared with it."""
    item.latest_mask = native
    item.mask_time_id = exam.time_id


def _splits(references, candidates) -> list[tuple[int, list[int]]]:
    """One parent owns several candidates when each lies inside it and together they explain it."""
    groups: dict[int, list[tuple[int, int]]] = {}
    for candidate in candidates:
        owner, intersection = _best_owner(candidate, references)
        if owner is None:
            continue
        groups.setdefault(owner, []).append((candidate.lesion_id, intersection))
    splits = []
    for parent_id, daughters in groups.items():
        if len(daughters) < 2:
            continue
        parent = next(item for item in references if item.lesion_id == parent_id)
        parent_size = int(np.count_nonzero(parent.mask))
        if parent_size == 0:
            continue
        if sum(intersection for _local_id, intersection in daughters) / parent_size < LINEAGE_COVER:
            continue
        splits.append((parent_id, [local_id for local_id, _intersection in daughters]))
    return splits


def _fusions(references, candidates, claimed_references, claimed_candidates) -> list[tuple[int, tuple[int, ...]]]:
    """One candidate absorbs several parents when it explains each of them."""
    found = []
    taken_parents = set(claimed_references)
    for candidate in candidates:
        if candidate.lesion_id in claimed_candidates:
            continue
        candidate_size = int(np.count_nonzero(candidate.mask))
        if candidate_size == 0:
            continue
        parents = []
        union = np.zeros(candidate.mask.shape, dtype=bool)
        for reference in references:
            if reference.lesion_id in taken_parents:
                continue
            reference_size = int(np.count_nonzero(reference.mask))
            intersection = int(np.count_nonzero(reference.mask & candidate.mask))
            if reference_size == 0 or intersection == 0:
                continue
            if intersection / reference_size < LINEAGE_CONTAINMENT:
                continue
            if intersection / candidate_size < LINEAGE_SHARE:
                continue
            parents.append(reference.lesion_id)
            union |= reference.mask
        if len(parents) < 2:
            continue
        if int(np.count_nonzero(candidate.mask & union)) / candidate_size < LINEAGE_COVER:
            continue
        taken_parents.update(parents)
        found.append((candidate.lesion_id, tuple(parents)))
    return found


def _best_owner(candidate, references) -> tuple[int | None, int]:
    candidate_size = int(np.count_nonzero(candidate.mask))
    if candidate_size == 0:
        return None, 0
    owner = None
    best_ratio = 0.0
    best_intersection = 0
    for reference in references:
        reference_size = int(np.count_nonzero(reference.mask))
        intersection = int(np.count_nonzero(reference.mask & candidate.mask))
        if reference_size == 0 or intersection == 0:
            continue
        containment = intersection / candidate_size
        share = intersection / reference_size
        if containment < LINEAGE_CONTAINMENT or share < LINEAGE_SHARE:
            continue
        if containment > best_ratio:
            owner = reference.lesion_id
            best_ratio = containment
            best_intersection = intersection
    return owner, best_intersection


def _resample_nearest(fixed: Exam, moving: Exam, labels: np.ndarray, reference, transform) -> np.ndarray:
    moving_labels = _sitk_image(np.asarray(labels, dtype=np.uint16), moving)
    warped = sitk.Resample(moving_labels, reference, transform, sitk.sitkNearestNeighbor, 0, sitk.sitkUInt16)
    array = np.rint(sitk.GetArrayFromImage(warped)).astype(np.uint16)
    if array.shape != fixed.ct.shape:
        raise LesionTrackingError("Le masque recalé n’est pas sur la grille de référence.")
    return array


def _resample_ants(saved, labels: np.ndarray) -> np.ndarray:
    _fixed, _moving, ants, reference, transforms, origin = saved
    moving_labels = _ants_image(
        ants, np.transpose(np.asarray(labels), (2, 1, 0)).astype(np.float32), _moving, origin=origin,
    )
    warped = ants.apply_transforms(reference, moving_labels, transforms, interpolator="nearestNeighbor")
    return np.rint(np.transpose(warped.numpy(), (2, 1, 0))).astype(np.uint16)


def _carry(exam, fixed, catalog, registrar, liver_labels, min_voxels, dilation_mm, sigma_mm, max_distance_mm, min_dice, frame_shift, organ):
    local = extract_instances(
        exam.lesions, exam.organs, exam.spacing_mm,
        liver_labels=liver_labels, min_voxels=min_voxels, dilation_mm=dilation_mm,
    )
    official = np.zeros(local.shape, dtype=np.uint16)
    local_ids = _positive_ids(local)
    if not local_ids:
        born = _missing_records(exam.time_id, catalog, set())
        return official, born, _frame_shift(born, frame_shift), []
    try:
        warped = registrar.warp_labels(fixed, exam, local)
    except LesionTrackingError:
        raise
    except Exception as error:
        raise LesionTrackingError(f"{exam.time_id} : le recalage a échoué ({error}).") from error
    candidates = _views(warped, _positive_ids(warped), fixed)
    references = [
        _catalog_view(item, fixed)
        for item in catalog
        if not item.closed and item.mask_time_id == fixed.time_id and np.any(item.latest_mask)
    ]
    records, claimed_references, claimed_candidates, next_id = _apply_lineage(
        exam, fixed, catalog, local, warped, official, references, candidates, frame_shift,
    )
    references = [item for item in references if item.lesion_id not in claimed_references]
    candidates = [item for item in candidates if item.lesion_id not in claimed_candidates]
    local_to_official = {
        local_id: official_id
        for official_id, local_id in assign_lesions(
            references, candidates, sigma_mm=sigma_mm, max_distance_mm=max_distance_mm, min_dice=min_dice,
        )
    }
    used: set[int] = set(claimed_references)
    for local_id, official_id in local_to_official.items():
        official[local == local_id] = official_id
        item = _find(catalog, official_id)
        _remember(item, exam, local == local_id)
        records.append(_record(
            official_id, exam, official,
            _lesion_status(_axis(official, official_id, exam), item.baseline_axis_mm),
            registered_z_mm=_registered_z(warped == local_id, fixed, frame_shift),
        ))
        used.add(official_id)
    fresh = [local_id for local_id in local_ids if local_id not in local_to_official and local_id not in claimed_candidates]
    fresh.sort(key=lambda local_id: _rank_key(local, local_id, exam))
    for local_id in fresh:
        official[local == local_id] = next_id
        native = local == local_id
        axis = _axis(official, next_id, exam)
        catalog.append(_Tracked(next_id, native, native, axis, mask_time_id=exam.time_id))
        records.append(_record(
            next_id, exam, official, NOUVELLE,
            registered_z_mm=_registered_z(warped == local_id, fixed, frame_shift),
        ))
        used.add(next_id)
        next_id += 1
    records.extend(_missing_records(exam.time_id, catalog, used))
    records.sort(key=lambda record: record.lesion_id)
    return official, records, _frame_shift(records, frame_shift), _agreement_after_warp(exam, fixed, registrar, organ)


def _open_catalog(local: np.ndarray, exam: Exam) -> tuple[np.ndarray, list[_Tracked]]:
    ranked = sorted(_positive_ids(local), key=lambda local_id: _rank_key(local, local_id, exam))
    official = np.zeros(local.shape, dtype=np.uint16)
    catalog = []
    for official_id, local_id in enumerate(ranked, start=1):
        official[local == local_id] = official_id
        mask = official == official_id
        catalog.append(_Tracked(
            official_id, mask, mask, _axis(official, official_id, exam), mask_time_id=exam.time_id,
        ))
    return official, catalog


def _catalog_view(item: _Tracked, exam: Exam) -> LesionView:
    latest = item.latest_mask.astype(bool, copy=False)
    centroid = _centroid_mm(latest, exam) if latest.any() else (0.0, 0.0, 0.0)
    return LesionView(item.lesion_id, latest, centroid)


def _views(labels: np.ndarray, ids: list[int], exam: Exam) -> list[LesionView]:
    views = []
    for lesion_id in ids:
        mask = labels == lesion_id
        if mask.any():
            views.append(LesionView(lesion_id, mask, _centroid_mm(mask, exam)))
    return views


def _record(
    lesion_id: int, exam: Exam, labels: np.ndarray, status: str,
    registered_z_mm: float | None = None, parent_ids: tuple[int, ...] = (), event: str | None = None,
    measured_id: int | None = None,
) -> LesionRecord:
    selected = labels == (lesion_id if measured_id is None else measured_id)
    count = int(np.count_nonzero(selected))
    if count == 0:
        return LesionRecord(
            lesion_id, exam.time_id, status, 0.0, None, None, None, None,
            parent_ids=tuple(parent_ids), event=event,
        )
    voxel_mm3 = float(exam.spacing_mm[0] * exam.spacing_mm[1] * exam.spacing_mm[2])
    zyx = np.argwhere(selected)
    points = _index_mm(zyx, exam.spacing_mm)
    axial = int(np.rint(float(zyx[:, 0].mean())))
    z_mm = _centroid_mm(selected, exam)[2]
    return LesionRecord(
        lesion_id, exam.time_id, status, count * voxel_mm3 / 1000.0,
        _extent_mm(points), _axial_extent_mm(zyx, exam.spacing_mm),
        float(exam.ct[selected].astype(np.float64).mean()), _couinaud(exam.segments, selected),
        axial, z_mm, z_mm if registered_z_mm is None else float(registered_z_mm),
        parent_ids=tuple(parent_ids), event=event,
    )


def _registered_z(mask: np.ndarray, exam: Exam, frame_shift: float) -> float | None:
    if not np.any(mask):
        return None
    return _centroid_mm(mask, exam)[2] + frame_shift


def _frame_shift(records: list[LesionRecord], previous: float) -> float:
    """Shift that puts this exam's native Z into the first exam's frame, for the viewer."""
    deltas = [
        float(record.registered_z_mm) - float(record.z_mm)
        for record in records
        if record.registered_z_mm is not None and record.z_mm is not None
    ]
    if not deltas:
        return previous
    return float(np.median(deltas))


def _missing_records(time_id: str, catalog: list[_Tracked], used: set[int]) -> list[LesionRecord]:
    return [
        LesionRecord(item.lesion_id, time_id, DISPARUE, 0.0, None, None, None, None)
        for item in catalog if not item.closed and item.lesion_id not in used
    ]


def _best_score(reference: LesionView, candidate: LesionView, sigma_mm: float) -> tuple[float, float, float]:
    observations = [(reference.mask, reference.centroid_mm)]
    if reference.alternate_mask is not None and reference.alternate_centroid_mm is not None:
        observations.append((reference.alternate_mask, reference.alternate_centroid_mm))
    best = (0.0, 0.0, math.inf)
    for mask, centroid in observations:
        if not np.any(mask):
            continue
        overlap = dice(candidate.mask, mask)
        distance = float(np.linalg.norm(np.subtract(candidate.centroid_mm, centroid)))
        score = DICE_WEIGHT * overlap + DISTANCE_WEIGHT * math.exp(-distance / sigma_mm)
        if score > best[0]:
            best = (score, overlap, distance)
    return best


def organ_agreement(
    time_id: str,
    fixed_time_id: str,
    fixed_organs: np.ndarray,
    warped_organs: np.ndarray,
    spacing_mm: tuple[float, float, float],
    organ: str,
) -> OrganAgreement | None:
    """Dice and Hausdorff 95 of the cancer's organ after the warp. None when both masks are empty."""
    kind = organ or "organs"
    fixed_mask = _target_mask(fixed_organs, kind)
    moving_mask = _target_mask(warped_organs, kind)
    if not fixed_mask.any() and not moving_mask.any():
        return None
    distance = hausdorff95_mm(fixed_mask, moving_mask, spacing_mm) if fixed_mask.any() and moving_mask.any() else None
    return OrganAgreement(time_id, fixed_time_id, kind, dice(fixed_mask, moving_mask), distance)


def _agreement_after_warp(exam: Exam, fixed: Exam, registrar, organ: str) -> list[OrganAgreement]:
    stored = getattr(registrar, "agreements", None)
    if stored is not None:
        return [item for item in stored if item is not None]
    resampler = getattr(registrar, "resample_with_last", None)
    if resampler is None:
        return []
    try:
        warped = resampler(fixed, exam, np.asarray(exam.organs))
    except Exception:
        logger.exception("Organ overlap was not measured for %s", exam.time_id)
        return []
    agreement = organ_agreement(exam.time_id, fixed.time_id, fixed.organs, warped, fixed.spacing_mm, organ)
    method = str(getattr(registrar, "chosen_method", "") or "")
    if agreement is not None and method:
        agreement = replace(agreement, method=method)
    return [] if agreement is None else [agreement]


def registration_organ(label_id: int) -> str | None:
    """Organ used to register a lesion voxel. The five lung lobes count as one organ."""
    if int(label_id) in LUNG_LABELS:
        return "lung"
    return _ORGAN_NAME_BY_LABEL.get(int(label_id))


def split_lesions_by_organ(labels: np.ndarray, organs: np.ndarray, fallback: str = "") -> dict[str, np.ndarray]:
    """One label image per organ that contains a lesion. The largest overlap wins a shared lesion."""
    labels = np.asarray(labels)
    organs = np.asarray(organs)
    groups: dict[str, np.ndarray] = {}
    for lesion_id in np.unique(labels):
        if int(lesion_id) <= 0:
            continue
        lesion = labels == lesion_id
        organ = _organ_covering(lesion, organs, fallback)
        part = groups.get(organ)
        if part is None:
            part = np.zeros(labels.shape, np.uint16)
            groups[organ] = part
        part[lesion] = np.uint16(lesion_id)
    return groups


def _organ_covering(lesion: np.ndarray, organs: np.ndarray, fallback: str) -> str:
    present = np.asarray(organs)[lesion]
    present = present[present > 0]
    if present.size == 0:
        return fallback or "organs"
    counts: dict[str, int] = {}
    for label_id, count in zip(*np.unique(present, return_counts=True)):
        organ = registration_organ(int(label_id))
        if organ is None:
            continue
        counts[organ] = counts.get(organ, 0) + int(count)
    if not counts:
        return fallback or "organs"
    return max(counts, key=counts.get)


def _labels_for_organ(kind: str) -> tuple[int, ...] | None:
    if kind == "lung":
        return LUNG_LABELS
    if kind == "liver":
        return (TOTAL_LIVER_LABEL,)
    found = tuple(label for label, name in _ORGAN_NAME_BY_LABEL.items() if name == kind)
    return found or None


def _target_mask(organs: np.ndarray, kind: str) -> np.ndarray:
    labels = np.asarray(organs)
    chosen = _labels_for_organ(kind)
    if chosen is not None:
        return np.isin(labels, chosen) if kind != "liver" else labels == TOTAL_LIVER_LABEL
    return labels > 0


def hausdorff95_mm(left: np.ndarray, right: np.ndarray, spacing_mm: tuple[float, float, float]) -> float:
    """Largest of the two 95th-percentile surface distances, in millimetres."""
    first = _surface_mm(left, spacing_mm)
    second = _surface_mm(right, spacing_mm)
    if len(first) == 0 or len(second) == 0:
        raise LesionTrackingError("Le Hausdorff 95 demande deux surfaces.")
    forward = cKDTree(second).query(first, k=1)[0]
    backward = cKDTree(first).query(second, k=1)[0]
    return float(max(np.percentile(forward, 95), np.percentile(backward, 95)))


def _surface_mm(mask: np.ndarray, spacing_mm: tuple[float, float, float]) -> np.ndarray:
    binary = np.asarray(mask, dtype=bool)
    if not binary.any():
        return np.zeros((0, 3), np.float64)
    eroded = binary_erosion(binary, structure=np.ones((3, 3, 3), dtype=bool), border_value=0)
    surface = binary & ~eroded
    if not surface.any():
        surface = binary
    zyx = np.argwhere(surface)
    sx, sy, sz = (float(value) for value in spacing_mm)
    return np.column_stack((zyx[:, 2] * sx, zyx[:, 1] * sy, zyx[:, 0] * sz))


def dice(left: np.ndarray, right: np.ndarray) -> float:
    intersection = int(np.count_nonzero(np.asarray(left, dtype=bool) & np.asarray(right, dtype=bool)))
    total = int(np.count_nonzero(left)) + int(np.count_nonzero(right))
    if total == 0:
        return 0.0
    return 2.0 * intersection / total


def _lesion_status(current_axis_mm: float, baseline_axis_mm: float) -> str:
    if baseline_axis_mm <= 0:
        return STABLE
    ratio = current_axis_mm / baseline_axis_mm
    if ratio <= 1.0 - RECIST_RESPONSE:
        return REPONSE
    if ratio >= 1.0 + RECIST_PROGRESSION:
        return PROGRESSION
    return STABLE


def _organ_mask(organs: np.ndarray) -> np.ndarray:
    return np.asarray(organs) > 0


def _registration_mask(exam: Exam, organ: str, liver_labels: tuple[int, ...]) -> np.ndarray:
    """The cancer organ when this follow-up names one. Otherwise every segmented organ."""
    focused = _cancer_organ_mask(exam, organ, liver_labels)
    if focused is not None:
        return focused
    return _organ_mask(exam.organs)


def _anatomy_array(exam: Exam, liver_labels: tuple[int, ...], organ: str = "") -> np.ndarray:
    mask = _registration_mask(exam, organ, liver_labels)
    if not mask.any():
        raise LesionTrackingError(f"{exam.time_id} : aucun organe segmenté. Le recalage a besoin d’un masque d’organes.")
    volume = mask.astype(np.float32)
    if exam.vessels is not None:
        vessels = np.asarray(exam.vessels) > 0
        volume[vessels & mask] = 2.0
    return volume


def _anatomy_image(exam: Exam, liver_labels: tuple[int, ...], organ: str = ""):
    return _sitk_image(_anatomy_array(exam, liver_labels, organ), exam)


def _cancer_organ_mask(exam: Exam, organ: str, liver_labels: tuple[int, ...]) -> np.ndarray | None:
    """The cancer organ, or nothing when this exam does not show it."""
    labels = np.asarray(exam.organs)
    if organ == "lung":
        mask = np.isin(labels, LUNG_LABELS)
    elif organ == "liver":
        mask = np.isin(labels, liver_labels)
    else:
        chosen = _labels_for_organ(organ)
        if chosen is None:
            return None
        mask = np.isin(labels, chosen)
    if not np.any(mask):
        return None
    return mask


def _initial_affine(fixed_anatomy, moving_anatomy, fixed: Exam, moving: Exam, organ: str, liver_labels: tuple[int, ...]):
    """Start the affine at the cancer organ. A missing organ keeps the volume center."""
    fixed_mask = _cancer_organ_mask(fixed, organ, liver_labels)
    moving_mask = _cancer_organ_mask(moving, organ, liver_labels)
    if fixed_mask is not None and moving_mask is not None:
        return sitk.CenteredTransformInitializer(
            _sitk_image(fixed_mask.astype(np.uint8), fixed),
            _sitk_image(moving_mask.astype(np.uint8), moving),
            sitk.AffineTransform(3),
            sitk.CenteredTransformInitializerFilter.MOMENTS,
        )
    return sitk.CenteredTransformInitializer(
        fixed_anatomy, moving_anatomy, sitk.AffineTransform(3), sitk.CenteredTransformInitializerFilter.GEOMETRY,
    )


def _place_on_organ(moving: Exam, fixed: Exam, organ: str, liver_labels: tuple[int, ...]) -> Exam:
    """Shift the moving volume so its cancer organ sits on the fixed one."""
    fixed_mask = _cancer_organ_mask(fixed, organ, liver_labels)
    moving_mask = _cancer_organ_mask(moving, organ, liver_labels)
    if fixed_mask is None or moving_mask is None:
        return moving
    delta = np.asarray(_centroid_mm(fixed_mask, fixed)) - np.asarray(_centroid_mm(moving_mask, moving))
    origin = tuple(float(value) for value in np.asarray(moving.origin_mm) + delta)
    return replace(moving, origin_mm=origin)


def _optimize_affine(fixed, moving, initial, iterations: int):
    method = sitk.ImageRegistrationMethod()
    method.SetMetricAsMeanSquares()
    method.SetMetricFixedMask(sitk.Cast(fixed > 0.5, sitk.sitkUInt8))
    if fixed.GetNumberOfPixels() > 200_000:
        method.SetMetricSamplingStrategy(method.RANDOM)
        method.SetMetricSamplingPercentage(0.2)
    else:
        method.SetMetricSamplingStrategy(method.NONE)
    method.SetInterpolator(sitk.sitkLinear)
    method.SetOptimizerAsRegularStepGradientDescent(1.0, 1e-4, iterations, 1e-6)
    method.SetOptimizerScalesFromPhysicalShift()
    method.SetInitialTransform(initial, inPlace=False)
    method.SetShrinkFactorsPerLevel([2, 1])
    method.SetSmoothingSigmasPerLevel([1, 0])
    method.SmoothingSigmasAreSpecifiedInPhysicalUnitsOn()
    return method.Execute(fixed, moving)


def _add_demons(fixed_anatomy, moving_anatomy, affine, iterations: int, anatomy_image):
    if iterations <= 0:
        return affine
    try:
        aligned = sitk.Resample(moving_anatomy, fixed_anatomy, affine, sitk.sitkLinear, 0.0, sitk.sitkFloat32)
        anatomy = sitk.Cast(anatomy_image > 0, sitk.sitkFloat32)
        demons = sitk.FastSymmetricForcesDemonsRegistrationFilter()
        demons.SetNumberOfIterations(iterations)
        demons.SetStandardDeviations(1.0)
        field = demons.Execute(sitk.Cast(fixed_anatomy, sitk.sitkFloat32) * anatomy, aligned * anatomy)
        composite = sitk.CompositeTransform(3)
        composite.AddTransform(affine)
        composite.AddTransform(sitk.DisplacementFieldTransform(field))
        return composite
    except RuntimeError:
        logger.warning("Recalage déformable impossible, conservation de l’affine.")
        return affine


def _ants_image(ants, array: np.ndarray, exam: Exam, origin: tuple[float, float, float] | None = None):
    # from_numpy treats axis 0 as x, while these volumes are stored z, y, x.
    image = ants.from_numpy(
        np.transpose(array, (2, 1, 0)),
        origin=tuple(float(value) for value in (exam.origin_mm if origin is None else origin)),
        spacing=tuple(float(value) for value in exam.spacing_mm),
    )
    image.set_direction(np.asarray(exam.direction, dtype=float).reshape(3, 3))
    return image


def _sitk_image(array: np.ndarray, exam: Exam):
    image = sitk.GetImageFromArray(array)
    image.SetSpacing(tuple(float(value) for value in exam.spacing_mm))
    image.SetOrigin(tuple(float(value) for value in exam.origin_mm))
    image.SetDirection(tuple(float(value) for value in exam.direction))
    return image


def _read_mask(path: Path, ct):
    image = sitk.ReadImage(str(path))
    if not mask_matches_image(ct, image):
        raise LesionTrackingError(f"{path.parent.name} : {path.name} n’est pas sur la grille du CT.")
    return image


def _as_labels(image) -> np.ndarray:
    return np.rint(sitk.GetArrayFromImage(image)).astype(np.int32)


def _validate(exam: Exam) -> None:
    shapes = [exam.ct.shape, exam.organs.shape, exam.lesions.shape]
    if exam.vessels is not None:
        shapes.append(exam.vessels.shape)
    if exam.segments is not None:
        shapes.append(exam.segments.shape)
    if len({shape for shape in shapes}) != 1:
        raise LesionTrackingError(f"{exam.time_id} : le CT et les masques n’ont pas la même taille.")
    if len(exam.spacing_mm) != 3 or len(exam.origin_mm) != 3 or len(exam.direction) != 9:
        raise LesionTrackingError(f"{exam.time_id} : la géométrie du volume est incomplète.")


def _positive_ids(labels: np.ndarray) -> list[int]:
    return [int(value) for value in np.unique(labels) if int(value) > 0]


def _rank_key(labels: np.ndarray, lesion_id: int, exam: Exam) -> tuple:
    mask = labels == lesion_id
    return (-int(np.count_nonzero(mask)), _centroid_mm(mask, exam))


def _axis(labels: np.ndarray, lesion_id: int, exam: Exam) -> float:
    zyx = np.argwhere(labels == lesion_id)
    return _axial_extent_mm(zyx, exam.spacing_mm)


def _centroid_mm(mask: np.ndarray, exam: Exam) -> tuple[float, float, float]:
    zyx = np.argwhere(mask)
    index_xyz = np.stack([zyx[:, 2], zyx[:, 1], zyx[:, 0]], axis=1).astype(float).mean(axis=0)
    spacing = np.asarray(exam.spacing_mm, dtype=float)
    origin = np.asarray(exam.origin_mm, dtype=float)
    direction = np.asarray(exam.direction, dtype=float).reshape(3, 3)
    point = origin + direction @ (index_xyz * spacing)
    return (float(point[0]), float(point[1]), float(point[2]))


def _index_mm(zyx: np.ndarray, spacing_mm: tuple[float, float, float]) -> np.ndarray:
    return np.stack([zyx[:, 2] * spacing_mm[0], zyx[:, 1] * spacing_mm[1], zyx[:, 0] * spacing_mm[2]], axis=1)


def _extent_mm(points: np.ndarray) -> float:
    if len(points) < 2:
        return 0.0
    centered = points - points.mean(axis=0)
    _, _, singular = np.linalg.svd(centered, full_matrices=False)
    projected = centered @ singular[0]
    return float(projected.max() - projected.min())


def _axial_extent_mm(zyx: np.ndarray, spacing_mm: tuple[float, float, float]) -> float:
    best = 0.0
    for depth in np.unique(zyx[:, 0]):
        slice_points = zyx[zyx[:, 0] == depth]
        plane = np.stack([slice_points[:, 2] * spacing_mm[0], slice_points[:, 1] * spacing_mm[1]], axis=1)
        best = max(best, _extent_mm(plane))
    return best


def _couinaud(segments: np.ndarray | None, selected: np.ndarray) -> int | None:
    if segments is None:
        return None
    values = np.asarray(segments)[selected]
    values = values[values > 0].astype(np.int64, copy=False)
    if values.size == 0:
        return None
    return int(np.bincount(values).argmax())


def _find(catalog: list[_Tracked], lesion_id: int) -> _Tracked:
    for item in catalog:
        if item.lesion_id == lesion_id:
            return item
    raise LesionTrackingError(f"Lésion {lesion_id} absente du catalogue.")


def _backend_name(registrar: AnatomyRegistrar) -> str:
    named = getattr(registrar, "backend_name", "")
    if named:
        return str(named)
    if isinstance(registrar, SimpleItkAnatomyRegistrar):
        return "sitk"
    if isinstance(registrar, AntsAnatomyRegistrar):
        return "ants"
    return "custom"


def _safe_name(time_id: str) -> str:
    cleaned = "".join(character if character.isalnum() or character in "-_." else "_" for character in time_id)
    return cleaned or "time"


def _round(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 3)
