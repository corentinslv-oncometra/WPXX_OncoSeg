from types import SimpleNamespace

import numpy as np
import SimpleITK as sitk

from app.services.lesion_followup import chosen_cases
from app.services.unigradicon_compare import (
    measure_warp, pairs_for_patient, register_command, warp_command, write_cancer_mask,
)


def _case(series: str, day: str = "1960-01-10"):
    return SimpleNamespace(
        id=series,
        project_id="project",
        patient_id="ACRIN-NSCLC-FDG-PET-001",
        modality="CT",
        created_at=None,
        source={
            "local_patient": "ACRIN-NSCLC-FDG-PET-001",
            "local_path": "TCIA_Data/acrin",
            "local_timepoint": f"TCIA_Data/acrin/ACRIN-001/{day}/{series}",
            "series_instance_uid": series,
        },
    )


def _volume(path, labels, spacing=(1.0, 1.0, 2.0)):
    image = sitk.GetImageFromArray(np.asarray(labels, dtype=np.uint8))
    image.SetSpacing(spacing)
    image.SetOrigin((0.0, 0.0, 0.0))
    path.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(image, str(path), True)
    return path


def test_the_followup_keeps_the_chest_series_for_a_day():
    chest = _case("2-CHEST ROUTINE")
    head = _case("2-CT Atten Cor Head In")
    kept = chosen_cases([head, chest], "Non-small Cell Lung Cancer")
    assert list(kept) == ["1960-01-10"]
    assert kept["1960-01-10"] is chest


def test_register_and_warp_commands_use_the_cancer_organ_masks():
    register = register_command(
        "unigradicon-register",
        fixed_image=_path("fixed.nii.gz"),
        moving_image=_path("moving.nii.gz"),
        fixed_mask=_path("fixed-organ.nii.gz"),
        moving_mask=_path("moving-organ.nii.gz"),
        transform=_path("transform.hdf5"),
        io_iterations="None",
    )
    assert "--fixed_modality" in register and register[register.index("--fixed_modality") + 1] == "ct"
    assert "--moving_modality" in register and register[register.index("--moving_modality") + 1] == "ct"
    assert "--input_masking" in register
    assert register[register.index("--io_iterations") + 1] == "None"
    assert register[register.index("--fixed_mask") + 1].endswith("fixed-organ.nii.gz")
    warp = warp_command(
        "unigradicon-warp",
        _path("fixed.nii.gz"),
        _path("organs.nii.gz"),
        _path("transform.hdf5"),
        _path("warped-organs.nii.gz"),
    )
    assert "--nearest_neighbor" in warp
    assert warp[warp.index("--moving") + 1].endswith("organs.nii.gz")


def test_the_cancer_mask_keeps_only_the_liver_on_the_ct_grid(tmp_path):
    labels = np.zeros((4, 6, 6), np.uint8)
    labels[:, 1:4, 1:4] = 5
    labels[0, 0, 0] = 1
    organs = _volume(tmp_path / "organs.nii.gz", labels)
    image = _volume(tmp_path / "image.nii.gz", np.zeros_like(labels))
    dest = tmp_path / "mask.nii.gz"
    write_cancer_mask(organs, image, "liver", dest)
    written = sitk.ReadImage(str(dest))
    array = sitk.GetArrayFromImage(written)
    source = sitk.ReadImage(str(image))
    assert set(np.unique(array)) == {0, 1}
    assert int(array.sum()) == int((labels == 5).sum())
    assert written.GetSpacing() == source.GetSpacing()
    assert written.GetOrigin() == source.GetOrigin()


def test_an_unmoved_organ_scores_a_perfect_overlap(tmp_path):
    labels = np.zeros((4, 6, 6), np.uint8)
    labels[:, 1:4, 1:4] = 5
    organs = _volume(tmp_path / "organs.nii.gz", labels)
    warped = _volume(tmp_path / "warped.nii.gz", labels)
    agreement = measure_warp(organs, warped, "liver")
    assert agreement is not None
    assert agreement.dice == 1
    assert agreement.hd95_mm == 0


def test_a_pair_without_a_kept_series_is_reported_and_not_launched():
    case = _case("2-CHEST ROUTINE", day="1960-01-10")
    tracking = {"alignments": [
        {"time_id": "1960-07-22", "fixed_time_id": "1960-01-10", "organ": "lung", "dice": 0.54, "hd95_mm": 83.2},
        {"time_id": "", "fixed_time_id": "1960-01-10", "organ": "lung"},
    ]}
    rows = pairs_for_patient("ACRIN-NSCLC-FDG-PET-001", "Non-small Cell Lung Cancer", [case], tracking)
    assert len(rows) == 1
    assert rows[0].pipeline_dice == 0.54
    assert rows[0].pipeline_hd95 == 83.2
    assert rows[0].problem
    assert not rows[0].ready


def _path(name: str):
    from pathlib import Path
    return Path(name)
