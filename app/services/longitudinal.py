"""Side-by-side lesion follow-up for one patient.

The tracking file already numbers lesions. This module adds the geometry the
viewer needs: the axial slice at the centre of each lesion, and a rigid Z
shift that puts every date into the baseline coordinate system.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import numpy as np
import SimpleITK as sitk
from scipy.ndimage import distance_transform_edt

from app.services.lesion_followup import followup_running, patient_timeline, tracking_folder
from app.services.lesion_tracking import LesionTrackingError, _safe_name

_MAX_LESION_NUMBER = 65535


class LongitudinalError(LesionTrackingError):
    pass


class NumberSwapRequired(LongitudinalError):
    """The requested number already belongs to another lesion. The caller must confirm the exchange."""


def native_z_mm(slice_index: int, origin_z: float, spacing_z: float, direction_zz: float) -> float:
    return float(origin_z + slice_index * spacing_z * direction_zz)


def slice_for_registered_z(target_mm: float, origin_z: float, spacing_z: float, direction_zz: float, shift_mm: float, count: int) -> int:
    """Slice whose registered Z is closest to target_mm."""
    step = float(spacing_z) * float(direction_zz)
    if count <= 0 or abs(step) < 1e-6:
        return 0
    index = int(np.rint((float(target_mm) - float(shift_mm) - float(origin_z)) / step))
    return max(0, min(count - 1, index))


def registered_shift(centers: list[dict]) -> float:
    deltas = [
        float(item["registered_z_mm"]) - float(item["z_mm"])
        for item in centers
        if item.get("registered_z_mm") is not None and item.get("z_mm") is not None
    ]
    if not deltas:
        return 0.0
    return round(float(np.median(deltas)), 3)


def lesion_centers(labels: np.ndarray, origin, spacing, direction) -> list[dict]:
    """Centre of each numbered lesion on its own axial grid."""
    labels = np.asarray(labels)
    direction_m = np.asarray(direction, dtype=float).reshape(3, 3)
    origin_v = np.asarray(origin, dtype=float)
    spacing_v = np.asarray(spacing, dtype=float)
    centers = []
    for lesion_id in [int(value) for value in np.unique(labels) if int(value) > 0]:
        zyx = np.argwhere(labels == lesion_id)
        mean_zyx = zyx.astype(float).mean(axis=0)
        index_xyz = np.array([mean_zyx[2], mean_zyx[1], mean_zyx[0]])
        point = origin_v + direction_m @ (index_xyz * spacing_v)
        centers.append({
            "lesion_id": lesion_id,
            "axial_index": int(np.clip(int(np.rint(mean_zyx[0])), 0, labels.shape[0] - 1)),
            "z_mm": round(float(point[2]), 3),
        })
    return centers


def evolution_rows(records: list[dict], times: list[str]) -> list[dict]:
    """One row per lesion. The percentage is that lesion's own change at the last exam."""
    rows = []
    lesion_ids = sorted({int(record["lesion_id"]) for record in records})
    for lesion_id in lesion_ids:
        by_time = {record["time_id"]: record for record in records if int(record["lesion_id"]) == lesion_id}
        volumes = {time_id: None if by_time.get(time_id) is None else by_time[time_id].get("volume_cm3") for time_id in times}
        latest = by_time.get(times[-1]) if times else None
        origin = next((by_time[time_id] for time_id in times if time_id in by_time), None)
        rows.append({
            "lesion_id": lesion_id,
            "status": None if latest is None else latest.get("status"),
            "volumes": volumes,
            "delta_percent": _lesion_delta(volumes, times),
            "event": None if origin is None else origin.get("event"),
            "parent_ids": [] if origin is None else list(origin.get("parent_ids") or []),
            "measures": {time_id: _measure(by_time.get(time_id)) for time_id in times},
        })
    return rows


