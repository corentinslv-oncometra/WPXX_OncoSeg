import subprocess

import numpy as np
import SimpleITK as sitk

from app.services.lesion_followup import _jobs
from app.services.lesion_tracking import NOUVELLE, OrganAgreement, TrackingResult, track
from app.services.registration_choice import PIPELINE, UNIGRADICON, BestOrganRegistrar, better_registration
from tests.test_lesion_tracking import _box, _exam


def _agreement(dice, hd95):
    return OrganAgreement("t1", "t0", "liver", dice, hd95)


def test_higher_dice_wins_and_the_same_dice_keeps_the_smaller_hausdorff():
    assert better_registration(_agreement(0.90, 20.0), _agreement(0.80, 5.0))
    assert not better_registration(_agreement(0.80, 5.0), _agreement(0.90, 20.0))
    assert better_registration(_agreement(0.976, 4.0), _agreement(0.984, 9.0))
    assert not better_registration(_agreement(0.984, 9.0), _agreement(0.976, 4.0))
    assert not better_registration(_agreement(0.91, 6.0), _agreement(0.91, 6.0))
    assert not better_registration(None, _agreement(0.5, 8.0))
    assert better_registration(_agreement(0.5, 8.0), None)
    assert not better_registration(_agreement(0.0, None), _agreement(0.0, 12.0))


class _Still:
    """Return the moving mask where it already is."""

    organ = ""

    def warp_labels(self, fixed, moving, labels):
        self.labels = np.asarray(labels, dtype=np.uint16)
        return self.labels

    def resample_with_last(self, fixed, moving, labels):
        return np.asarray(labels, dtype=np.uint16)


def _pair():
    shape = (8, 8, 48)
    fixed_organs = _box(shape, (1, 1, 2), (5, 5, 10), value=5)
    moving_organs = _box(shape, (1, 1, 34), (5, 5, 10), value=5)
    fixed_lesion = _box(shape, (2, 2, 4), (3, 3, 4))
    moving_lesion = _box(shape, (2, 2, 36), (3, 3, 4))
    fixed = _exam("t0", fixed_organs, fixed_lesion)
    moving = _exam("t1", moving_organs, moving_lesion)
    return fixed, moving, fixed_lesion


def test_the_closer_unigradicon_warp_is_the_one_numbered(tmp_path):
    fixed, moving, fixed_lesion = _pair()
    brought = np.zeros(fixed.ct.shape, np.uint16)
    brought[fixed_lesion > 0] = 1
    registrar = BestOrganRegistrar(work_root=tmp_path, affine_iterations=1, demons_iterations=0)
    registrar._pipeline = _Still()
    registrar.organ = "liver"
    registrar._run_unigradicon = lambda fixed, moving, labels: (
        brought, np.asarray(fixed.organs, dtype=np.uint16), tmp_path / "transform.hdf5",
    )
    result = track([fixed, moving], registrar=registrar, organ="liver", min_voxels=4, dilation_mm=0)
    assert registrar.chosen_method == UNIGRADICON
    assert result.alignments[0].method == UNIGRADICON
    assert result.alignments[0].dice == 1
    assert [record.lesion_id for record in result.records if record.time_id == "t1"] == [1]
    assert result.records[0].status == NOUVELLE


def test_a_worse_or_missing_unigradicon_keeps_the_pipeline_labels(tmp_path):
    fixed, moving, _lesion = _pair()
    registrar = BestOrganRegistrar(work_root=tmp_path, register_exe=tmp_path / "absent-register.exe")
    registrar._pipeline = _Still()
    registrar.organ = "liver"
    kept = registrar.warp_labels(fixed, moving, moving.lesions.astype(np.uint16))
    assert registrar.chosen_method == PIPELINE
    assert np.array_equal(kept, moving.lesions.astype(np.uint16))

    def fail(fixed, moving, labels):
        raise subprocess.TimeoutExpired("unigradicon-register", 1)

    registrar._register_exe = tmp_path / "present.exe"
    registrar._register_exe.write_text("", encoding="utf-8")
    registrar._warp_exe = registrar._register_exe
    registrar._run_unigradicon = fail
    kept = registrar.warp_labels(fixed, moving, moving.lesions.astype(np.uint16))
    assert registrar.chosen_method == PIPELINE
    assert np.array_equal(kept, moving.lesions.astype(np.uint16))


