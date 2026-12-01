"""Organ and lung-nodule masks for ACRIN patients that have no follow-up yet.

One CT series per day, the same series the lesion follow-up keeps. Every
missing volume is uploaded once, then computed one after another in a single
Kaggle GPU session. Finished masks are attached to an opened exam when the
grids match.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.run_acrin_followup_masks import _attach, _opened_cases, collect
from scripts.run_hcc_selected_masks import _label, _ready, _volume

PATIENTS = tuple(
    f"ACRIN-NSCLC-FDG-PET-{number:03d}"
    for number in (3, 5, 11, 12, 13, 14, 16, 17, 18, 19)
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Détection des examens ACRIN sans suivi, sur un seul GPU Kaggle.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche les volumes sans rien envoyer.")
    parser.add_argument("--force", action="store_true", help="Recalcule même si les deux masques sont déjà sur le disque.")
    args = parser.parse_args()
    jobs = collect(PATIENTS)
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
                path = Path(job["dest"]) / name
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
    _attach(_opened_cases(), PATIENTS)


if __name__ == "__main__":
    main()