def _lesion_delta(volumes: dict, times: list[str]) -> float | None:
    """Signed change of this lesion from its previous volume to the last exam."""
    if len(times) < 2:
        return None
    last = volumes.get(times[-1])
    last_value = 0.0 if not isinstance(last, (int, float)) else float(last)
    reference = None
    for time_id in reversed(times[:-1]):
        value = volumes.get(time_id)
        if isinstance(value, (int, float)) and float(value) > 0:
            reference = float(value)
            break
    if reference is None:
        return None
    return round((last_value - reference) / reference * 100.0, 1)


def _measure(record: dict | None) -> dict | None:
    """Characteristics shown for one lesion at one date. An empty mask stays a short absence."""
    if record is None:
        return None
    volume = record.get("volume_cm3")
    absent = volume in (None, 0)
    return {
        "status": record.get("status") or ("disparue" if absent else None),
        "volume_cm3": 0.0 if absent else volume,
        "long_axis_3d_mm": None if absent else record.get("long_axis_3d_mm"),
        "long_axis_axial_mm": None if absent else record.get("long_axis_axial_mm"),
        "hu_mean": None if absent else record.get("hu_mean"),
        "seat": None if absent else (record.get("seat") or None),
    }


# TotalSegmentator "total" ids. Lung lobes stay separate: the seat is a place, not a registration organ.
_LIVER_LABEL = 5
_LUNG_LOBE_LABELS = frozenset({10, 11, 12, 13, 14})
_SEAT_NAMES = {
    1: "Rate", 2: "Rein droit", 3: "Rein gauche", 4: "Vésicule", 5: "Foie",
    6: "Estomac", 7: "Pancréas", 8: "Surrénale droite", 9: "Surrénale gauche",
    10: "Lobe supérieur gauche", 11: "Lobe inférieur gauche", 12: "Lobe supérieur droit",
    13: "Lobe moyen droit", 14: "Lobe inférieur droit",
    15: "Œsophage", 16: "Trachée", 17: "Thyroïde", 18: "Intestin grêle", 19: "Duodénum",
    20: "Côlon", 21: "Vessie", 22: "Prostate", 51: "Cœur", 90: "Cerveau",
}
_ROMAN = {1: "I", 2: "II", 3: "III", 4: "IV", 5: "V", 6: "VI", 7: "VII", 8: "VIII", 9: "IX"}


def lesion_seats(labels, organs, spacing_xyz, direction, couinaud: dict | None = None) -> dict[int, str]:
    """Where each numbered lesion sits: organ, third of that organ, and whether it touches the edge.

    A liver segment number, when the follow-up already stored one, replaces the thirds.
    A lesion with no organ voxel under it is reported as outside every organ.
    """
    labels = np.asarray(labels)
    organs = np.asarray(organs)
    spacing = np.asarray(spacing_xyz, dtype=float)
    if labels.shape != organs.shape or labels.ndim != 3 or spacing.shape != (3,) or np.any(spacing <= 0):
        return {}
    direction_m = np.asarray(direction, dtype=float).reshape(3, 3)
    x_sign = _axis_sign(float(direction_m[0, 0]))
    z_sign = _axis_sign(float(direction_m[2, 2]))
    spacing_zyx = (float(spacing[2]), float(spacing[1]), float(spacing[0]))
    couinaud = couinaud or {}
    edges: dict[int, tuple] = {}
    seats = {}
    for lesion_id in [int(value) for value in np.unique(labels) if int(value) > 0]:
        lesion = labels == lesion_id
        present = np.asarray(organs)[lesion]
        present = present[present > 0]
        if present.size == 0:
            seats[lesion_id] = "Hors organe"
            continue
        organ_id = int(np.bincount(present.astype(np.int64, copy=False)).argmax())
        centroid = np.argwhere(lesion).astype(float).mean(axis=0)
        low, high, peripheral = _organ_edge(organs, organ_id, centroid, spacing_zyx, edges)
        height = _patient_band(centroid[0], low[0], high[0], z_sign)
        side = _patient_band(centroid[2], low[2], high[2], x_sign)
        segment = couinaud.get(lesion_id) if organ_id == _LIVER_LABEL else None
        seats[lesion_id] = _seat_phrase(_SEAT_NAMES.get(organ_id, "Organe"), organ_id, height, side, peripheral, segment)
    return seats


