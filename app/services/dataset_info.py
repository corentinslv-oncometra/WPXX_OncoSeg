"""Points, registered pairs and file list shipped beside a local image folder.

The annotation viewer opens one resampled volume. These tables use the original
grid, so a point is moved onto the displayed image before it is painted.
"""

from __future__ import annotations

import csv
import re
import threading
import zipfile
import xml.etree.ElementTree as ET
from pathlib import Path

import numpy as np
import SimpleITK as sitk

from app.services.local_dicom_import import _is_volume, resolve_data_dir

_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_DATE = re.compile(r"\d{2}-\d{2}-\d{4}")
_LOCK = threading.Lock()
_CACHE: dict[tuple, dict] = {}
_POINT_RADIUS_MM = 4.0
_NEW = "#f5b042"
_PRESENT = "#a878e6"
_LUNG = "#5aa0be"
_FILE_LABELS = {
    "baseline_nii": "Scanner de départ",
    "baseline_resample_nii": "Scanner de départ rééchantillonné",
    "followup_nii": "Scanner de suivi",
    "followup_resample_nii": "Scanner de suivi rééchantillonné",
    "regbaseline_nii": "Départ déjà recalée",
    "pointannotation_nii": "Point de lésion",
    "lungsegmentation_b_nii_wholelung": "Poumon entier, départ",
    "lungsegmentation_fu_nii_wholelung": "Poumon entier, suivi",
    "lungsegmentation_b_nii_zip": "Poumon entier, départ (archive)",
    "lungsegmentation_fu_nii_zip": "Poumon entier, suivi (archive)",
}


def dataset_notes(source: dict, image_path: Path) -> dict:
    """Legend and whether a mask or a registered overlay can be drawn."""
    built = _build(source, image_path, registered=False)
    return built["notes"]


def dataset_mask(source: dict, image_path: Path) -> np.ndarray | None:
    """Label volume on the displayed grid. 1 new lesion, 2 already present, 3 lung."""
    return _build(source, image_path, registered=False)["mask"]


def dataset_registered(source: dict, image_path: Path) -> np.ndarray | None:
    """Lung-window bytes of the dataset registration, on the displayed grid."""
    return _build(source, image_path, registered=True)["registered"]


def _build(source: dict, image_path: Path, *, registered: bool) -> dict:
    image_path = Path(image_path)
    key = _cache_key(source, image_path)
    with _LOCK:
        built = _CACHE.get(key)
    if built is None:
        built = _assemble(source, image_path)
        with _LOCK:
            _CACHE[key] = built
    if registered and not built["registered_done"]:
        volume = _registered_volume(built.get("_registered_path"), image_path)
        with _LOCK:
            built["registered"] = volume
            built["registered_done"] = True
    return built


def _cache_key(source: dict, image_path: Path) -> tuple:
    stamp = image_path.stat().st_mtime_ns if image_path.is_file() else 0
    tables = _table_stamps(source)
    return (
        str(source.get("local_path") or ""),
        str(source.get("local_patient") or ""),
        str(source.get("local_timepoint") or ""),
        str(image_path),
        stamp,
        tables,
    )


def _table_stamps(source: dict) -> tuple:
    try:
        root = resolve_data_dir(str(source.get("local_path") or ""))
    except ValueError:
        return (0, 0, 0)
    study_name = _study_name(str(source.get("local_timepoint") or ""), root)
    patient_dir = _patient_dir(root, str(source.get("local_patient") or ""), study_name)
    stamps = []
    for pattern in ("*pointannotations*.xlsx", "*regpairs*.xlsx", "transferlist*.csv"):
        found = _find_up(patient_dir, pattern)
        stamps.append(found.stat().st_mtime_ns if found else 0)
    return tuple(stamps)


