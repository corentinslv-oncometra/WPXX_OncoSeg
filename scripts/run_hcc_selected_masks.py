"""Organ and liver-lesion masks for a short HCC-TACE list, on Kaggle GPUs.

Only the exams named in REQUESTS are sent. They go up together and run one
after another in a single Kaggle GPU session, so the queue is paid once.
A series that stacks several acquisitions on the same slices is split first,
so the mask is not computed on a glued volume. The lesion task is
liver_lesions: this dataset is HCC, and the mask is written as lesions.nii.gz.
"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pydicom
import SimpleITK as sitk

from app.services.exam_autoseg import series_result_dir
from app.services.imaging import read_dicom_series_from_dir

DATASET = Path("data/TCIA_Data/hcc_tace_seg")
VOLUMES = Path("data/kaggle-queue")
# day, series name fragment, exact slice count. Empty day means every study.
REQUESTS = (
    ("HCC_003", "1997-10-31", "PRE LIVER", 27),
    ("HCC_004", "", "", 0),
    ("HCC_008", "", "", 0),
    ("HCC_010", "", "", 0),
    ("HCC_013", "", "", 0),
)


def canonical_patient(token: str) -> str:
    prefix, number = token.upper().replace("-", "_").split("_", 1)
    return f"{prefix}_{int(number):03d}"


def _acquisitions(series: Path) -> list[tuple[str, list[Path]]]:
    groups: dict[str, list[tuple[float, int, Path]]] = {}
    for path in sorted(series.glob("*.dcm")):
        header = pydicom.dcmread(str(path), stop_before_pixels=True, force=True)
        if str(getattr(header, "Modality", "")).upper() != "CT":
            continue
        position = getattr(header, "ImagePositionPatient", None)
        z = float(position[2]) if position is not None else 0.0
        instance = int(getattr(header, "InstanceNumber", 0) or 0)
        key = str(getattr(header, "AcquisitionNumber", "") or "1")
        groups.setdefault(key, []).append((z, instance, path))
    ready = []
    for key, items in groups.items():
        if len(items) < 8:
            continue
        items.sort(key=lambda item: (item[0], item[1]))
        ready.append((key, [path for _, _, path in items]))
    ready.sort(key=lambda item: int(item[0]) if item[0].isdigit() else item[0])
    return ready


def _ranges_overlap(groups: list[tuple[str, list[Path]]]) -> bool:
    spans = []
    for _, files in groups:
        zs = []
        for path in (files[0], files[-1]):
            header = pydicom.dcmread(str(path), stop_before_pixels=True, force=True)
            zs.append(float(header.ImagePositionPatient[2]))
        spans.append((min(zs), max(zs)))
    for index, (low, high) in enumerate(spans):
        for other_low, other_high in spans[index + 1:]:
            if low <= other_high and other_low <= high:
                return True
    return False


def _read_files(files: list[Path]) -> sitk.Image:
    reader = sitk.ImageSeriesReader()
    reader.SetFileNames([str(path) for path in files])
    image = reader.Execute()
    if image.GetDimension() != 3 or image.GetSize()[2] != len(files):
        raise RuntimeError(f"Le volume lu a {image.GetSize()[2]} coupes pour {len(files)} fichiers.")
    return image


def _jobs_for_series(patient_id: str, study: Path, series: Path) -> list[dict]:
    header = pydicom.dcmread(str(next(series.glob("*.dcm"))), stop_before_pixels=True, force=True)
    series_uid = str(header.SeriesInstanceUID)
    groups = _acquisitions(series)
    if not groups:
        raise RuntimeError(f"Aucune acquisition CT exploitable dans {series.name}.")
    split = len(groups) > 1 and _ranges_overlap(groups)
    jobs = []
    if split:
        for key, files in groups:
            jobs.append({
                "patient": patient_id,
                "study": study.name,
                "series": series.name,
                "acquisition": key,
                "slices": len(files),
                "uid": f"{series_uid}__acq{key}",
                "dest": series_result_dir(series_uid) / f"acq-{key}",
                "files": files,
                "split": True,
            })
        return jobs
    files = [path for _, group in groups for path in group]
    jobs.append({
        "patient": patient_id,
        "study": study.name,
        "series": series.name,
        "acquisition": "",
        "slices": len(files),
        "uid": series_uid,
        "dest": series_result_dir(series_uid),
        "files": None,
        "series_dir": series,
        "split": False,
    })
    return jobs


def _series_dirs(study: Path) -> list[Path]:
    chosen = []
    for path in sorted(study.iterdir()):
        if not path.is_dir() or "segment" in path.name.lower():
            continue
        if len(list(path.glob("*.dcm"))) < 8:
            continue
        chosen.append(path)
    return chosen


def collect() -> list[dict]:
    jobs = []
    for token, day, fragment, slices in REQUESTS:
        patient_id = canonical_patient(token)
        patient = DATASET / patient_id
        if not patient.is_dir():
            raise RuntimeError(f"{patient_id} est introuvable dans {DATASET}.")
        studies = [path for path in sorted(patient.iterdir()) if path.is_dir() and (not day or path.name.startswith(day))]
        if day and len(studies) != 1:
            found = ", ".join(path.name[:10] for path in sorted(patient.iterdir()) if path.is_dir()) or "aucune"
            raise RuntimeError(f"{patient_id} : étude du {day} introuvable. Dates présentes : {found}.")
        matched = []
        for study in studies:
            for series in _series_dirs(study):
                count = len(list(series.glob("*.dcm")))
                if fragment and fragment.upper() not in series.name.upper():
                    continue
                if slices and count != slices:
                    continue
                matched.extend(_jobs_for_series(patient_id, study, series))
        if not matched:
            raise RuntimeError(f"{patient_id} : aucun examen ne correspond à la demande.")
        jobs.extend(matched)
    return jobs


def _volume(job: dict) -> Path:
    target = VOLUMES / job["uid"] / "image.nii.gz"
    target.parent.mkdir(parents=True, exist_ok=True)
    if job["files"] is None:
        image = read_dicom_series_from_dir(job["series_dir"])
    else:
        image = _read_files(job["files"])
    if image.GetSize()[2] != job["slices"]:
        raise RuntimeError(f"{job['patient']} {job['series']} : le volume ne contient pas {job['slices']} coupes.")
    sitk.WriteImage(image, str(target), True)
    spacing = image.GetSpacing()
    job["spacing_z"] = round(float(spacing[2]), 3)
    job["size_z"] = int(image.GetSize()[2])
    return target


def _clear(dest: Path) -> None:
    for name in ("organs.nii.gz", "lesions.nii.gz"):
        path = dest / name
        if path.is_file():
            path.unlink()


def _ready(dest: Path) -> bool:
    return (dest / "organs.nii.gz").is_file() and (dest / "lesions.nii.gz").is_file()


def _label(job: dict) -> str:
    phase = f" acquisition {job['acquisition']}" if job["acquisition"] else ""
    split = " (phase séparée)" if job["split"] else ""
    return f"{job['patient']} {job['study'][:10]} {job['series']}{phase}{split} — {job['slices']} coupes"


def main() -> None:
    parser = argparse.ArgumentParser(description="Masques d’organes et de lésions hépatiques pour quelques examens HCC, sur GPU Kaggle.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche les volumes choisis sans rien envoyer.")
    parser.add_argument("--force", action="store_true", help="Recalcule même si les deux masques sont déjà sur le disque.")
    args = parser.parse_args()
    jobs = collect()
    pending = []
    for job in jobs:
        print(_label(job), flush=True)
        if _ready(job["dest"]) and not args.force:
            print(f"  Masques déjà présents : {job['dest']}", flush=True)
            continue
        if args.dry_run:
            print(f"  Dossier prévu : {job['dest']}", flush=True)
            continue
        if args.force:
            _clear(job["dest"])
        image = _volume(job)
        print(f"  Volume {job['size_z']} coupes, espacement Z {job['spacing_z']} mm", flush=True)
        pending.append({
            "image": str(image),
            "uid": job["uid"],
            "dest": str(job["dest"]),
            "lesion_task": "liver_lesions",
        })
    if args.dry_run or not pending:
        return
    from app.services.kaggle_autoseg import ensure_remote_batch
    print(f"{len(pending)} volumes dans une seule session GPU.", flush=True)
    ensure_remote_batch(pending, report=lambda detail: print(f"  {detail}", flush=True))
    for item in pending:
        print(f"  Masques : {item['dest']}", flush=True)


if __name__ == "__main__":
    main()