def _seat_phrase(name: str, organ_id: int, height: int, side: int, peripheral: bool, segment: int | None) -> str:
    if segment and organ_id == _LIVER_LABEL:
        phrase = f"{name}, segment {_ROMAN.get(int(segment), str(int(segment)))}"
    elif organ_id in _LUNG_LOBE_LABELS:
        phrase = name if height == 1 else f"{name}, pôle {'supérieur' if height == 2 else 'inférieur'}"
    else:
        height_word = {0: "inférieure", 2: "supérieure"}.get(height)
        side_word = {0: "droite", 2: "gauche"}.get(side)
        if height_word and side_word:
            phrase = f"{name}, partie {height_word} {side_word}"
        elif height_word:
            phrase = f"{name}, pôle {'supérieur' if height == 2 else 'inférieur'}"
        elif side_word:
            phrase = f"{name}, partie {side_word}"
        else:
            phrase = name
    if peripheral:
        phrase = f"{phrase}, périphérique"
    return phrase


def _organ_edge(organs, organ_id: int, centroid, spacing_zyx, cache: dict) -> tuple:
    """Bounding box of one organ and whether this point lies near its surface."""
    stored = cache.get(organ_id)
    if stored is None:
        coords = np.argwhere(np.asarray(organs) == organ_id)
        low = coords.min(axis=0).astype(float)
        high = coords.max(axis=0).astype(float)
        crop_low = coords.min(axis=0)
        crop_high = coords.max(axis=0) + 1
        slices = tuple(slice(int(crop_low[axis]), int(crop_high[axis])) for axis in range(3))
        # A one-voxel shell of background keeps the organ surface at a real distance.
        shell = np.pad(np.asarray(organs)[slices] == organ_id, 1, constant_values=False)
        dist = distance_transform_edt(shell, sampling=spacing_zyx)
        extents = (high - low) * np.asarray(spacing_zyx, dtype=float)
        positive = extents[extents > 0]
        span = float(positive.min()) if positive.size else 0.0
        stored = (low, high, crop_low, dist, span)
        cache[organ_id] = stored
    low, high, crop_low, dist, span = stored
    local = np.clip(np.rint(centroid - crop_low).astype(int) + 1, 0, np.array(dist.shape) - 1)
    depth = float(dist[int(local[0]), int(local[1]), int(local[2])])
    return low, high, depth <= max(2.0, 0.18 * span)


def _patient_band(index_value: float, low: float, high: float, sign: float) -> int:
    """0 is the negative patient side (right or inferior), 2 the positive side, 1 the middle third."""
    if sign == 0.0:
        return 1
    span = float(high) - float(low)
    if span <= 1e-6:
        return 1
    fraction = min(1.0, max(0.0, (float(index_value) - float(low)) / span))
    if sign < 0:
        fraction = 1.0 - fraction
    if fraction < 1.0 / 3.0:
        return 0
    if fraction < 2.0 / 3.0:
        return 1
    return 2


def _axis_sign(component: float) -> float:
    if abs(component) < 0.5:
        return 0.0
    return 1.0 if component > 0 else -1.0


def _with_seats(records: list[dict], seats: dict[tuple[str, int], str]) -> list[dict]:
    if not seats:
        return records
    stamped = []
    for record in records:
        item = dict(record)
        text = seats.get((str(record.get("time_id")), int(record.get("lesion_id") or 0)))
        if text:
            item["seat"] = text
        stamped.append(item)
    return stamped


