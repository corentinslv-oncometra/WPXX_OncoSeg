"""Score one saved follow-up pair with elastix. Suivre does not call this.

Each organ that contains a lesion is registered on its own: affine, then
B-spline, inside that organ's masks. The organ labels are resampled with
nearest neighbour and scored by the same Dice and HD95 as the pipeline and
uniGradICON. tracking.json is left untouched.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import numpy as np
import SimpleITK as sitk

from app.services.exam_autoseg import mask_matches_image
from app.services.lesion_tracking import OrganAgreement, split_lesions_by_organ
from app.services.unigradicon_compare import SavedPair, measure_warp, write_cancer_mask

_COMMON = """
(FixedInternalImagePixelType "float")
(MovingInternalImagePixelType "float")
(UseDirectionCosines "true")
(Registration "MultiResolutionRegistration")
(Interpolator "BSplineInterpolator")
(ResampleInterpolator "FinalBSplineInterpolator")
(Resampler "DefaultResampler")
(FixedImagePyramid "FixedSmoothingImagePyramid")
(MovingImagePyramid "MovingSmoothingImagePyramid")
(Optimizer "AdaptiveStochasticGradientDescent")
(Metric "AdvancedMattesMutualInformation")
(NumberOfHistogramBins 32)
(NumberOfResolutions 4)
(ImagePyramidSchedule 8 8 8  4 4 4  2 2 2  1 1 1)
(MaximumNumberOfIterations 300)
(NumberOfSpatialSamples 4096)
(NewSamplesEveryIteration "true")
(ImageSampler "RandomCoordinate")
(CheckNumberOfSamples "true")
(RequiredRatioOfValidSamples 0.01)
(MaximumNumberOfSamplingAttempts 32)
(ErodeMask "false")
(HowToCombineTransforms "Compose")
(AutomaticScalesEstimation "true")
(BSplineInterpolationOrder 1)
(FinalBSplineInterpolationOrder 3)
(DefaultPixelValue 0)
(WriteResultImage "false")
(ResultImagePixelType "float")
(ResultImageFormat "nii.gz")
(CompressResultImage "true")
""".strip() + "\n"

AFFINE_PARAMETERS = _COMMON + """
(Transform "AffineTransform")
(AutomaticTransformInitialization "true")
(AutomaticTransformInitializationMethod "CenterOfGravity")
""".strip() + "\n"

BSPLINE_PARAMETERS = _COMMON + """
(Transform "BSplineTransform")
(AutomaticTransformInitialization "false")
(FinalGridSpacingInPhysicalUnits 20)
(GridSpacingSchedule 8 4 2 1)
""".strip() + "\n"


def elastix_command(
    executable: Path,
    fixed_image: Path,
    moving_image: Path,
    fixed_mask: Path,
    moving_mask: Path,
    affine: Path,
    bspline: Path,
    output: Path,
) -> list[str]:
    """Register the moving CT onto the fixed CT, sampling inside both organ masks."""
    return [
        str(executable),
        "-f", str(fixed_image),
        "-m", str(moving_image),
        "-fMask", str(fixed_mask),
        "-mMask", str(moving_mask),
        "-p", str(affine),
        "-p", str(bspline),
        "-out", str(output),
    ]


def transformix_command(executable: Path, moving_organs: Path, transform: Path, output: Path) -> list[str]:
    """Apply one transform file. The file decides the interpolator."""
    return [
        str(executable),
        "-in", str(moving_organs),
        "-tp", str(transform),
        "-out", str(output),
    ]


def replace_parameter(text: str, name: str, value: str) -> str:
    """Replace one elastix parameter, or append it when the file does not contain it."""
    prefix = f"({name} "
    lines = []
    found = False
    for line in text.splitlines():
        if line.strip().startswith(prefix):
            lines.append(f"({name} {value})")
            found = True
        else:
            lines.append(line)
    if not found:
        lines.append(f"({name} {value})")
    return "\n".join(lines) + "\n"


def label_resample_parameters(text: str) -> str:
    """Nearest neighbour and integer pixels, so organ labels stay labels."""
    text = replace_parameter(text, "FinalBSplineInterpolationOrder", "0")
    text = replace_parameter(text, "ResultImagePixelType", '"short"')
    text = replace_parameter(text, "ResultImageFormat", '"nii.gz"')
    text = replace_parameter(text, "CompressResultImage", '"true"')
    text = replace_parameter(text, "DefaultPixelValue", "0")
    return text


def default_executable(name: str) -> Path:
    env = os.environ.get(f"ONCOMETRA_ELASTIX_{name.upper()}")
    if env:
        return Path(env)
    suffix = ".exe" if os.name == "nt" else ""
    return Path(__file__).resolve().parents[2] / "tools" / "elastix" / "5.3.1" / f"{name}{suffix}"


def organs_holding_lesions(organs_path: Path | None, lesions_path: Path | None, fallback: str) -> list[str]:
    """Organs that contain a moving lesion. A missing lesion mask keeps the stored organ."""
    if organs_path is None or lesions_path is None or not lesions_path.is_file():
        return [fallback] if fallback else []
    organs = sitk.ReadImage(str(organs_path))
    lesions = sitk.ReadImage(str(lesions_path))
    if not mask_matches_image(organs, lesions):
        return [fallback] if fallback else []
    groups = split_lesions_by_organ(
        np.rint(sitk.GetArrayFromImage(lesions)).astype(np.uint16),
        np.rint(sitk.GetArrayFromImage(organs)).astype(np.int32),
        fallback,
    )
    chosen = sorted(groups)
    if chosen:
        return chosen
    return [fallback] if fallback else []


def compare_pair(
    pair: SavedPair, elastix: Path, transformix: Path, folder: Path, timeout: int,
    force: bool = False, organ: str = "",
) -> OrganAgreement | None:
    """Warp one organ with elastix and measure it. An existing warp of that organ is reused."""
    chosen = organ or pair.organ
    if not pair.ready:
        raise OSError(pair.problem or "Paire incomplète.")
    folder.mkdir(parents=True, exist_ok=True)
    warped = folder / "warped-organs.nii.gz"
    if force or not warped.is_file():
        fixed_mask = folder / "fixed-organ.nii.gz"
        moving_mask = folder / "moving-organ.nii.gz"
        write_cancer_mask(pair.fixed_organs, pair.fixed_image, chosen, fixed_mask)
        write_cancer_mask(pair.moving_organs, pair.moving_image, chosen, moving_mask)
        affine = folder / "affine.txt"
        bspline = folder / "bspline.txt"
        affine.write_text(AFFINE_PARAMETERS, encoding="utf-8")
        bspline.write_text(BSPLINE_PARAMETERS, encoding="utf-8")
        registration = folder / "registration"
        registration.mkdir(parents=True, exist_ok=True)
        _run(elastix_command(
            elastix, pair.fixed_image, pair.moving_image, fixed_mask, moving_mask, affine, bspline, registration,
        ), timeout, elastix.parent, registration / "elastix.log")
        transform = _last_transform(registration)
        labels = registration / "labels-transform.txt"
        labels.write_text(label_resample_parameters(transform.read_text(encoding="utf-8")), encoding="utf-8")
        warp_dir = folder / "warp"
        warp_dir.mkdir(parents=True, exist_ok=True)
        _run(transformix_command(transformix, pair.moving_organs, labels, warp_dir), timeout, transformix.parent, warp_dir / "transformix.log")
        produced = _result_image(warp_dir)
        produced.replace(warped)
    return measure_warp(pair.fixed_organs, warped, chosen)


def _last_transform(folder: Path) -> Path:
    found = sorted(folder.glob("TransformParameters.*.txt"), key=lambda path: path.name)
    if not found:
        raise OSError("elastix n’a pas écrit de transformation.")
    return found[-1]


def _result_image(folder: Path) -> Path:
    for name in ("result.nii.gz", "result.nii", "result.mhd"):
        path = folder / name
        if path.is_file():
            return path
    raise OSError("transformix n’a pas écrit le masque déformé.")


def _run(command: list[str], timeout: int, cwd: Path, log_path: Path) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("w", encoding="utf-8", errors="replace") as log:
        completed = subprocess.run(
            command, check=False, stdout=log, stderr=subprocess.STDOUT, text=True, timeout=timeout, cwd=str(cwd),
        )
    if completed.returncode != 0:
        lines = [line for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if line.strip()]
        tail = lines[-1] if lines else f"code {completed.returncode}"
        raise OSError(tail)
