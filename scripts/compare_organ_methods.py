"""Dice and HD95 of the pipeline, uniGradICON and elastix, organ by organ.

Only organs that contain a moving lesion are registered. tracking.json is left
untouched. The historical comparison files are left untouched too. Results go
to data/organ-compare/comparaison.json.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import SimpleITK as sitk

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.elastix_compare import compare_pair, default_executable, organs_holding_lesions
from app.services.lesion_tracking import (
    Exam, LesionTrackingError, SimpleItkAnatomyRegistrar, _as_labels, _read_mask, organ_agreement,
)
from app.services.registration_choice import _default_executable, _default_weights
from app.services.storage import DATA_ROOT
from app.services.unigradicon_compare import (
    SavedPair, _safe, measure_warp, register_command, saved_pairs, warp_command, write_cancer_mask,
)

_PATIENTS = ("HCC_001", "HCC_002", "ACRIN-NSCLC-FDG-PET-004")


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare la pipeline, uniGradICON et elastix, organe par organe.")
    parser.add_argument("--patient", action="append", default=[], help="Garde les patients dont le nom contient ce texte. Répétable.")
    parser.add_argument("--timeout", type=int, default=3600, help="Secondes maximum pour une commande externe.")
    parser.add_argument("--force", action="store_true", help="Relance un recalage même si son masque déformé est déjà là.")
    args = parser.parse_args()
    needles = tuple(args.patient) or _PATIENTS
    chosen = [pair for pair in saved_pairs(needles) if pair.ready]
    if not chosen:
        print("Aucune paire prête ne correspond.")
        return
    register_exe = _default_executable("register")
    warp_exe = _default_executable("warp")
    elastix = default_executable("elastix")
    transformix = default_executable("transformix")
    for path in (register_exe, warp_exe, elastix, transformix, _default_weights()):
        if not path.is_file():
            raise SystemExit(f"Introuvable : {path}")
    out = DATA_ROOT / "organ-compare" / "comparaison.json"
    rows = _load_rows(out)
    for pair in chosen:
        organs = organs_holding_lesions(pair.moving_organs, pair.moving_lesions, pair.organ)
        fixed = moving = None
        for organ in organs:
            print(f"{pair.patient}  {pair.moving_time} sur {pair.fixed_time}  {organ}", flush=True)
            if _done(rows, pair, organ) and not args.force:
                print("  déjà calculé", flush=True)
                continue
            if fixed is None or moving is None:
                fixed = _exam(pair.fixed_time, pair.fixed_image, pair.fixed_organs, None)
                moving = _exam(pair.moving_time, pair.moving_image, pair.moving_organs, pair.moving_lesions)
            row = _empty_row(pair, organ)
            _score_pipeline(row, fixed, moving, organ)
            _score_unigradicon(row, pair, organ, register_exe, warp_exe, args.timeout, args.force)
            _score_elastix(row, pair, organ, elastix, transformix, args.timeout, args.force)
            _store(rows, row)
            _write(out, rows)
            print(
                f"  pipeline {_score(row['pipeline_dice'], row['pipeline_hd95_mm'])}"
                f"   uniGradICON {_score(row['unigradicon_dice'], row['unigradicon_hd95_mm'])}"
                f"   elastix {_score(row['elastix_dice'], row['elastix_hd95_mm'])}",
                flush=True,
            )
    print(f"Tableau : {out}")


def _score_pipeline(row: dict, fixed: Exam, moving: Exam, organ: str) -> None:
    try:
        registrar = SimpleItkAnatomyRegistrar()
        registrar.organ = organ
        warped = registrar.warp_labels(fixed, moving, np.asarray(moving.organs))
        agreement = organ_agreement(moving.time_id, fixed.time_id, fixed.organs, warped, fixed.spacing_mm, organ)
    except (LesionTrackingError, OSError, RuntimeError) as error:
        row["problem"] = _join(row["problem"], f"pipeline: {error}")
        print(f"  pipeline : {error}", flush=True)
        return
    if agreement is None:
        return
    row["pipeline_dice"] = None if agreement.dice is None else round(float(agreement.dice), 2)
    row["pipeline_hd95_mm"] = None if agreement.hd95_mm is None else round(float(agreement.hd95_mm), 1)


def _score_unigradicon(row: dict, pair: SavedPair, organ: str, register_exe: Path, warp_exe: Path, timeout: int, force: bool) -> None:
    folder = _work(pair, organ) / "unigradicon"
    warped = folder / "warped-organs.nii.gz"
    try:
        if force or not warped.is_file():
            folder.mkdir(parents=True, exist_ok=True)
            fixed_mask = folder / "fixed-organ.nii.gz"
            moving_mask = folder / "moving-organ.nii.gz"
            write_cancer_mask(pair.fixed_organs, pair.fixed_image, organ, fixed_mask)
            write_cancer_mask(pair.moving_organs, pair.moving_image, organ, moving_mask)
            transform = folder / "transform.hdf5"
            command = register_command(str(register_exe), pair.fixed_image, pair.moving_image, fixed_mask, moving_mask, transform, "None")
            weights = _default_weights()
            if weights.is_file():
                command.extend(["--network_weights", str(weights)])
            _run(command, timeout)
            _run(warp_command(str(warp_exe), pair.fixed_image, pair.moving_organs, transform, warped), timeout)
        agreement = measure_warp(pair.fixed_organs, warped, organ)
    except (LesionTrackingError, OSError, subprocess.TimeoutExpired) as error:
        row["problem"] = _join(row["problem"], f"unigradicon: {error}")
        print(f"  uniGradICON : {error}", flush=True)
        return
    if agreement is None:
        return
    row["unigradicon_dice"] = None if agreement.dice is None else round(float(agreement.dice), 2)
    row["unigradicon_hd95_mm"] = None if agreement.hd95_mm is None else round(float(agreement.hd95_mm), 1)


def _score_elastix(row: dict, pair: SavedPair, organ: str, elastix: Path, transformix: Path, timeout: int, force: bool) -> None:
    try:
        agreement = compare_pair(pair, elastix, transformix, _work(pair, organ) / "elastix", timeout, force, organ=organ)
    except (LesionTrackingError, OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
        row["problem"] = _join(row["problem"], f"elastix: {error}")
        print(f"  elastix : {error}", flush=True)
        return
    if agreement is None:
        return
    row["elastix_dice"] = None if agreement.dice is None else round(float(agreement.dice), 2)
    row["elastix_hd95_mm"] = None if agreement.hd95_mm is None else round(float(agreement.hd95_mm), 1)


def _exam(time_id: str, image: Path, organs: Path, lesions: Path | None) -> Exam:
    ct = sitk.ReadImage(str(image))
    organ_labels = _as_labels(_read_mask(organs, ct))
    if lesions is not None and lesions.is_file():
        lesion_labels = _as_labels(_read_mask(lesions, ct))
    else:
        lesion_labels = np.zeros(organ_labels.shape, np.int32)
    return Exam(
        time_id=time_id,
        ct=sitk.GetArrayFromImage(ct).astype(np.float32, copy=False),
        organs=organ_labels,
        lesions=lesion_labels,
        spacing_mm=tuple(float(value) for value in ct.GetSpacing()),
        origin_mm=tuple(float(value) for value in ct.GetOrigin()),
        direction=tuple(float(value) for value in ct.GetDirection()),
    )


def _work(pair: SavedPair, organ: str) -> Path:
    return DATA_ROOT / "organ-compare" / _safe(pair.patient) / _safe(pair.moving_time) / _safe(organ)


def _empty_row(pair: SavedPair, organ: str) -> dict:
    return {
        "patient": pair.patient,
        "organ": organ,
        "moving": pair.moving_time,
        "fixed": pair.fixed_time,
        "pipeline_dice": None,
        "pipeline_hd95_mm": None,
        "unigradicon_dice": None,
        "unigradicon_hd95_mm": None,
        "elastix_dice": None,
        "elastix_hd95_mm": None,
        "problem": "",
    }


def _done(rows: list[dict], pair: SavedPair, organ: str) -> bool:
    for row in rows:
        if (row.get("patient"), row.get("moving"), row.get("organ")) != (pair.patient, pair.moving_time, organ):
            continue
        return row.get("problem") == "" and all(row.get(key) is not None for key in ("pipeline_dice", "unigradicon_dice", "elastix_dice"))
    return False


def _store(rows: list[dict], row: dict) -> None:
    for index, current in enumerate(rows):
        if (current.get("patient"), current.get("moving"), current.get("organ")) == (row["patient"], row["moving"], row["organ"]):
            rows[index] = row
            return
    rows.append(row)


def _load_rows(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    return [item for item in payload if isinstance(item, dict)] if isinstance(payload, list) else []


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")


def _run(command: list[str], timeout: int) -> None:
    completed = subprocess.run(command, check=False, capture_output=True, text=True, timeout=timeout)
    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout or "").strip().splitlines()
        tail = detail[-1] if detail else f"code {completed.returncode}"
        raise OSError(tail)


def _score(dice, hd95) -> str:
    if not isinstance(dice, (int, float)) or isinstance(dice, bool):
        return "absent"
    if not isinstance(hd95, (int, float)) or isinstance(hd95, bool):
        return "absent"
    return f"{str(f'{float(dice):.2f}').replace('.', ',')} / {str(hd95).replace('.', ',')}"


def _join(current: str, extra: str) -> str:
    return extra if not current else f"{current} | {extra}"


if __name__ == "__main__":
    main()