def _remember_seats(seats: dict, time_id: str, labels, row: dict, geometry: dict, recorded: list[dict]) -> None:
    """Add this date's seats. A missing or foreign organ mask leaves the line blank."""
    try:
        organs = _read_aligned_mask(_organs_path(row), geometry)
    except (OSError, RuntimeError):
        return
    if organs is None or organs.shape != labels.shape:
        return
    couinaud = {}
    for record in recorded:
        value = record.get("couinaud")
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            couinaud[int(record["lesion_id"])] = value
    for lesion_id, text in lesion_seats(labels, organs, geometry["spacing_xyz"], geometry["direction"], couinaud).items():
        seats[(time_id, lesion_id)] = text


def _organs_path(row: dict) -> Path | None:
    from app.services.exam_autoseg import series_result_dir

    uid = str(row.get("series_uid") or "").strip()
    if uid:
        stored = series_result_dir(uid) / "organs.nii.gz"
        if stored.is_file():
            return stored
    image = row.get("image")
    if image:
        sibling = Path(image).with_name("organs.nii.gz")
        if sibling.is_file():
            return sibling
    return None


def _read_aligned_mask(path: Path | None, geometry: dict) -> np.ndarray | None:
    """Read a mask that shares this exam's grid. A foreign grid is left unread."""
    if path is None or not path.is_file():
        return None
    reader = sitk.ImageFileReader()
    reader.SetFileName(str(path))
    reader.ReadImageInformation()
    same = (
        [int(value) for value in reader.GetSize()] == list(geometry["size_xyz"])
        and np.allclose(reader.GetSpacing(), geometry["spacing_xyz"], atol=1e-3)
        and np.allclose(reader.GetOrigin(), geometry["origin_xyz"], atol=1e-2)
        and np.allclose(reader.GetDirection(), geometry["direction"], atol=1e-4)
    )
    if not same:
        return None
    return np.rint(sitk.GetArrayFromImage(sitk.ReadImage(str(path)))).astype(np.int32)


def without_registration_scores(bundle: dict) -> dict:
    """Drop Dice and HD95. Those scores stay in tracking.json for the administrator."""
    for date in bundle.get("dates") or []:
        date["alignment"] = _hide_registration_scores(date.get("alignment"))
    return bundle


def _one_or_many(rows: list):
    if not rows:
        return None
    if len(rows) == 1:
        return rows[0]
    return rows


def _hide_registration_scores(alignment):
    if isinstance(alignment, list):
        return [_hide_registration_scores(item) for item in alignment]
    if isinstance(alignment, dict):
        return {key: value for key, value in alignment.items() if key not in {"dice", "hd95_mm", "method"}}
    return alignment


def longitudinal_bundle(case_id: str) -> dict:
    """Dates, lesion centres and the evolution table for the viewer.

    A date is shown when this patient's follow-up kept it and its image is on
    disk. The person looking does not need their own annotation task for it.
    """
    folder = tracking_folder(case_id)
    path = folder / "tracking.json"
    if not path.is_file():
        raise LongitudinalError("Aucun suivi enregistré pour ce patient.")
    payload = json.loads(path.read_text(encoding="utf-8"))
    times = [str(time_id) for time_id in payload.get("times") or []]
    records = list(payload.get("lesions") or [])
    if _missing_registration(records):
        raise LongitudinalError("Le suivi enregistré n’a pas de position recalée.")
    timeline = {row["label"]: row for row in patient_timeline(case_id)}
    alignments: dict[str, list] = {}
    for item in payload.get("alignments") or []:
        if isinstance(item, dict) and item.get("time_id"):
            alignments.setdefault(str(item["time_id"]), []).append(item)
    seats: dict[tuple[str, int], str] = {}
    dates = []
    for time_id in times:
        row = timeline.get(time_id)
        if row is None or not os.path.isfile(row["image"]):
            continue
        geometry = _image_geometry(row["image"])
        labels = _read_labels(folder / f"{_safe_name(time_id)}.nii.gz")
        centers = lesion_centers(labels, geometry["origin_xyz"], geometry["spacing_xyz"], geometry["direction"]) if labels is not None else []
        recorded = [record for record in records if record.get("time_id") == time_id]
        if labels is not None:
            _remember_seats(seats, time_id, labels, row, geometry, recorded)
        by_id = {int(record["lesion_id"]): record for record in recorded}
        for center in centers:
            stored = by_id.get(center["lesion_id"]) or {}
            center["registered_z_mm"] = stored.get("registered_z_mm", center["z_mm"])
            center["status"] = stored.get("status")
            center["volume_cm3"] = stored.get("volume_cm3")
        dates.append({
            **geometry,
            "time_id": time_id,
            "shift_mm": registered_shift(centers),
            "lesions": centers,
            "alignment": _one_or_many(alignments.get(time_id) or []),
        })
    if not dates:
        raise LongitudinalError("Le suivi existe, mais aucune image de ces examens n’est disponible.")
    return {
        "baseline": payload.get("baseline") or dates[0]["time_id"],
        "dates": dates,
        "rows": evolution_rows(_with_seats(records, seats), [item["time_id"] for item in dates]),
    }