def _assemble(source: dict, image_path: Path) -> dict:
    empty = _empty("Aucune information de dataset pour cet examen.")
    patient = str(source.get("local_patient") or "")
    timepoint = str(source.get("local_timepoint") or "")
    if not patient or not timepoint or not image_path.is_file():
        return empty
    try:
        root = resolve_data_dir(str(source.get("local_path") or ""))
    except ValueError:
        return empty
    study_name = _study_name(timepoint, root)
    patient_dir = _patient_dir(root, patient, study_name)
    images_root = patient_dir.parent if patient_dir.name == patient else _images_root(root, patient, study_name)
    study_dir = _study_dir(patient_dir, root, study_name)
    tables = _tables(patient_dir)
    pairs = [row for row in tables["pairs"] if row.get("pid") == patient]
    points = [row for row in tables["points"] if row.get("pid") == patient]
    files = [row for row in tables["files"] if row.get("pid") == patient]
    if not pairs and not points and not files:
        return empty
    role, pair = _role(patient, study_name, pairs, files)
    displayed = sitk.ReadImage(str(image_path))
    geometry = _geometry(study_dir)
    placed, mask = _paint_points(displayed, geometry, study_dir, points, role, pair, files, study_name)
    if study_dir is not None:
        _paint_lung(mask, displayed, images_root, files, study_name)
    legend = _legend(role, pair, pairs, points, files, study_name, placed)
    has_mask = bool(mask is not None and int(mask.max()) > 0)
    registered_path = _registered_file(images_root, pair) if role == "followup" else None
    return {
        "notes": {
            "available": True,
            "mask": has_mask,
            "registration": registered_path is not None,
            "points": placed,
            "legend": legend,
        },
        "mask": mask if has_mask else None,
        "registered": None,
        "registered_done": registered_path is None,
        "_registered_path": registered_path,
    }


def _empty(text: str) -> dict:
    return {
        "notes": {"available": False, "mask": False, "registration": False, "points": [], "legend": [
            {"label": "Points", "text": text, "color": ""},
        ]},
        "mask": None,
        "registered": None,
        "registered_done": True,
    }


def _study_name(timepoint: str, root: Path) -> str:
    for part in Path(timepoint).parts:
        if _DATE.match(part):
            return part
    if _DATE.match(root.name):
        return root.name
    return ""


def _patient_dir(root: Path, patient: str, study_name: str) -> Path:
    if (root / patient).is_dir():
        return root / patient
    if root.name == patient:
        return root
    if study_name and root.name == study_name and root.parent.name == patient:
        return root.parent
    return root


def _images_root(root: Path, patient: str, study_name: str) -> Path:
    if (root / patient).is_dir():
        return root
    if root.name == patient:
        return root.parent
    if study_name and root.name == study_name and root.parent.name == patient:
        return root.parent.parent
    return root


def _study_dir(patient_dir: Path, root: Path, study_name: str) -> Path | None:
    if study_name and (patient_dir / study_name).is_dir():
        return patient_dir / study_name
    if study_name and root.name == study_name:
        return root
    return None


def _tables(start: Path) -> dict:
    point_file = _find_up(start, "*pointannotations*.xlsx")
    pair_file = _find_up(start, "*regpairs*.xlsx")
    list_file = _find_up(start, "transferlist*.csv")
    return {
        "points": _xlsx_rows(point_file) if point_file else [],
        "pairs": _xlsx_rows(pair_file) if pair_file else [],
        "files": _csv_rows(list_file) if list_file else [],
    }


def _find_up(start: Path, pattern: str) -> Path | None:
    current = start if start.is_dir() else start.parent
    for _ in range(8):
        matches = sorted(path for path in current.glob(pattern) if path.is_file())
        if matches:
            return matches[0]
        if current.parent == current:
            return None
        current = current.parent
    return None


def _role(patient: str, study_name: str, pairs: list[dict], files: list[dict]) -> tuple[str, dict | None]:
    for pair in pairs:
        follow = _slash(pair.get("path_fu"))
        baseline = _slash(pair.get("path_b"))
        if study_name and study_name in follow:
            return "followup", pair
        if study_name and study_name in baseline:
            return "baseline", pair
    for row in files:
        if not study_name or study_name not in _slash(row.get("fpath_orig")) and study_name not in _slash(row.get("fpath_abbrev")):
            continue
        description = row.get("description") or ""
        if description.startswith("followup"):
            return "followup", None
        if description.startswith("baseline"):
            return "baseline", None
    return "unknown", None


