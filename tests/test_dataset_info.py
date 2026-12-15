"""Dataset points land on the displayed grid, not on the original voxel index."""

import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import numpy as np
import SimpleITK as sitk

from app.services.dataset_info import dataset_mask, dataset_notes, dataset_registered


def _xlsx(path: Path, rows: list[list[str]]) -> None:
    strings: list[str] = []
    index: dict[str, int] = {}

    def sid(value: str) -> int:
        if value not in index:
            index[value] = len(strings)
            strings.append(value)
        return index[value]

    body = []
    for row_index, row in enumerate(rows, start=1):
        cells = []
        for column, value in enumerate(row):
            letter = chr(65 + column)
            cells.append(f'<c r="{letter}{row_index}" t="s"><v>{sid(value)}</v></c>')
        body.append(f'<row r="{row_index}">{"".join(cells)}</row>')
    shared = "".join(f"<si><t>{escape(value)}</t></si>" for value in strings)
    with zipfile.ZipFile(path, "w") as package:
        package.writestr("xl/sharedStrings.xml",
                         f'<?xml version="1.0"?><sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">{shared}</sst>')
        package.writestr("xl/worksheets/sheet1.xml",
                         '<?xml version="1.0"?><worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                         f"<sheetData>{''.join(body)}</sheetData></worksheet>")


def _image(path: Path, size, spacing, value=0):
    array = np.full(tuple(reversed(size)), value, np.float32)
    image = sitk.GetImageFromArray(array)
    image.SetSpacing(spacing)
    path.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(image, str(path))
    return image


def _collection(tmp_path: Path):
    patient = tmp_path / "217385"
    study = patient / "01-02-2000-VISIT"
    native = _image(study / "ct.nii.gz", (4, 4, 4), (2, 2, 2))
    point = sitk.Image(native)
    point_array = sitk.GetArrayFromImage(point)
    point_array[3, 2, 1] = 1
    point = sitk.GetImageFromArray(point_array)
    point.CopyInformation(native)
    sitk.WriteImage(point, str(study / "point_2.nii.gz"))
    present = sitk.Image(native)
    present_array = sitk.GetArrayFromImage(present)
    present_array[0, 0, 0] = 1
    present = sitk.GetImageFromArray(present_array)
    present.CopyInformation(native)
    sitk.WriteImage(present, str(study / "point_4.nii.gz"))
    lung = sitk.GetImageFromArray(np.ones((4, 4, 4), np.uint8))
    lung.CopyInformation(native)
    sitk.WriteImage(lung, str(study / "lung.nii.gz"))
    _image(patient / "01-02-1999-VISIT" / "ct.nii.gz", (4, 4, 4), (2, 2, 2))
    _image(patient / "register_Byr0_FUyr1" / "warped.nii.gz", (4, 4, 4), (2, 2, 2), value=100)
    display = study / "resampled" / "display.nii.gz"
    _image(display, (8, 8, 8), (1, 1, 1))
    _xlsx(tmp_path / "cohort_pointannotations.xlsx", [
        ["pid", "study_yr", "sct_ab_num", "norm_x", "norm_y", "norm_z", "coord_x_pre", "coord_y_pre", "coord_z_pre", "pseudo_nl"],
        ["217385", "1", "2", "0.25", "0.50", "0.75", "1", "2", "3", "0"],
        ["217385", "1", "4", "0", "0", "0", "0", "0", "0", "1"],
        ["217385", "2", "1", "0.1", "0.1", "0.1", "1", "1", "1", "0"],
    ])
    _xlsx(tmp_path / "cohort_regpairs.xlsx", [
        ["pid", "path_fu", "study_yr", "StudyInstanceUID_fu", "SeriesInstanceUID_fu", "path_b", "study_yr_b", "StudyInstanceUID_b", "SeriesInstanceUID_b", "regoutdir"],
        ["217385", "217385/01-02-2000-VISIT/series", "1", "1.2.fu", "1.2.fu.series", "217385/01-02-1999-VISIT/series", "0", "1.2.b", "1.2.b.series", "217385/register_Byr0_FUyr1"],
    ])
    (tmp_path / "transferlist_demo.csv").write_text(
        "pid,study_yr,fpath_orig,fpath_abbrev,description,StudyInstanceUID,SeriesInstanceUID,fileexists\n"
        "217385,1,217385/01-02-2000-VISIT/ct.nii.gz,217385/01-02-2000-VISIT/ct.nii.gz,followup_nii,1.2.fu,1.2.fu.series,True\n"
        "217385,1,217385/01-02-2000-VISIT/lung.nii.gz,217385/01-02-2000-VISIT/lung.nii.gz,lungsegmentation_fu_nii_wholelung,,,True\n",
        encoding="utf-8",
    )
    return display


def _source(tmp_path: Path, timepoint: str) -> dict:
    return {"local_path": str(tmp_path), "local_patient": "217385", "local_timepoint": timepoint}


def test_a_follow_up_point_is_moved_onto_the_displayed_grid(tmp_path):
    display = _collection(tmp_path)
    source = _source(tmp_path, "217385/01-02-2000-VISIT/resampled/display.nii.gz")
    notes = dataset_notes(source, display)
    assert notes["available"] is True and notes["mask"] is True and notes["registration"] is True
    numbers = {item["number"]: item for item in notes["points"]}
    assert numbers["2"]["ijk"] == [2, 4, 6] and numbers["2"]["kind"] == "new"
    assert numbers["4"]["kind"] == "present"
    assert any("1.2.fu" in line["text"] for line in notes["legend"])
    assert any("Autre" in line["label"] or "année 2" in line["text"].lower() or "Année 2" in line["text"] for line in notes["legend"])
    mask = dataset_mask(source, display)
    assert mask[6, 4, 2] == 1
    assert mask[0, 0, 0] == 2
    assert 3 in mask
    registered = dataset_registered(source, display)
    assert registered.shape == (8, 8, 8) and int(registered.max()) > 0


def test_a_baseline_exam_keeps_the_points_off_the_image(tmp_path):
    _collection(tmp_path)
    image = tmp_path / "217385" / "01-02-1999-VISIT" / "ct.nii.gz"
    notes = dataset_notes(_source(tmp_path, "217385/01-02-1999-VISIT/ct.nii.gz"), image)
    assert notes["mask"] is False and notes["registration"] is False
    assert "pas sur ce scanner" in notes["legend"][0]["text"]
    assert dataset_mask(_source(tmp_path, "217385/01-02-1999-VISIT/ct.nii.gz"), image) is None


def test_an_exam_without_dataset_tables_says_so(tmp_path):
    image = tmp_path / "case" / "image.nii.gz"
    _image(image, (2, 2, 2), (1, 1, 1))
    notes = dataset_notes({"local_path": str(tmp_path / "case"), "local_patient": "9", "local_timepoint": "image.nii.gz"}, image)
    assert notes["available"] is False
    assert notes["legend"][0]["text"] == "Aucune information de dataset pour cet examen."