def number_mapping(known: set[int], source: int, target: int, *, swap: bool) -> dict[int, int]:
    """Rename one identity, or exchange it with another. The result is a permutation, never a merge."""
    if source < 1 or target < 1 or source > _MAX_LESION_NUMBER or target > _MAX_LESION_NUMBER:
        raise LongitudinalError(f"Le numéro doit être un entier entre 1 et {_MAX_LESION_NUMBER}.")
    if source not in known:
        raise LongitudinalError(f"Le numéro {source} n’est pas dans ce suivi.")
    if source == target:
        return {}
    if target in known and not swap:
        raise NumberSwapRequired(f"N{target} est déjà une lésion. Échanger N{source} et N{target} pour toutes les dates ?")
    if target in known:
        return {source: target, target: source}
    return {source: target}


def apply_id_map(labels: np.ndarray, mapping: dict[int, int]) -> np.ndarray:
    """Apply a permutation to label voxels. Each voxel is read from the original number."""
    if not mapping:
        return np.asarray(labels)
    source = np.asarray(labels)
    if source.size and int(source.max()) > _MAX_LESION_NUMBER:
        raise LongitudinalError("Un masque contient un numéro trop grand.")
    table = np.arange(_MAX_LESION_NUMBER + 1, dtype=np.uint16)
    for old, new in mapping.items():
        table[int(old)] = np.uint16(new)
    return table[source.astype(np.uint16, copy=False)]


def remap_records(records: list[dict], mapping: dict[int, int]) -> list[dict]:
    """Move every record and every parent or child reference with the same permutation."""
    if not mapping:
        return records
    remapped = []
    for record in records:
        item = dict(record)
        item["lesion_id"] = mapping.get(int(item["lesion_id"]), int(item["lesion_id"]))
        item["parent_ids"] = [mapping.get(int(value), int(value)) for value in item.get("parent_ids") or []]
        item["child_ids"] = [mapping.get(int(value), int(value)) for value in item.get("child_ids") or []]
        remapped.append(item)
    return remapped


