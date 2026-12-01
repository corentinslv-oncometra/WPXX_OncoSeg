"""Organ and lung-nodule masks for the ACRIN exams kept by the follow-up.

Patients 001 to 010. One CT series per day is chosen by the same rule as the
lesion follow-up. Every missing volume is uploaded once, then computed one
after another in a single Kaggle GPU session. Finished masks are attached to
the opened exam when the grids match.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pydicom
import SimpleITK as sitk

from app.services.exam_autoseg import lesion_task_for_cancer, series_result_dir
from app.services.lesion_followup import select_followup_cases
from scripts.run_hcc_selected_masks import _label, _ready, _volume

DATASET = Path("data/TCIA_Data/acrin_nsclc_fdg_pet")
PATIENTS = tuple(f"ACRIN-NSCLC-FDG-PET-{number:03d}" for number in range(1, 11))
CANCER = "nsclc"


class _Case:
    def __init__(self, timepoint: str, modality: str, uid: str):
        self.source = {"local_timepoint": timepoint, "series_instance_uid": uid}
        self.modality = modality
        self.patient_id = timepoint.split("/")[0]


def _series_cases(patient: Path) -> list[tuple[_Case, Path, Path]]:
    found = []
    for study in sorted(path for path in patient.iterdir() if path.is_dir()):
        for series in sorted(path for path in study.iterdir() if path.is_dir()):
            files = list(series.glob("*.dcm"))
            if len(files) < 2:
                continue
            header = pydicom.dcmread(str(files[0]), stop_before_pixels=True, force=True)
            modality = str(getattr(header, "Modality", "") or "")
            uid = str(getattr(header, "SeriesInstanceUID", "") or "")
            timepoint = f"{patient.name}/{study.name}/{series.name}"
            found.append((_Case(timepoint, modality, uid), study, series))
    return found


def _viewer_job(patient_id: str, study: Path, series: Path) -> dict:
    """One volume, the one the viewer opens for this series."""
    header = pydicom.dcmread(str(next(series.glob("*.dcm"))), stop_before_pixels=True, force=True)
    return {
        "patient": patient_id,
        "study": study.name,
        "series": series.name,
        "acquisition": "",
        "slices": len(list(series.glob("*.dcm"))),
        "uid": str(header.SeriesInstanceUID),
        "dest": series_result_dir(str(header.SeriesInstanceUID)),
        "files": None,
        "series_dir": series,
        "split": False,
    }


def collect(patients: tuple[str, ...] = PATIENTS) -> list[dict]:
    jobs = []
    for name in patients:
        patient = DATASET / name
        if not patient.is_dir():
            raise RuntimeError(f"{name} est introuvable dans {DATASET}.")
        rows = _series_cases(patient)
        kept, _omitted = select_followup_cases([row[0] for row in rows], CANCER)
        kept_ids = {id(row) for row in kept}
        for case, study, series in rows:
            if id(case) not in kept_ids:
                continue
            jobs.append(_viewer_job(name, study, series))
    return jobs


def _same_grid(left, right) -> bool:
    return (
        tuple(int(value) for value in left.GetSize()) == tuple(int(value) for value in right.GetSize())
        and np.allclose(left.GetOrigin(), right.GetOrigin(), atol=1e-2)
        and np.allclose(left.GetSpacing(), right.GetSpacing(), atol=1e-3)
        and np.allclose(left.GetDirection(), right.GetDirection(), atol=1e-4)
    )


def _opened_cases() -> list[dict]:
    connection = sqlite3.connect("data/workflow.db", timeout=20)
    connection.row_factory = sqlite3.Row
    projects = {row["id"]: row["cancer_origin"] or "" for row in connection.execute("select id, cancer_origin from workspace_projects")}
    studies: dict[str, list[str]] = {}
    for row in connection.execute("select study_id, case_id from workspace_assignments"):
        studies.setdefault(row["case_id"], []).append(row["study_id"])
    opened = []
    for row in connection.execute("select id, project_id, source from workspace_cases"):
        source = json.loads(row["source"] or "{}")
        opened.append({
            "id": row["id"],
            "project_id": row["project_id"],
            "cancer": projects.get(row["project_id"], ""),
            "studies": studies.get(row["id"]) or [],
            "uid": str(source.get("series_instance_uid") or ""),
            "label": str(source.get("local_timepoint") or ""),
        })
    connection.commit()
    connection.close()
    return opened


def _attach(opened: list[dict], patients: tuple[str, ...] = PATIENTS) -> None:
    from sqlalchemy import event
    from app.db import engine
    from app.services.exam_autoseg import execute_case

    @event.listens_for(engine, "connect")
    def _busy(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA busy_timeout=20000")

    for case in opened:
        if not case["uid"] or not case["studies"]:
            continue
        if not any(name in case["label"] for name in patients):
            continue
        image_path = Path("data/workspace/cases") / case["id"] / "image.nii.gz"
        organs = series_result_dir(case["uid"]) / "organs.nii.gz"
        lesions = series_result_dir(case["uid"]) / "lesions.nii.gz"
        if not image_path.is_file() or not organs.is_file() or not lesions.is_file():
            continue
        folder = image_path.parent
        if (folder / "organ_labels.nii.gz").is_file() and (folder / "organs.json").is_file():
            print(f"Déjà dans la visionneuse : {case['label']}", flush=True)
            continue
        image = sitk.ReadImage(str(image_path))
        if not _same_grid(image, sitk.ReadImage(str(organs))) or not _same_grid(image, sitk.ReadImage(str(lesions))):
            print(f"Grille différente, pas rattaché : {case['label']}", flush=True)
            continue
        if lesion_task_for_cancer(case["cancer"]) is None:
            print(f"Pas de tâche de lésion : {case['label']}", flush=True)
            continue
        result = execute_case(case["id"], case["studies"][0], device="cpu", report=lambda _case, **_fields: None)
        print(f"Rattaché : {case['label']} — {result['detail']}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description="Détection des examens ACRIN retenus pour le suivi, sur un seul GPU Kaggle.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche les volumes sans rien envoyer.")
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
            print(f"  À envoyer : {job['dest']}", flush=True)
            continue
        if args.force:
            for name in ("organs.nii.gz", "lesions.nii.gz"):
                path = job["dest"] / name
                if path.is_file():
                    path.unlink()
        image = _volume(job)
        print(f"  Volume {job['size_z']} coupes, espacement Z {job['spacing_z']} mm", flush=True)
        pending.append({
            "image": str(image),
            "uid": job["uid"],
            "dest": str(job["dest"]),
            "lesion_task": "lung_nodules",
        })
    if args.dry_run:
        return
    if pending:
        from app.services.kaggle_autoseg import ensure_remote_batch
        print(f"{len(pending)} volumes dans une seule session GPU.", flush=True)
        ensure_remote_batch(pending, report=lambda detail: print(f"  {detail}", flush=True))
        for item in pending:
            print(f"  Masques : {item['dest']}", flush=True)
    _attach(_opened_cases())


if __name__ == "__main__":
    main()
