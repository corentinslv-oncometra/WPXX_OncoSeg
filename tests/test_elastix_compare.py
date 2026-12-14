from pathlib import Path

import numpy as np
import SimpleITK as sitk

from app.services.elastix_compare import (
    AFFINE_PARAMETERS, BSPLINE_PARAMETERS, elastix_command, label_resample_parameters, organs_holding_lesions,
    transformix_command,
)


def test_elastix_registers_inside_the_cancer_organ_masks():
    command = elastix_command(
        Path("elastix"),
        Path("fixed.nii.gz"),
        Path("moving.nii.gz"),
        Path("fixed-organ.nii.gz"),
        Path("moving-organ.nii.gz"),
        Path("affine.txt"),
        Path("bspline.txt"),
        Path("out"),
    )
    assert command[command.index("-fMask") + 1].endswith("fixed-organ.nii.gz")
    assert command[command.index("-mMask") + 1].endswith("moving-organ.nii.gz")
    assert command[command.index("-f") + 1].endswith("fixed.nii.gz")
    assert command[command.index("-m") + 1].endswith("moving.nii.gz")
    stages = [command[index + 1] for index, item in enumerate(command) if item == "-p"]
    assert [Path(stage).name for stage in stages] == ["affine.txt", "bspline.txt"]
    assert '(ErodeMask "false")' in AFFINE_PARAMETERS
    assert '(Transform "AffineTransform")' in AFFINE_PARAMETERS
    assert '(Transform "BSplineTransform")' in BSPLINE_PARAMETERS
    assert '(AutomaticTransformInitialization "true")' in AFFINE_PARAMETERS
    assert '(AutomaticTransformInitialization "false")' in BSPLINE_PARAMETERS


def _volume(path: Path, values: np.ndarray) -> None:
    image = sitk.GetImageFromArray(np.asarray(values))
    image.SetSpacing((1.0, 1.0, 1.0))
    path.parent.mkdir(parents=True, exist_ok=True)
    sitk.WriteImage(image, str(path))


def test_elastix_keeps_only_the_organs_that_contain_a_lesion(tmp_path):
    organs = np.zeros((8, 4, 4), np.uint8)
    organs[:4] = 5
    organs[4:] = 3
    lesions = np.zeros(organs.shape, np.uint8)
    lesions[1, 1, 1] = 1
    lesions[6, 1, 1] = 2
    organs_path = tmp_path / "organs.nii.gz"
    lesions_path = tmp_path / "lesions.nii.gz"
    _volume(organs_path, organs)
    _volume(lesions_path, lesions)
    assert organs_holding_lesions(organs_path, lesions_path, "liver") == ["kidney_left", "liver"]
    shared = np.zeros(organs.shape, np.uint8)
    shared[:5, 1, 1] = 1
    _volume(lesions_path, shared)
    assert organs_holding_lesions(organs_path, lesions_path, "lung") == ["liver"]
    assert organs_holding_lesions(organs_path, tmp_path / "missing.nii.gz", "liver") == ["liver"]


def test_the_label_resample_uses_nearest_neighbour():
    adapted = label_resample_parameters('(FinalBSplineInterpolationOrder 3)\n(ResultImagePixelType "float")\n')
    assert "(FinalBSplineInterpolationOrder 0)" in adapted
    assert '(ResultImagePixelType "short")' in adapted
    assert '(ResultImageFormat "nii.gz")' in adapted
    warp = transformix_command(Path("transformix"), Path("organs.nii.gz"), Path("labels-transform.txt"), Path("warp"))
    assert warp[warp.index("-in") + 1].endswith("organs.nii.gz")
    assert warp[warp.index("-tp") + 1].endswith("labels-transform.txt")