def commit_number_change(folder, source: int, target: int, *, swap: bool) -> bool:
    """Rewrite tracking.json and every date mask. Returns True when two numbers were exchanged."""
    path = folder / "tracking.json"
    if not path.is_file():
        raise LongitudinalError("Aucun suivi enregistré pour ce patient.")
    payload = json.loads(path.read_text(encoding="utf-8"))
    records = list(payload.get("lesions") or [])
    known = {int(record["lesion_id"]) for record in records}
    loaded = []
    for time_id in _tracked_times(payload, records):
        label_path = folder / f"{_safe_name(time_id)}.nii.gz"
        if not label_path.is_file():
            continue
        image = sitk.ReadImage(str(label_path))
        array = np.rint(sitk.GetArrayFromImage(image)).astype(np.uint16)
        known.update(int(value) for value in np.unique(array) if int(value) > 0)
        loaded.append((label_path, image, array))
    mapping = number_mapping(known, int(source), int(target), swap=swap)
    if not mapping:
        return False
    payload["lesions"] = remap_records(records, mapping)
    payload["number_changes"] = [*list(payload.get("number_changes") or []), {
        "from": int(source), "to": int(target), "swapped": target in known and int(source) != int(target),
    }][-20:]
    pending = []
    try:
        for label_path, image, array in loaded:
            changed = sitk.GetImageFromArray(apply_id_map(array, mapping))
            changed.CopyInformation(image)
            temporary = label_path.with_name(f".{label_path.name}.renumber.nii.gz")
            sitk.WriteImage(changed, str(temporary), True)
            pending.append(temporary)
        temporary_json = folder / ".tracking.json.renumber"
        temporary_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        pending.append(temporary_json)
        for label_path, _image, _array in loaded:
            os.replace(label_path.with_name(f".{label_path.name}.renumber.nii.gz"), label_path)
        os.replace(temporary_json, path)
        pending.clear()
    finally:
        for temporary in pending:
            temporary.unlink(missing_ok=True)
    return bool(mapping.get(int(source)) == int(target) and mapping.get(int(target)) == int(source))


def renumber_lesion(case_id: str, source: int, target: int, *, swap: bool) -> dict:
    """Change one lesion number for the whole follow-up and return the viewer bundle."""
    if followup_running(case_id):
        raise LongitudinalError("Un calcul de suivi est en cours. Le numéro pourra être modifié quand il sera terminé.")
    swapped = commit_number_change(tracking_folder(case_id), source, target, swap=swap)
    bundle = longitudinal_bundle(case_id)
    bundle["renumber"] = {"from": int(source), "to": int(target), "swapped": swapped}
    return bundle


def _tracked_times(payload: dict, records: list[dict]) -> list[str]:
    times = [str(time_id) for time_id in payload.get("times") or []]
    if times:
        return times
    return sorted({str(record.get("time_id")) for record in records if record.get("time_id")})


def label_volume(case_id: str, time_id: str) -> np.ndarray:
    _timeline_row(case_id, time_id)
    folder = tracking_folder(case_id)
    labels = _read_labels(folder / f"{_safe_name(time_id)}.nii.gz")
    if labels is None:
        raise LongitudinalError("Le masque numéroté de cette date est introuvable.")
    return np.ascontiguousarray(labels.astype("<u2"))


def timeline_volume(case_id: str, time_id: str) -> np.ndarray:
    """CT of one follow-up date. The date must belong to this patient."""
    row = _timeline_row(case_id, time_id)
    if not os.path.isfile(row["image"]):
        raise LongitudinalError("L’image de cet examen est introuvable.")
    image = sitk.ReadImage(row["image"])
    return np.ascontiguousarray(sitk.GetArrayViewFromImage(image).astype("<f4", copy=False))


def _timeline_row(case_id: str, time_id: str) -> dict:
    row = {item["label"]: item for item in patient_timeline(case_id)}.get(time_id)
    if row is None:
        raise LongitudinalError("Cette date n’appartient pas à ce patient.")
    return row


def _missing_registration(records: list[dict]) -> bool:
    """Files written before the registered Z was stored cannot align different slice counts."""
    present = [record for record in records if record.get("volume_cm3")]
    return any("registered_z_mm" not in record for record in present)


def _image_geometry(path: str) -> dict:
    reader = sitk.ImageFileReader()
    reader.SetFileName(path)
    reader.ReadImageInformation()
    return {
        "size_xyz": [int(value) for value in reader.GetSize()],
        "spacing_xyz": [float(value) for value in reader.GetSpacing()],
        "origin_xyz": [float(value) for value in reader.GetOrigin()],
        "direction": [float(value) for value in reader.GetDirection()],
    }


def _read_labels(path) -> np.ndarray | None:
    if not path.is_file():
        return None
    array = sitk.GetArrayFromImage(sitk.ReadImage(str(path)))
    return np.rint(array).astype(np.uint16)
