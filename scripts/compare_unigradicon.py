"""Dice and HD95 of uniGradICON against the registration already stored for each pair.

Install uniGradICON in its own environment. Pass the two console scripts with
--register and --warp. This does not renumber lesions and does not rewrite tracking.json.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.lesion_tracking import LesionTrackingError
from app.services.storage import DATA_ROOT
from app.services.unigradicon_compare import (
    SavedPair, group_key, load_tracking, pairs_for_patient, patient_name,
    register_command, warp_command, work_dir, write_cancer_mask, measure_warp,
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare le recalage enregistré avec uniGradICON, sur les mêmes paires.")
    parser.add_argument("--patient", action="append", default=[], help="Garde les patients dont le nom contient ce texte. Répétable.")
    parser.add_argument("--register", default="unigradicon-register", help="Exécutable unigradicon-register.")
    parser.add_argument("--warp", default="unigradicon-warp", help="Exécutable unigradicon-warp.")
    parser.add_argument("--io-iterations", default="None", help="Itérations d’optimisation. None pour le passage rapide.")
    parser.add_argument("--timeout", type=int, default=3600, help="Secondes maximum pour une commande uniGradICON.")
    parser.add_argument("--force", action="store_true", help="Relance uniGradICON même si le masque déformé est déjà là.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche les paires sans lancer uniGradICON.")
    args = parser.parse_args()
    pairs = _load_pairs(tuple(args.patient))
    if not pairs:
        print("Aucune paire enregistrée ne correspond.")
        return
    rows = []
    for pair in pairs:
        print(_heading(pair), flush=True)
        if pair.problem:
            print(f"  {pair.problem}", flush=True)
            rows.append(_row(pair, problem=pair.problem))
            continue
        if args.dry_run:
            print(f"  {pair.fixed_image}", flush=True)
            print(f"  {pair.moving_image}", flush=True)
            rows.append(_row(pair))
            continue
        try:
            agreement = _compare(pair, args)
        except (LesionTrackingError, OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
            print(f"  {error}", flush=True)
            rows.append(_row(pair, problem=str(error)))
            continue
        dice = None if agreement is None or agreement.dice is None else round(float(agreement.dice), 2)
        hd95 = None if agreement is None or agreement.hd95_mm is None else round(float(agreement.hd95_mm), 1)
        print(f"  pipeline {_score(pair.pipeline_dice, pair.pipeline_hd95)}   uniGradICON {_score(dice, hd95)}", flush=True)
        rows.append(_row(pair, dice=dice, hd95=hd95))
    if args.dry_run:
        return
    out = DATA_ROOT / "unigradicon-compare" / "comparaison.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Tableau : {out}")


def _compare(pair: SavedPair, args) -> object:
    if not pair.ready:
        raise LesionTrackingError(pair.problem or "Paire incomplète.")
    folder = work_dir(pair.patient, pair.moving_time)
    folder.mkdir(parents=True, exist_ok=True)
    warped = folder / "warped-organs.nii.gz"
    if args.force or not warped.is_file():
        fixed_mask = folder / "fixed-organ.nii.gz"
        moving_mask = folder / "moving-organ.nii.gz"
        write_cancer_mask(pair.fixed_organs, pair.fixed_image, pair.organ, fixed_mask)
        write_cancer_mask(pair.moving_organs, pair.moving_image, pair.organ, moving_mask)
        transform = folder / "transform.hdf5"
        _run(register_command(
            args.register, pair.fixed_image, pair.moving_image, fixed_mask, moving_mask, transform, args.io_iterations,
        ), args.timeout)
        _run(warp_command(args.warp, pair.fixed_image, pair.moving_organs, transform, warped), args.timeout)
    return measure_warp(pair.fixed_organs, warped, pair.organ)


def _run(command: list[str], timeout: int) -> None:
    completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=timeout)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"code {completed.returncode}"
        raise OSError(tail)


def _load_pairs(needles: tuple[str, ...]) -> list[SavedPair]:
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


def _heading(pair: SavedPair) -> str:
    return f"{pair.patient}  {pair.moving_time} sur {pair.fixed_time}  {pair.organ}"


def _score(dice, hd95) -> str:
    if dice is None or hd95 is None:
        return "absent"
    return f"{str(f'{dice:.2f}').replace('.', ',')} / {str(hd95).replace('.', ',')}"


def _row(pair: SavedPair, dice=None, hd95=None, problem: str = "") -> dict:
    return {
        "patient": pair.patient,
        "organ": pair.organ,
        "moving": pair.moving_time,
        "fixed": pair.fixed_time,
        "pipeline_dice": pair.pipeline_dice,
        "pipeline_hd95_mm": pair.pipeline_hd95,
        "unigradicon_dice": dice,
        "unigradicon_hd95_mm": hd95,
        "problem": problem,
    }


if __name__ == "__main__":
    main()
