"""Dice and HD95 of elastix on saved follow-up pairs, one organ at a time.

Only organs that contain a lesion are registered. The binaries stay in
tools/elastix. This does not renumber lesions and does not rewrite
tracking.json. Pass --all to score every ready pair.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.elastix_compare import compare_pair, default_executable, organs_holding_lesions
from app.services.lesion_tracking import LesionTrackingError
from app.services.storage import DATA_ROOT
from app.services.unigradicon_compare import SavedPair, _safe, saved_pairs


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare une paire déjà suivie avec elastix, organe par organe.")
    parser.add_argument("--patient", action="append", default=[], help="Garde les patients dont le nom contient ce texte. Répétable.")
    parser.add_argument("--elastix", default="", help="Exécutable elastix. Par défaut tools/elastix/5.3.1.")
    parser.add_argument("--transformix", default="", help="Exécutable transformix. Par défaut à côté d’elastix.")
    parser.add_argument("--limit", type=int, default=1, help="Nombre de paires prêtes à lancer. 1 par défaut.")
    parser.add_argument("--all", action="store_true", help="Lance toutes les paires prêtes.")
    parser.add_argument("--timeout", type=int, default=3600, help="Secondes maximum pour elastix, puis pour transformix.")
    parser.add_argument("--force", action="store_true", help="Relance elastix même si le masque déformé est déjà là.")
    parser.add_argument("--dry-run", action="store_true", help="Affiche la paire sans lancer elastix.")
    args = parser.parse_args()
    elastix = Path(args.elastix) if args.elastix else default_executable("elastix")
    transformix = Path(args.transformix) if args.transformix else default_executable("transformix")
    chosen = _choose(saved_pairs(tuple(args.patient)), None if args.all else max(1, args.limit))
    if not chosen:
        print("Aucune paire prête ne correspond.")
        return
    known = _known_scores()
    rows = []
    for pair in chosen:
        organs = organs_holding_lesions(pair.moving_organs, pair.moving_lesions, pair.organ)
        for organ in organs:
            print(_heading(pair, organ), flush=True)
            reference = known.get((pair.patient, pair.moving_time, pair.fixed_time, organ), {})
            same_organ = organ == pair.organ
            if args.dry_run:
                print(f"  {pair.fixed_image}", flush=True)
                print(f"  {pair.moving_image}", flush=True)
                rows.append(_row(pair, reference, organ, same_organ=same_organ))
                continue
            try:
                agreement = compare_pair(
                    pair, elastix, transformix, _work_dir(pair, organ), args.timeout, args.force, organ=organ,
                )
            except (LesionTrackingError, OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as error:
                print(f"  {error}", flush=True)
                rows.append(_row(pair, reference, organ, same_organ=same_organ, problem=str(error)))
                continue
            dice = None if agreement is None or agreement.dice is None else round(float(agreement.dice), 2)
            hd95 = None if agreement is None or agreement.hd95_mm is None else round(float(agreement.hd95_mm), 1)
            pipeline_dice, pipeline_hd95 = _pipeline(reference, pair, same_organ)
            print(
                f"  pipeline {_score(pipeline_dice, pipeline_hd95)}"
                f"   uniGradICON {_score(reference.get('unigradicon_dice'), reference.get('unigradicon_hd95_mm'))}"
                f"   elastix {_score(dice, hd95)}",
                flush=True,
            )
            rows.append(_row(pair, reference, organ, same_organ=same_organ, dice=dice, hd95=hd95))
    if args.dry_run:
        return
    out = DATA_ROOT / "elastix-compare" / "comparaison.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Tableau : {out}")


def _choose(pairs: list[SavedPair], limit: int | None) -> list[SavedPair]:
    ready = [pair for pair in pairs if pair.ready]
    ready.sort(key=lambda pair: (pair.organ != "liver", pair.patient, pair.moving_time))
    if limit is None:
        return ready
    return ready[:limit]


def _known_scores() -> dict[tuple[str, str, str, str], dict]:
    path = DATA_ROOT / "unigradicon-compare" / "comparaison.json"
    if not path.is_file():
        return {}
    payload = json.loads(path.read_text(encoding="utf-8"))
    scores = {}
    for row in payload if isinstance(payload, list) else []:
        if not isinstance(row, dict):
            continue
        key = (
            str(row.get("patient") or ""), str(row.get("moving") or ""),
            str(row.get("fixed") or ""), str(row.get("organ") or ""),
        )
        scores[key] = row
    return scores


def _work_dir(pair: SavedPair, organ: str) -> Path:
    return DATA_ROOT / "elastix-compare" / _safe(pair.patient) / _safe(pair.moving_time) / _safe(organ)


def _heading(pair: SavedPair, organ: str) -> str:
    return f"{pair.patient}  {pair.moving_time} sur {pair.fixed_time}  {organ}"


def _pipeline(reference: dict, pair: SavedPair, same_organ: bool) -> tuple:
    if reference:
        return reference.get("pipeline_dice"), reference.get("pipeline_hd95_mm")
    if same_organ:
        return pair.pipeline_dice, pair.pipeline_hd95
    return None, None


def _score(dice, hd95) -> str:
    if not isinstance(dice, (int, float)) or isinstance(dice, bool):
        return "absent"
    if not isinstance(hd95, (int, float)) or isinstance(hd95, bool):
        return "absent"
    return f"{str(f'{float(dice):.2f}').replace('.', ',')} / {str(hd95).replace('.', ',')}"


def _row(pair: SavedPair, reference: dict, organ: str, same_organ: bool = False, dice=None, hd95=None, problem: str = "") -> dict:
    pipeline_dice, pipeline_hd95 = _pipeline(reference, pair, same_organ)
    return {
        "patient": pair.patient,
        "organ": organ,
        "moving": pair.moving_time,
        "fixed": pair.fixed_time,
        "pipeline_dice": pipeline_dice,
        "pipeline_hd95_mm": pipeline_hd95,
        "unigradicon_dice": reference.get("unigradicon_dice"),
        "unigradicon_hd95_mm": reference.get("unigradicon_hd95_mm"),
        "elastix_dice": dice,
        "elastix_hd95_mm": hd95,
        "problem": problem,
    }


if __name__ == "__main__":
    main()