def _geometry(study_dir: Path | None):
    if study_dir is None:
        return None
    volumes = [path for path in study_dir.iterdir() if _is_volume(path)]
    if not volumes:
        return None
    native = max(volumes, key=lambda path: path.stat().st_size)
    try:
        return sitk.ReadImage(str(native))
    except (OSError, RuntimeError):
        return None


def _paint_points(displayed, geometry, study_dir, points, role, pair, files, study_name):
    size = displayed.GetSize()
    mask = np.zeros(tuple(reversed(size)), np.uint8)
    if role != "followup":
        return [], mask
    year = str((pair or {}).get("study_yr") or _followup_year(files, study_name))
    placed = []
    for row in points:
        if year and str(row.get("study_yr") or "") != year:
            continue
        number = str(row.get("sct_ab_num") or "")
        kind = "present" if str(row.get("pseudo_nl") or "") == "1" else "new"
        image, index = _point_index(study_dir, number, row, geometry)
        ijk = None
        if image is not None and index is not None:
            ijk = _on_display(displayed, image, index)
            if ijk is not None:
                _paint_sphere(mask, displayed, ijk, 2 if kind == "present" else 1)
        placed.append({
            "number": number,
            "year": str(row.get("study_yr") or ""),
            "kind": kind,
            "color": _PRESENT if kind == "present" else _NEW,
            "ijk": [int(round(value)) for value in ijk] if ijk is not None else None,
            "text": _point_text(row, ijk is not None),
        })
    return placed, mask


def _followup_year(files: list[dict], study_name: str) -> str:
    for row in files:
        if study_name and study_name in _slash(row.get("fpath_orig")) and (row.get("description") or "").startswith("followup"):
            return str(row.get("study_yr") or "")
    return ""


def _point_index(study_dir, number, row, geometry):
    point_image = _read_point(study_dir, number)
    if point_image is not None:
        array = sitk.GetArrayFromImage(point_image)
        hits = np.argwhere(array > 0)
        if len(hits):
            mean = hits.mean(axis=0)
            return point_image, (float(mean[2]), float(mean[1]), float(mean[0]))
    if geometry is None:
        return None, None
    try:
        index = (float(row["coord_x_pre"]), float(row["coord_y_pre"]), float(row["coord_z_pre"]))
    except (KeyError, TypeError, ValueError):
        return None, None
    return geometry, index


def _read_point(study_dir: Path | None, number: str):
    if study_dir is None or not number:
        return None
    for name in (f"point_{number}.nii.gz", f"point_{number}.nii"):
        path = study_dir / name
        if not path.is_file():
            continue
        try:
            return sitk.ReadImage(str(path))
        except (OSError, RuntimeError):
            return None
    return None


def _on_display(displayed, source, index):
    physical = source.TransformContinuousIndexToPhysicalPoint(index)
    continuous = displayed.TransformPhysicalPointToContinuousIndex(physical)
    size = displayed.GetSize()
    if any(value < -0.5 or value > size[axis] - 0.5 for axis, value in enumerate(continuous)):
        return None
    return continuous


def _paint_sphere(mask: np.ndarray, displayed, center, label: int) -> None:
    spacing = np.array(displayed.GetSpacing(), dtype=float)
    center = np.array(center, dtype=float)
    radius = np.ceil(_POINT_RADIUS_MM / spacing).astype(int) + 1
    size = np.array(displayed.GetSize(), dtype=int)
    low = np.maximum(np.floor(center - radius).astype(int), 0)
    high = np.minimum(np.ceil(center + radius).astype(int), size - 1)
    for z in range(int(low[2]), int(high[2]) + 1):
        for y in range(int(low[1]), int(high[1]) + 1):
            for x in range(int(low[0]), int(high[0]) + 1):
                delta = (np.array([x, y, z], dtype=float) - center) * spacing
                if float(np.dot(delta, delta)) <= _POINT_RADIUS_MM * _POINT_RADIUS_MM:
                    mask[z, y, x] = label