def test_both_commands_use_the_cancer_masks_and_the_local_weights(tmp_path, monkeypatch):
    fixed, moving, fixed_lesion = _pair()
    commands = []

    def capture(command, timeout):
        commands.append(list(command))
        if "--warped_moving_out" not in command:
            return
        dest = command[command.index("--warped_moving_out") + 1]
        image = sitk.ReadImage(command[command.index("--fixed") + 1])
        array = np.zeros(sitk.GetArrayFromImage(image).shape, np.uint16)
        if dest.endswith("warped-organs.nii.gz"):
            array[np.asarray(fixed.organs) > 0] = 5
        else:
            array[fixed_lesion > 0] = 1
        written = sitk.GetImageFromArray(array)
        written.CopyInformation(image)
        sitk.WriteImage(written, dest, True)

    monkeypatch.setattr("app.services.registration_choice._run", capture)
    register = tmp_path / "unigradicon-register.exe"
    warp = tmp_path / "unigradicon-warp.exe"
    weights = tmp_path / "Step_2_final.trch"
    register.write_text("", encoding="utf-8")
    warp.write_text("", encoding="utf-8")
    weights.write_text("weights", encoding="utf-8")
    registrar = BestOrganRegistrar(
        work_root=tmp_path / "work", register_exe=register, warp_exe=warp, weights=weights,
        affine_iterations=1, demons_iterations=0,
    )
    registrar._pipeline = _Still()
    registrar.organ = "liver"
    registrar.warp_labels(fixed, moving, moving.lesions.astype(np.uint16))
    assert registrar.chosen_method == UNIGRADICON
    assert len(commands) == 3
    assert commands[0][0] == str(register)
    assert "--input_masking" in commands[0]
    assert commands[0][commands[0].index("--io_iterations") + 1] == "None"
    assert commands[0][commands[0].index("--network_weights") + 1] == str(weights)
    assert commands[0][commands[0].index("--fixed_mask") + 1].endswith("fixed-organ.nii.gz")
    assert commands[1][0] == str(warp)
    assert "--nearest_neighbor" in commands[1]
    assert commands[2][commands[2].index("--moving") + 1].endswith("moving-labels.nii.gz")


def test_a_lesion_is_warped_by_the_organ_that_covers_it(tmp_path):
    shape = (8, 8, 8)
    organs = np.zeros(shape, np.int32)
    organs[:, :, :4] = 5
    organs[:, :, 4:] = 3
    lesions = np.zeros(shape, np.uint16)
    lesions[2, 2, 1] = 1
    lesions[2, 2, 6] = 2
    fixed = _exam("t0", organs, lesions)
    moving = _exam("t1", organs, lesions)
    registrar = BestOrganRegistrar(work_root=tmp_path, register_exe=tmp_path / "absent.exe")
    seen = []

    def warp_one(_fixed, _moving, labels):
        seen.append(registrar.organ)
        registrar._last_agreement = OrganAgreement("t1", "t0", registrar.organ, 0.8, 1.0, PIPELINE)
        registrar.chosen_method = PIPELINE
        return np.asarray(labels, dtype=np.uint16)

    registrar._warp_one = warp_one
    warped = registrar.warp_labels(fixed, moving, lesions)
    assert seen == ["kidney_left", "liver"]
    assert set(int(value) for value in np.unique(warped)) == {0, 1, 2}
    assert [item.organ for item in registrar.agreements] == ["kidney_left", "liver"]


def test_the_organ_with_more_lesion_voxels_owns_the_lesion():
    from app.services.lesion_tracking import split_lesions_by_organ

    organs = np.zeros((6, 4, 4), np.int32)
    organs[:2] = 5
    organs[2:] = 10
    lesion = np.zeros(organs.shape, np.uint16)
    lesion[:5, 1, 1] = 1
    groups = split_lesions_by_organ(lesion, organs, "liver")
    assert list(groups) == ["lung"]
    assert int(groups["lung"].sum()) == 5


def test_suivre_asks_the_registrar_that_compares_both_warps(monkeypatch):
    captured = {}

    def fake_track(exams, report=None, organ="", registrar=None, **kwargs):
        captured["organ"] = organ
        captured["registrar"] = registrar
        return TrackingResult("t0", "choice", {"t0": np.zeros((1, 1, 1), np.uint16)}, [], [], {})

    monkeypatch.setattr("app.services.lesion_followup.track", fake_track)
    from app.services.lesion_followup import _worker

    token = "registration-choice-test"
    try:
        _worker(token, [_exam("t0", np.zeros((2, 2, 2), np.int32), np.zeros((2, 2, 2), np.int32))], [], [], "liver")
    finally:
        _jobs.pop(token, None)
    assert captured["organ"] == "liver"
    assert isinstance(captured["registrar"], BestOrganRegistrar)
    assert captured["registrar"].backend_name == "choice"