def _paint_lung(mask, displayed, images_root: Path, files: list[dict], study_name: str) -> None:
    for row in files:
        description = row.get("description") or ""
        if "lungsegmentation" not in description or description.endswith("zip"):
            continue
        path = _slash(row.get("fpath_orig"))
        if study_name and study_name not in path:
            continue
        candidate = images_root / path
        if not candidate.is_file() or not _is_volume(candidate):
            continue
        try:
            labels = sitk.Resample(sitk.ReadImage(str(candidate)), displayed, sitk.Transform(), sitk.sitkNearestNeighbor, 0, sitk.sitkUInt8)
        except (OSError, RuntimeError):
            continue
        lung = sitk.GetArrayFromImage(labels) > 0
        mask[(lung) & (mask == 0)] = 3
        return


def _registered_file(images_root: Path, pair: dict | None) -> Path | None:
    if not pair:
        return None
    folder = images_root / _slash(pair.get("regoutdir"))
    if not folder.is_dir():
        return None
    volumes = [path for path in folder.iterdir() if _is_volume(path)]
    if not volumes:
        return None
    return max(volumes, key=lambda path: path.stat().st_size)


def _registered_volume(path: Path | None, image_path: Path) -> np.ndarray | None:
    if path is None or not path.is_file():
        return None
    try:
        displayed = sitk.ReadImage(str(image_path))
        moving = sitk.ReadImage(str(path))
        aligned = sitk.Resample(moving, displayed, sitk.Transform(), sitk.sitkLinear, -1024, sitk.sitkFloat32)
    except (OSError, RuntimeError):
        return None
    array = sitk.GetArrayFromImage(aligned)
    scaled = np.clip((array - (-1350.0)) / 1500.0, 0, 1)
    return np.ascontiguousarray((scaled * 255).astype(np.uint8))


def _legend(role, pair, pairs, points, files, study_name, placed) -> list[dict]:
    lines = [{"label": "Examen", "text": _role_text(role), "color": ""}]
    shown = {(item["number"], item["year"]) for item in placed}
    for item in placed:
        lines.append({"label": f"Lésion {item['number']}", "text": item["text"], "color": item["color"]})
    for row in points:
        number = str(row.get("sct_ab_num") or "")
        year = str(row.get("study_yr") or "")
        if (number, year) in shown:
            continue
        lines.append({"label": f"Lésion {number}", "text": _point_text(row, False) + " Elle est annotée sur un autre examen.", "color": ""})
    if pair:
        lines.extend(_pair_lines(pair))
    for other in pairs:
        if pair and _slash(other.get("path_fu")) == _slash(pair.get("path_fu")):
            continue
        lines.append({"label": "Autre paire", "text": _pair_summary(other), "color": ""})
    here, elsewhere = [], []
    for row in files:
        text = _file_text(row)
        path = _slash(row.get("fpath_orig")) + _slash(row.get("fpath_abbrev"))
        target = here if study_name and study_name in path else elsewhere
        if pair and _slash(pair.get("regoutdir")) and _slash(pair.get("regoutdir")) in path:
            target = here
        target.append({"label": "Fichier", "text": text, "color": ""})
    return lines + here + elsewhere


def _role_text(role: str) -> str:
    if role == "followup":
        return "Suivi. Les points de lésion de cette visite sont dessinés sur le scanner."
    if role == "baseline":
        return "Départ. Les points sont annotés sur le suivi, pas sur ce scanner."
    return "Cette visite n’est pas dans une paire du dataset. Les points ne sont pas dessinés."


def _point_text(row: dict, placed: bool) -> str:
    kind = "Déjà présente au départ" if str(row.get("pseudo_nl") or "") == "1" else "Nouvelle, absente au départ"
    coords = _coords(row)
    place = "Posée sur le volume affiché." if placed else "Non posée sur ce volume."
    return f"Année {row.get('study_yr') or '—'} · {kind} · {coords} · {place}"


def _coords(row: dict) -> str:
    def value(name):
        text = str(row.get(name) or "").strip()
        return text or "—"
    return (
        f"pixels ({value('coord_x_pre')}, {value('coord_y_pre')}, {value('coord_z_pre')}) · "
        f"coupe {value('coord_z_pre')} · normalisé ({value('norm_x')}, {value('norm_y')}, {value('norm_z')})"
    )


def _pair_lines(pair: dict) -> list[dict]:
    follow = _date_of(pair.get("path_fu")) or "suivi"
    baseline = _date_of(pair.get("path_b")) or "départ"
    summary = (
        f"Suivi {follow} (année {pair.get('study_yr') or '—'}) · "
        f"départ {baseline} (année {pair.get('study_yr_b') or '—'}) · "
        f"dossier {pair.get('regoutdir') or '—'}"
    )
    details = (
        f"Suivi {pair.get('path_fu') or '—'} · étude {pair.get('StudyInstanceUID_fu') or '—'} · "
        f"série {pair.get('SeriesInstanceUID_fu') or '—'} · "
        f"départ {pair.get('path_b') or '—'} · étude {pair.get('StudyInstanceUID_b') or '—'} · "
        f"série {pair.get('SeriesInstanceUID_b') or '—'}"
    )
    return [
        {"label": "Paire", "text": summary, "color": ""},
        {"label": "Identifiants", "text": details, "color": ""},
    ]


def _pair_summary(pair: dict) -> str:
    return (
        f"{_date_of(pair.get('path_b')) or 'départ'} vers {_date_of(pair.get('path_fu')) or 'suivi'} · "
        f"{pair.get('regoutdir') or '—'}"
    )


def _file_text(row: dict) -> str:
    description = row.get("description") or "fichier"
    label = _FILE_LABELS.get(description, description)
    present = "présent" if str(row.get("fileexists") or "").lower() == "true" else "absent du transfert"
    return (
        f"{label} · année {row.get('study_yr') or '—'} · {present} · "
        f"{row.get('fpath_abbrev') or row.get('fpath_orig') or '—'} · "
        f"étude {row.get('StudyInstanceUID') or '—'} · série {row.get('SeriesInstanceUID') or '—'}"
    )


def _date_of(path) -> str:
    for part in _slash(path).split("/"):
        if _DATE.match(part):
            return part[:10]
    return ""


def _slash(value) -> str:
    return str(value or "").replace("\\", "/")


def _csv_rows(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8-sig") as handle:
        return [{key: (value or "").strip() for key, value in row.items()} for row in csv.DictReader(handle)]


def _xlsx_rows(path: Path) -> list[dict]:
    with zipfile.ZipFile(path) as package:
        shared = _shared_strings(package)
        sheets = sorted(name for name in package.namelist() if name.startswith("xl/worksheets/sheet"))
        for name in sheets:
            rows = _sheet_rows(package.read(name), shared)
            if not rows:
                continue
            header = [cell.strip() for cell in rows[0]]
            if "pid" not in header:
                continue
            parsed = []
            width = len(header)
            for raw in rows[1:]:
                values = {header[index]: raw[index].strip() if index < len(raw) else "" for index in range(width)}
                if any(values.values()):
                    parsed.append(values)
            return parsed
    return []


def _shared_strings(package: zipfile.ZipFile) -> list[str]:
    if "xl/sharedStrings.xml" not in package.namelist():
        return []
    root = ET.fromstring(package.read("xl/sharedStrings.xml"))
    strings = []
    for item in root.findall(f"{{{_NS}}}si"):
        strings.append("".join((node.text or "") for node in item.iter(f"{{{_NS}}}t")))
    return strings


def _sheet_rows(payload: bytes, shared: list[str]) -> list[list[str]]:
    root = ET.fromstring(payload)
    rows: dict[int, dict[int, str]] = {}
    for cell in root.iter(f"{{{_NS}}}c"):
        ref = cell.attrib.get("r", "")
        column, row = _cell_ref(ref)
        if row is None:
            continue
        node = cell.find(f"{{{_NS}}}v")
        if node is None or node.text is None:
            value = ""
        elif cell.attrib.get("t") == "s":
            value = shared[int(node.text)]
        else:
            value = node.text
        rows.setdefault(row, {})[column] = value
    if not rows:
        return []
    width = max(max(columns) for columns in rows.values()) + 1
    return [[rows[index].get(column, "") for column in range(width)] for index in sorted(rows)]


def _cell_ref(ref: str) -> tuple[int, int | None]:
    letters = "".join(character for character in ref if character.isalpha())
    digits = "".join(character for character in ref if character.isdigit())
    if not letters or not digits:
        return 0, None
    column = 0
    for character in letters:
        column = column * 26 + (ord(character.upper()) - 64)
    return column - 1, int(digits)
