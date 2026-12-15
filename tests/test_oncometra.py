"""Deployment smoke tests, isolated from the user's local annotation database."""

import io
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import zipfile
from uuid import uuid4

import numpy as np
import pytest
import SimpleITK as sitk

TEMP = tempfile.TemporaryDirectory(prefix="oncometra-test-")
os.environ["APP_STORAGE_ROOT"] = TEMP.name
os.environ["ONCOMETRA_ADMIN_PASSWORD"] = "test-admin-password-1234"
os.environ.pop("DATABASE_URL", None)

from fastapi.testclient import TestClient
from app.oncometra import app, image_directory, SessionLocal, WorkspaceCase, WorkspaceFeatureJob, lung
from app.db import Base, engine


@pytest.fixture(autouse=True)
def isolated_login_limits():
    from app.oncometra import _login_attempts
    _login_attempts.clear()


@pytest.fixture
def clients():
    Base.metadata.drop_all(engine)
    lung.image_for.cache_clear()
    with TestClient(app) as admin:
        assert admin.post("/api/auth/login", json={"username": "saad", "password": os.environ["ONCOMETRA_ADMIN_PASSWORD"]}).status_code == 200
        for username, role in [("reader", "junior_annotator"), ("reviewer", "reviewer")]:
            assert admin.post("/api/users", json={"username": username, "name": username.title(), "role": role, "password": "test-reader-password-1234"}).status_code == 201
        with TestClient(app, raise_server_exceptions=True) as reader, TestClient(app) as reviewer:
            for client, username in ((reader,"reader"),(reviewer,"reviewer")):
                assert client.post("/api/auth/login", json={"username":username,"password":"test-reader-password-1234"}).status_code == 200
            yield admin, reader, reviewer


def fixture_case(modality="CT"):
    # Synthetic volumes are test fixtures only, never demo assets.
    array = np.arange(24**3, dtype=np.float32).reshape(24,24,24) / 17.3 - 400
    image = sitk.GetImageFromArray(array)
    image.SetSpacing((1.1,1.2,1.3))
    mask = sitk.GetImageFromArray(np.pad(np.ones((8,8,8),np.uint8),8))
    mask.CopyInformation(image)
    case = WorkspaceCase(id=str(uuid4()), project_id="brain-mr" if modality=="MR" else "lung-ct", patient_id="TEST-"+str(uuid4())[:8], modality=modality,
                         source={"source":"Synthetic unit-test fixture", "reference_voxels":512})
    directory = image_directory(case)
    directory.mkdir(parents=True)
    sitk.WriteImage(image,str(directory/"image.nii.gz"))
    sitk.WriteImage(mask,str(directory/"reference.nii.gz"))
    with SessionLocal() as db:
        db.add(case)
        db.commit()
    return case


def assigned(client, case):
    result=client.post(f"/api/cases/{case.id}/assign",json={})
    assert result.status_code==200,result.text
    return result.json()["id"]


def complete(client, study_id):
    base=f"/api/lung/studies/{study_id}"
    state=client.get(base).json()
    result=client.post(f"/api/assignments/{study_id}/reference",json={"version":state["version"]})
    assert result.status_code==200,result.text
    state=client.get(base).json()
    result=client.post(base+"/complete",json={"version":state["version"],"revision_id":state["revision_id"],"reviewed":True})
    assert result.status_code==200,result.text
    return client.get(base).json()


def test_seeded_demo_volumes_are_removed_from_the_workspace(clients):
    admin, _, _ = clients
    info = json.loads((Path(__file__).resolve().parents[1] / "demo-cases" / "lung-ct" / "case.json").read_text())
    kept = fixture_case()
    case = WorkspaceCase(id=str(uuid4()), project_id=info["project_id"], patient_id=info["patient_id"],
                         modality=info["modality"], source=info)
    directory = image_directory(case)
    directory.mkdir(parents=True)
    (directory / "image.nii.gz").write_bytes(b"demo-placeholder")
    with SessionLocal() as db:
        db.add(case)
        db.commit()
    assigned(admin, case)
    from app.oncometra import seed_demo
    seed_demo()
    workspace = admin.get("/api/workspace").json()
    assert [item["patient_id"] for item in workspace["cases"]] == [kept.patient_id]
    assert not directory.exists()
    with SessionLocal() as db:
        assert db.get(WorkspaceCase, case.id) is None


def test_authentication_and_csrf(clients):
    admin, reader, reviewer=clients
    with TestClient(app) as anonymous:
        assert anonymous.get('/api/workspace').status_code==401
        assert anonymous.get('/api/lung/identities',headers={'X-Annotation-Actor':'reviewer'}).status_code==401
        assert anonymous.get('/healthz').status_code==200
    assert reader.post('/api/users',json={'username':'hacker','name':'Unauthorized','role':'admin','password':'test-invalid-account'}).status_code==403
    assert admin.post('/api/auth/logout',json={},headers={'Origin':'https://untrusted.example'}).status_code==403
    assert reader.get('/api/lung/identities',headers={'X-Annotation-Actor':'reviewer'}).json()['current']['role']=='junior_annotator'


@pytest.mark.parametrize('role', ['junior_annotator', 'admin'])
def test_bootstrap_account_survives_restart_without_resetting_existing_user(monkeypatch, role):
    from app.oncometra import password_hash

    Base.metadata.drop_all(engine)
    entry = {'username': 'laurent', 'name': 'Laurent', 'role': role,
             'password_hash': password_hash('test-laurent-password-1234')}
    monkeypatch.setenv('ONCOMETRA_BOOTSTRAP_USERS', json.dumps([entry]))
    with TestClient(app) as client:
        result = client.post('/api/auth/login', json={'username': 'laurent', 'password': 'test-laurent-password-1234'})
        assert result.status_code == 200
        assert result.json()['role'] == role
        assert client.get('/api/users').status_code == (200 if role == 'admin' else 403)
    entry.update(role='reviewer', password_hash=password_hash('different-bootstrap-password'))
    monkeypatch.setenv('ONCOMETRA_BOOTSTRAP_USERS', json.dumps([entry]))
    with TestClient(app) as client:
        result = client.post('/api/auth/login', json={'username': 'laurent', 'password': 'test-laurent-password-1234'})
        assert result.status_code == 200
        assert result.json()['role'] == role
        assert client.post('/api/auth/login', json={'username': 'laurent', 'password': 'different-bootstrap-password'}).status_code == 401


def test_role_changes_require_admin_and_preserve_account(clients):
    admin, reader, reviewer = clients
    target = reader.get('/api/auth/me').json()
    study_id = assigned(reader, fixture_case())
    url = f'/api/users/{target["id"]}/role'
    request = {'expected_role': 'junior_annotator', 'role': 'admin'}
    assert reader.patch(url, json=request).status_code == 403
    assert reviewer.patch(url, json=request).status_code == 403
    assert admin.patch(url, json={**request, 'role': 'invalid'}).status_code == 422
    assert admin.patch(url, json=request, headers={'Origin': 'https://untrusted.example'}).status_code == 403
    assert admin.patch(url, json={**request, 'expected_role': 'reviewer'}).status_code == 409
    promoted = admin.patch(url, json=request)
    assert promoted.status_code == 200, promoted.text
    assert promoted.json() == {**target, 'role': 'admin'}
    assert reader.get('/api/auth/me').status_code == 401
    assert reader.post('/api/auth/login', json={'username':'reader','password':'test-reader-password-1234'}).status_code == 200
    assert reader.get('/api/auth/me').json()['role'] == 'admin'
    assert reader.get(f'/api/lung/studies/{study_id}').status_code == 200
    events = reader.get('/api/audit').json()
    assert any(event['action'] == 'user_role_changed' and event['subject_id'] == target['id']
               and event['details'] == {'from':'junior_annotator','to':'admin'} for event in events)
    owner = admin.get('/api/auth/me').json()
    assert admin.patch(f'/api/users/{owner["id"]}/role', json={'expected_role':'admin','role':'reviewer'}).status_code == 409
    assert admin.patch(f'/api/users/{uuid4()}/role', json=request).status_code == 404
    assert admin.patch(url, json={'expected_role':'admin','role':'junior_annotator'}).status_code == 200
    assert reader.get('/api/auth/me').status_code == 401
    assert reader.post('/api/auth/login', json={'username':'reader','password':'test-reader-password-1234'}).status_code == 200
    assert reader.get('/api/audit').status_code == 403


def test_reader_isolation_and_independent_approval(clients):
    admin, reader, reviewer=clients
    case=fixture_case()
    mine=assigned(reader,case)
    other=assigned(reviewer,case)
    assert mine!=other
    assert reader.get(f'/api/lung/studies/{other}/mask').status_code==403
    assert reader.get(f'/api/lung/studies/{other}/volume').status_code==403
    state=complete(reader,mine)
    assert reviewer.get(f'/api/lung/studies/{other}').json()['revision_id'] is None
    request={'version':state['version'],'revision_id':state['revision_id'],'reviewed':True}
    assert reader.post(f'/api/lung/studies/{mine}/approve',json=request).status_code==403
    assert reviewer.post(f'/api/lung/studies/{mine}/approve',json=request).status_code==200
    assert reader.post(f'/api/lung/studies/{mine}/strokes',json={'version':state['version'],'plane':'axial','slice_index':10,'points':[[10,10]],'radius_mm':2}).status_code==409
    approved=reviewer.get(f'/api/lung/studies/{mine}').json()
    returned=reviewer.post(f'/api/assignments/{mine}/return',json={'version':approved['version'],'comment':'Review the superior boundary'})
    assert returned.status_code==200
    assert reader.get(f'/api/lung/studies/{mine}').json()['annotation_status']=='in_progress'
    own=complete(reviewer,other)
    assert reviewer.post(f'/api/lung/studies/{other}/approve',json={'version':own['version'],'revision_id':own['revision_id'],'reviewed':True}).status_code==403


def test_add_lesion_then_delete_it_keeps_the_connection(clients):
    _, reader, _ = clients
    study_id = assigned(reader, fixture_case())
    base = f"/api/lung/studies/{study_id}"
    state = reader.get(base).json()
    added = reader.post(f"{base}/nodules", json={"version": state["version"]})
    assert added.status_code == 200, added.text
    added_body = added.json()
    assert added_body["nodule_label"] == 2
    assert [nodule["label"] for nodule in added_body["nodules"]] == [1, 2]
    deleted = reader.post(f"{base}/delete-mask", json={"version": added_body["version"], "nodule_label": 2})
    assert deleted.status_code == 200, deleted.text
    assert [nodule["label"] for nodule in deleted.json()["nodules"]] == [1]
    state = reader.get(base)
    assert state.status_code == 200, state.text
    last = reader.post(f"{base}/delete-mask", json={"version": state.json()["version"], "nodule_label": 1})
    assert last.status_code == 200, last.text
    assert last.json()["nodules"] == []
    state = reader.get(base)
    assert state.status_code == 200, state.text
    assert state.json()["nodules"] == []
    mask = reader.get(f"{base}/mask", params={"revision_id": state.json()["revision_id"]})
    assert mask.status_code == 200, mask.text
    assert mask.content


def test_float_mri_and_export_provenance(clients):
    admin, reader, reviewer=clients
    case=fixture_case('MR')
    study_id=assigned(reader,case)
    base=f'/api/lung/studies/{study_id}'
    state=reader.get(base).json()
    assert state['modality']=='MR' and state['transfer_dtype']=='float32-le'
    pixels=np.frombuffer(reader.get(base+'/volume').content,dtype='<f4')
    assert pixels[1]==pytest.approx(1/17.3-400)
    state=complete(reader,study_id)
    result=reader.get(base+f"/exports/{state['revision_id']}",params={'version':state['version'],'format':'bundle'})
    assert result.status_code==200,result.text
    with zipfile.ZipFile(io.BytesIO(result.content)) as archive:
        assert 'image.nii.gz' in archive.namelist()
        manifest=json.loads(archive.read('manifest.json'))
        assert manifest['identity_mode']=='authenticated'
        assert manifest['modality']=='MR'
        assert manifest['revision']['details']['practice_only'] is True
        assert manifest['review']['actor']['username']=='reader'


def test_adjudication_preserves_source_and_comparison(clients):
    admin, reader, reviewer=clients
    case=fixture_case()
    original=assigned(reader,case)
    first=complete(reader,original)
    copy=reviewer.post(f'/api/assignments/{original}/adjudicate',json={})
    assert copy.status_code==200,copy.text
    assert copy.json()['kind']=='adjudication'
    assert copy.json()['id']!=original
    assert reader.get(f'/api/lung/studies/{original}').json()['revision_id']==first['revision_id']
    assert reader.get(f"/api/lung/studies/{copy.json()['id']}/mask").status_code==403
    another=assigned(reviewer,case)
    complete(reviewer,another)
    compared=reviewer.post('/api/review/compare',json={'a':original,'b':another})
    assert compared.status_code==200,compared.text
    assert compared.json()['dice']==1


def test_pyradiomics_is_real_versioned_and_invalidated(clients):
    radiomics = pytest.importorskip("radiomics")
    admin, reader, reviewer=clients
    study_id=assigned(reader,fixture_case())
    completed=complete(reader,study_id)
    request={'version':completed['version'],'revision_id':completed['revision_id']}
    assert reader.post(f'/api/assignments/{study_id}/radiomics',json=request).status_code==409
    assert reviewer.post(f'/api/lung/studies/{study_id}/approve',json={**request,'reviewed':True}).status_code==200
    approved=reader.get(f'/api/lung/studies/{study_id}').json()
    request={'version':approved['version'],'revision_id':approved['revision_id']}
    result=reader.post(f'/api/assignments/{study_id}/radiomics',json=request)
    assert result.status_code==202,result.text
    job_id=result.json()['id']
    for _ in range(200):
        jobs=reader.get('/api/radiomics').json()
        job=next(row for row in jobs if row['id']==job_id)
        if job['status'] in ('succeeded','failed'):
            break
        time.sleep(.05)
    assert job['status']=='succeeded',job
    assert job['result']['pyradiomics_version']==radiomics.__version__
    assert len(job['result']['rows'][0]['features'])>90
    assert 'original_shape_MeshVolume' in job['result']['rows'][0]['features']
    assert not job['stale']
    csv_export=reader.get(f'/api/radiomics/{job_id}/export')
    assert csv_export.status_code==200 and 'original_shape_MeshVolume' in csv_export.text
    package=reader.get(f'/api/radiomics/{job_id}/export?format=zip')
    assert package.status_code==200
    with zipfile.ZipFile(io.BytesIO(package.content)) as archive:
        protocol=json.loads(archive.read('pyradiomics-settings.json'))
        manifest=json.loads(archive.read('manifest.json'))
        assert protocol['setting']['binWidth']==25
        assert manifest['protocol']['reviewer']['username']=='reviewer'
    assert reviewer.post(f'/api/lung/studies/{study_id}/undo-approval',json={'version':approved['version']}).status_code==200
    assert reader.get('/api/radiomics').json()[0]['stale']
    assert reader.get(f'/api/radiomics/{job_id}/export').status_code==409


def test_configurable_features_require_current_approval(clients):
    admin, reader, reviewer=clients
    study_id=assigned(reader,fixture_case('MR'))
    completed=complete(reader,study_id)
    request={'version':completed['version'],'revision_id':completed['revision_id'],'reviewed':True}
    assert reviewer.post(f'/api/lung/studies/{study_id}/approve',json=request).status_code==200
    approved=reader.get(f'/api/lung/studies/{study_id}').json()
    request={'version':approved['version'],'revision_id':approved['revision_id'],
             'settings':{'families':['shape','firstorder'],'bin_width':10,'normalize':True,'normalize_scale':100}}
    assert reader.post(f'/api/assignments/{study_id}/radiomics',json={**request,'version':0}).status_code==409
    assert reader.post(f'/api/assignments/{study_id}/radiomics',json={**request,'settings':{'families':['madeup']}}).status_code==422
    result=reader.post(f'/api/assignments/{study_id}/radiomics',json=request)
    assert result.status_code==202,result.text
    for _ in range(200):
        job=reader.get('/api/radiomics',params={'study_id':study_id}).json()[0]
        if job['status'] in ('succeeded','failed'):
            break
        time.sleep(.05)
    assert job['status']=='succeeded',job
    assert set(job['protocol']['featureClass'])=={'shape','firstorder'}
    assert all(key.startswith(('original_shape_','original_firstorder_')) for key in job['result']['rows'][0]['features'])


def _write_ct_series(directory: Path, patient_id: str, series_uid: str):
    directory.mkdir(parents=True)
    volume = sitk.GetImageFromArray(np.zeros((4, 8, 8), np.int16))
    volume.SetSpacing((1.0, 1.0, 1.0))
    tags = {"0008|0060": "CT", "0010|0020": patient_id, "0020|000e": series_uid,
            "0020|000d": "1.2.840.10008.1", "0020|0011": "1", "0020|0037": "1\\0\\0\\0\\1\\0"}
    for index in range(volume.GetSize()[2]):
        sl = volume[:, :, index]
        for key, value in tags.items():
            sl.SetMetaData(key, value)
        sl.SetMetaData("0020|0013", str(index + 1))
        sl.SetMetaData("0020|0032", "\\".join(map(str, volume.TransformIndexToPhysicalPoint((0, 0, index)))))
        writer = sitk.ImageFileWriter()
        writer.KeepOriginalImageUIDOn()
        writer.SetFileName(str(directory / f"{index:03d}.dcm"))
        writer.Execute(sl)


def test_cancer_type_selects_lesion_task_and_organ_hu():
    from app.services.exam_autoseg import binary_labels, hu_rows, lesion_task_for_cancer
    liver = lesion_task_for_cancer("Hepatocellular carcinoma (HCC)")
    lung = lesion_task_for_cancer("NSCLC")
    assert liver[0] == "liver_lesions" and lung[0] == "lung_nodules"
    assert lesion_task_for_cancer("Renal cell carcinoma") is None
    ct = np.arange(16, dtype=np.float32).reshape(2, 2, 4)
    labels = np.zeros((2, 2, 4), np.uint8)
    labels[0] = 1
    rows = hu_rows(ct, labels, {1: "liver"}, 1.0)
    assert rows[0]["voxels"] == 8 and rows[0]["hu_min"] == 0 and rows[0]["hu_max"] == 7
    from app.services.exam_autoseg import organ_color
    assert organ_color(1) != organ_color(2) and organ_color(5) == organ_color(5)
    assert all(0 <= channel <= 255 for channel in organ_color(12))
    mask = binary_labels(np.array([[[1, 2]]], np.uint8), {1: "liver_lesions", 2: "liver_vessels"}, ("lesion", "tumor"))
    assert int(mask.sum()) == 1 and mask[0, 0, 0] == 1 and mask[0, 0, 1] == 0


def test_study_seg_file_is_detected_without_reading_pixels(tmp_path):
    from pydicom.dataset import Dataset, FileMetaDataset
    from pydicom.uid import ExplicitVRLittleEndian, generate_uid
    from app.services.dicom_seg import study_has_seg

    def write(path, modality, label=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.2"
        meta.MediaStorageSOPInstanceUID = generate_uid()
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        dataset = Dataset()
        dataset.file_meta = meta
        dataset.is_little_endian = True
        dataset.is_implicit_VR = False
        dataset.Modality = modality
        dataset.SeriesInstanceUID = generate_uid()
        dataset.SOPClassUID = meta.MediaStorageSOPClassUID
        dataset.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
        if label:
            segment = Dataset()
            segment.SegmentNumber = 1
            segment.SegmentLabel = label
            dataset.SegmentSequence = [segment]
        dataset.save_as(path, enforce_file_format=True)

    study = tmp_path / "study"
    write(study / "ct" / "one.dcm", "CT")
    assert not study_has_seg(study / "ct")
    write(study / "seg" / "one.dcm", "SEG", "Mass")
    assert study_has_seg(study / "ct")


def test_tumor_segment_is_painted_in_ct_coordinates():
    from app.services.dicom_seg import is_tumor_text, paint_frames, paint_on_grid
    image = sitk.GetImageFromArray(np.zeros((4, 8, 8), np.int16))
    image.SetSpacing((1, 1, 1))
    image.SetOrigin((0, 0, 0))
    frame = np.zeros((8, 8), np.uint8)
    frame[3, 2] = 1
    mask = paint_frames(image, [frame], [[0, 0, 1]], [1, 0, 0], [0, 1, 0], 1, 1)
    assert mask[1, 3, 2] == 1 and int(mask.sum()) == 1
    decreasing = [[0, 0, 10], [0, 0, 8], [0, 0, 6], [0, 0, 4]]
    matched = paint_on_grid(decreasing, [frame], [[0, 0, 6]], [1, 0, 0, 0, 1, 0], 1, 1, 8, 8)
    assert matched[2, 3, 2] == 1 and int(matched.sum()) == 1
    missed = paint_on_grid(decreasing, [frame], [[0, 0, 100]], [1, 0, 0, 0, 1, 0], 1, 1, 8, 8)
    assert int(missed.sum()) == 0
    assert is_tumor_text("Mass", "Tumor")
    assert not is_tumor_text("Liver", "Liver")
    assert not is_tumor_text("Portal vein", "vessels")


def test_a_nifti_folder_on_disk_lists_one_volume_per_date(tmp_path):
    from app.services.local_dicom_import import _scan_catalog, resolve_data_dir

    patient = tmp_path / "217385"
    first = patient / "01-02-1999-NLST-ACRIN-71084"
    second = patient / "01-02-2000-NLST-ACRIN-81719"
    for study, name in ((first, "older.nii.gz"), (second, "newer.nii.gz")):
        (study / "resampled").mkdir(parents=True)
        image = sitk.GetImageFromArray(np.zeros((4, 4, 4), np.int16))
        image.SetSpacing((1.0, 1.0, 1.0))
        sitk.WriteImage(image, str(study / "point_2.nii.gz"), True)
        sitk.WriteImage(image, str(study / "resampled" / name), True)
    (patient / "register_Byr0_FUyr1").mkdir()
    catalog = _scan_catalog(tmp_path, str(tmp_path))
    assert [item["id"] for item in catalog["patients"]] == ["217385"]
    labels = [item["label"] for item in catalog["patients"][0]["timepoints"]]
    assert labels == ["1999-01-02 · volume", "2000-01-02 · volume"]
    assert catalog["patients"][0]["timepoints"][1]["id"].endswith("resampled/newer.nii.gz")
    assert resolve_data_dir(str(tmp_path)) == tmp_path.resolve()
    one_date = _scan_catalog(second, str(second))
    assert one_date["patients"][0]["id"] == "217385"
    assert one_date["patients"][0]["timepoints"][0]["label"] == "2000-01-02 · volume"


def test_local_catalog_opens_one_timepoint(clients):
    admin, _, _ = clients
    root = Path(os.environ["APP_STORAGE_ROOT"]) / "incoming"
    _write_ct_series(root / "PAT1" / "2016-01-02-NA-aaa-11111" / "2-Portal-aaaa1", "P1", "1.2.3.4.5.1")
    _write_ct_series(root / "PAT1" / "2016-06-01-NA-bbb-22222" / "3-Follow-bbbb2", "P1", "1.2.3.4.5.2")
    seg = root / "PAT1" / "2016-01-02-NA-aaa-11111" / "300-SEG-cccc3"
    seg.mkdir(parents=True)
    (seg / "one.dcm").write_bytes(b"0")
    _write_ct_series(root / "PAT2" / "2017-01-01-NA-ddd-44444" / "2-Portal-dddd4", "P2", "1.2.3.4.5.4")
    catalog = admin.get("/api/projects/lung-ct/local-catalog", params={"path": "incoming"})
    assert catalog.status_code == 200, catalog.text
    patients = catalog.json()["patients"]
    assert [item["id"] for item in patients] == ["PAT1", "PAT2"]
    assert len(patients[0]["timepoints"]) == 2
    assert "SEG" not in patients[0]["timepoints"][0]["label"]
    opened = admin.post("/api/projects/lung-ct/local-catalog/open", json={
        "path": "incoming", "patient_id": "PAT1", "timepoint_id": patients[0]["timepoints"][0]["id"]})
    assert opened.status_code == 200, opened.text
    body = opened.json()
    assert body["patient_count"] == 2 and body["timepoint_count"] == 2
    assert body["next_patient"]["patient_id"] == "PAT2"
    assert body["next_timepoint"]["patient_id"] == "PAT1"
    again = admin.post("/api/projects/lung-ct/local-catalog/open", json={
        "path": "incoming", "patient_id": "PAT1", "timepoint_id": patients[0]["timepoints"][0]["id"]})
    assert again.status_code == 200, again.text
    assert again.json()["study_id"] == body["study_id"]


def test_opening_an_exam_places_a_mask_already_computed_for_that_volume(clients):
    from app.oncometra_models import WorkspaceAssignment
    from app.services.exam_autoseg import series_result_dir

    admin, _, _ = clients
    root = Path(os.environ["APP_STORAGE_ROOT"]) / "masked"
    series = "1.2.3.4.5.91"
    _write_ct_series(root / "PAT1" / "2016-01-02-NA-aaa-11111" / "2-Portal-aaaa1", "P1", series)
    opened = admin.post("/api/projects/lung-ct/local-catalog/open", json={
        "path": "masked", "patient_id": "PAT1",
        "timepoint_id": "PAT1/2016-01-02-NA-aaa-11111/2-Portal-aaaa1"})
    assert opened.status_code == 200, opened.text
    study_id = opened.json()["study_id"]
    assert admin.get(f"/api/studies/{study_id}/organs").status_code == 404
    with SessionLocal() as db:
        case_id = db.get(WorkspaceAssignment, study_id).case_id
    image_path = Path(os.environ["APP_STORAGE_ROOT"]) / "workspace" / "cases" / case_id / "image.nii.gz"
    stored = series_result_dir(series)
    stored.mkdir(parents=True, exist_ok=True)
    foreign = sitk.Image(2, 2, 2, sitk.sitkUInt16)
    sitk.WriteImage(foreign, str(stored / "organs.nii.gz"), True)
    still_closed = admin.post("/api/projects/lung-ct/local-catalog/open", json={
        "path": "masked", "patient_id": "PAT1",
        "timepoint_id": "PAT1/2016-01-02-NA-aaa-11111/2-Portal-aaaa1"})
    assert still_closed.status_code == 200
    assert (stored / "organs.nii.gz").is_file()
    assert admin.get(f"/api/studies/{study_id}/organs").status_code == 404
    image = sitk.ReadImage(str(image_path))
    labels = sitk.Image(image.GetSize(), sitk.sitkUInt16)
    labels.CopyInformation(image)
    array = sitk.GetArrayFromImage(labels)
    array[0, 0, 0] = 5
    ready = sitk.GetImageFromArray(array)
    ready.CopyInformation(image)
    sitk.WriteImage(ready, str(stored / "organs.nii.gz"), True)
    placed = admin.post("/api/projects/lung-ct/local-catalog/open", json={
        "path": "masked", "patient_id": "PAT1",
        "timepoint_id": "PAT1/2016-01-02-NA-aaa-11111/2-Portal-aaaa1"})
    assert placed.status_code == 200, placed.text
    organs = admin.get(f"/api/studies/{study_id}/organs")
    assert organs.status_code == 200, organs.text
    assert any(item["id"] == 5 for item in organs.json()["legend"])
    assert (Path(os.environ["APP_STORAGE_ROOT"]) / "workspace" / "cases" / case_id / "organ_labels.nii.gz").is_file()


def _write_seg_header(directory: Path):
    import pydicom
    from pydicom.dataset import FileDataset, FileMetaDataset
    directory.mkdir(parents=True, exist_ok=True)
    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.66.4"
    file_meta.MediaStorageSOPInstanceUID = "1.2.3.4.9.1"
    file_meta.TransferSyntaxUID = pydicom.uid.ExplicitVRLittleEndian
    dataset = FileDataset(str(directory / "seg.dcm"), {}, file_meta=file_meta, preamble=b"\0" * 128)
    dataset.Modality = "SEG"
    dataset.SOPClassUID = file_meta.MediaStorageSOPClassUID
    dataset.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
    dataset.is_little_endian = True
    dataset.is_implicit_VR = False
    dataset.save_as(directory / "seg.dcm")


def test_patient_list_reports_whether_the_seg_is_present_and_used(clients):
    admin, _, _ = clients
    root = Path(os.environ["APP_STORAGE_ROOT"]) / "nav-set"
    _write_ct_series(root / "PAT1" / "2016-01-02-NA-aaa-11111" / "2-Portal-aaaa1", "P1", "1.2.3.4.8.1")
    _write_seg_header(root / "PAT1" / "2016-01-02-NA-aaa-11111" / "300-SEG-cccc3")
    _write_ct_series(root / "PAT1" / "2016-06-01-NA-bbb-22222" / "3-Follow-bbbb2", "P1", "1.2.3.4.8.2")
    listed = admin.get("/api/projects/lung-ct/local-catalog/patient", params={"path": "nav-set", "patient_id": "PAT1"})
    assert listed.status_code == 200, listed.text
    rows = listed.json()
    assert rows[0]["seg_present"] is True and rows[0]["seg_used"] is False
    assert rows[1]["seg_present"] is False and rows[1]["seg_used"] is False
    with SessionLocal() as db:
        db.add(WorkspaceCase(
            id=str(uuid4()), project_id="lung-ct", patient_id="PAT1 · portal", modality="CT",
            source={"local_path": "nav-set", "local_timepoint": rows[0]["id"], "seg_present": True, "seg_used": True, "tumor_from_seg": True},
        ))
        db.commit()
    again = admin.get("/api/projects/lung-ct/local-catalog/patient", params={"path": "nav-set", "patient_id": "PAT1"})
    assert again.json()[0]["seg_used"] is True
    assert admin.get("/api/projects/lung-ct/local-catalog/patient", params={"path": "nav-set", "patient_id": "ABSENT"}).status_code == 422


def test_catalog_scan_reports_each_patient(clients):
    admin, _, _ = clients
    root = Path(os.environ["APP_STORAGE_ROOT"]) / "scan-box"
    _write_ct_series(root / "PAT1" / "2016-01-02-NA-aaa-11111" / "2-Portal-aaaa1", "P1", "1.2.3.4.5.9")
    started = admin.post("/api/projects/lung-ct/local-catalog/scan", json={"path": "scan-box"})
    assert started.status_code == 202, started.text
    status = {}
    for _ in range(100):
        status = admin.get("/api/projects/lung-ct/local-catalog/scan", params={"path": "scan-box"}).json()
        if status["state"] != "running":
            break
        time.sleep(0.05)
    assert status["state"] == "done", status
    assert status["percent"] == 100
    assert status["catalog"]["patients"][0]["id"] == "PAT1"


def test_local_folder_import_reads_dicom_inside_data(clients):
    admin, _, _ = clients
    root = Path(os.environ["APP_STORAGE_ROOT"])
    _write_ct_series(root / "incoming" / "series", "LOCAL-1", "1.2.3.4.5.6")
    assert admin.post("/api/projects/lung-ct/import-folder", json={"path": "../outside", "deidentified": True}).status_code == 422
    assert admin.post("/api/projects/lung-ct/import-folder", json={"path": "incoming", "deidentified": False}).status_code == 422
    started = admin.post("/api/projects/lung-ct/import-folder", json={"path": "incoming", "deidentified": True})
    assert started.status_code == 202, started.text
    status = {}
    for _ in range(100):
        status = admin.get("/api/projects/lung-ct/import-folder").json()
        if status["state"] != "running":
            break
        time.sleep(0.05)
    assert status["state"] == "done", status
    assert status["imported"] == 1
    again = admin.post("/api/projects/lung-ct/import-folder", json={"path": "incoming", "deidentified": True})
    assert again.status_code == 202
    for _ in range(100):
        status = admin.get("/api/projects/lung-ct/import-folder").json()
        if status["state"] != "running":
            break
        time.sleep(0.05)
    assert status["imported"] == 0, status


def test_import_limits_and_valid_mri(clients):
    admin, reader, reviewer=clients
    case=fixture_case('MR')
    payload=(image_directory(case)/'image.nii.gz').read_bytes()
    result=reader.post('/api/import',data={'project_id':'brain-mr','patient_id':'UPLOADED-MR','deidentified':'true'},files={'files':('image.nii.gz',payload)})
    assert result.status_code==201,result.text
    assert reader.post('/api/import',data={'project_id':'brain-mr','patient_id':'UPLOADED-MR','deidentified':'false'},files={'files':('image.nii.gz',payload)}).status_code==422
    result=reader.post('/api/import',data={'project_id':'brain-mr','patient_id':'UPLOADED-MR','deidentified':'true'},files={'files':('image.nii.gz',payload)})
    assert result.status_code==422


def test_one_exam_detection_publishes_distinct_organ_colors(clients, monkeypatch):
    import gzip
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "cpu")
    calls = []

    def runner(task, source, output, *, fast):
        calls.append((task, fast))
        image = sitk.ReadImage(str(source))
        labels = np.zeros(tuple(reversed(image.GetSize())), np.uint16)
        labels[0, 0, :16] = 1
        labels[0, 1, :16] = 2
        painted = sitk.GetImageFromArray(labels)
        painted.CopyInformation(image)
        sitk.WriteImage(painted, str(output), True)

    monkeypatch.setattr(exam_autoseg, "class_names", lambda task: {1: "liver", 2: "spleen"} if task == "total" else {1: "lung_nodule"})
    result = exam_autoseg.execute_case(case.id, study, runner=runner, report=lambda *_args, **_fields: None)
    assert calls == [("total", False), ("lung_nodules", False)]
    assert result["detail"].startswith("2 organes colorés")
    overlay = admin.get(f"/api/studies/{study}/organ-overlay")
    assert overlay.status_code == 200, overlay.text
    legend = overlay.json()["legend"]
    assert [item["label"] for item in legend] == ["liver", "spleen", "AI lesion detection"]
    assert legend[0]["color"] != legend[1]["color"]
    assert legend[2]["color"] == [0, 188, 255]
    voxels = admin.get(f"/api/studies/{study}/organ-overlay/voxels")
    assert voxels.status_code == 200
    payload = voxels.content
    if payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)
    labels = np.frombuffer(payload, dtype="<u2")
    assert labels.size == 24 ** 3 and int(labels[0]) == 65000 and int(labels[24]) == 2
    exam_autoseg._active_case = "busy"
    exam_autoseg._status["busy"] = {"state": "running", "detail": "", "error": "", "seeded": False}
    try:
        refused = admin.post(f"/api/studies/{study}/autoseg")
        assert refused.status_code == 409
    finally:
        exam_autoseg._active_case = None
        exam_autoseg._status.pop("busy", None)


def test_a_local_fast_organ_mask_is_recomputed_at_full_resolution(clients, monkeypatch):
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "cpu")
    stored = exam_autoseg.series_result_dir(case.id)
    stored.mkdir(parents=True, exist_ok=True)
    image = sitk.ReadImage(str(image_directory(case) / "image.nii.gz"))
    blank = sitk.Image(image.GetSize(), sitk.sitkUInt16)
    blank.CopyInformation(image)
    sitk.WriteImage(blank, str(stored / "organs.nii.gz"), True)
    (stored / "hu.json").write_text(json.dumps({"organ_mode": "fast", "device": "cpu"}), encoding="utf-8")
    calls = []

    def runner(task, source_path, output, *, fast):
        calls.append((task, fast))
        painted = sitk.Image(image.GetSize(), sitk.sitkUInt16)
        painted.CopyInformation(image)
        sitk.WriteImage(painted, str(output), True)

    monkeypatch.setattr(exam_autoseg, "class_names", lambda task: {1: "liver"} if task == "total" else {1: "lung_nodule"})
    exam_autoseg.execute_case(case.id, study, runner=runner, report=lambda *_args, **_fields: None)
    assert calls[0] == ("total", False)
    saved = json.loads((stored / "hu.json").read_text(encoding="utf-8"))
    assert saved["organ_mode"] == "full"


def test_detection_keeps_seg_and_still_runs_the_lesion_task(clients, monkeypatch):
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "cpu")
    reference = image_directory(case) / "reference.nii.gz"
    before = reference.read_bytes()
    with SessionLocal() as db:
        row = db.get(WorkspaceCase, case.id)
        source = dict(row.source or {})
        source["seg_used"] = True
        source["tumor_from_seg"] = True
        row.source = source
        db.commit()
    calls = []

    def runner(task, source_path, output, *, fast):
        calls.append((task, fast))
        image = sitk.ReadImage(str(source_path))
        labels = np.zeros(tuple(reversed(image.GetSize())), np.uint16)
        labels[0, 0, 0] = 1
        painted = sitk.GetImageFromArray(labels)
        painted.CopyInformation(image)
        sitk.WriteImage(painted, str(output), True)

    monkeypatch.setattr(exam_autoseg, "class_names", lambda task: {1: "liver"} if task == "total" else {1: "lung_nodule"})
    result = exam_autoseg.execute_case(case.id, study, runner=runner, report=lambda *_args, **_fields: None)
    assert calls == [("total", False), ("lung_nodules", False)]
    assert result["seeded"] is True
    assert "a été ajoutée" in result["detail"]
    assert "SEG est conservé" in result["detail"]
    assert reference.read_bytes() == before
    from app.models import AnnotationHead, AnnotationRevision
    with SessionLocal() as db:
        head = db.get(AnnotationHead, study)
        saved = db.get(AnnotationRevision, head.revision_id)
    assert [item["name"] for item in saved.details["nodules"]] == ["AI lesion detection"]
    legend = admin.get(f"/api/studies/{study}/organ-overlay").json()
    assert legend["legend"][-1]["id"] == 65000
    assert legend["legend"][-1]["label"] == "AI lesion detection"
    assert admin.get(f"/api/lung/studies/{study}").json()["segmentation_file"] is True
    assert isinstance(legend["dice"], float)
    assert 0 <= legend["dice"] <= 1
    with SessionLocal() as db:
        source = db.get(WorkspaceCase, case.id).source
    assert source["tumor_from_seg"] is True
    assert source.get("tumor_from_model") is not True
    assert result["dice"] is not None
    assert 0 <= result["dice"] <= 1
    assert "Score Dice" in result["detail"]


def test_kaggle_device_fetches_both_masks_and_skips_the_local_binary(clients, monkeypatch):
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "kaggle")
    seen = []

    def remote(image_path, uid, lesion_task, dest, report=None, stop=None):
        seen.append(lesion_task)
        image = sitk.ReadImage(str(image_path))
        labels = np.zeros(tuple(reversed(image.GetSize())), np.uint16)
        labels[0, 0, :16] = 1
        labels[0, 1, :16] = 2
        painted = sitk.GetImageFromArray(labels)
        painted.CopyInformation(image)
        sitk.WriteImage(painted, str(dest / "organs.nii.gz"), True)
        sitk.WriteImage(painted, str(dest / "lesions.nii.gz"), True)

    def runner(*_args, **_kwargs):
        raise AssertionError("local TotalSegmentator")

    monkeypatch.setattr("app.services.kaggle_autoseg.ensure_remote_masks", remote)
    monkeypatch.setattr(exam_autoseg, "class_names", lambda task: {1: "liver", 2: "spleen"} if task == "total" else {1: "lung_nodule"})
    result = exam_autoseg.execute_case(case.id, study, runner=runner, report=lambda *_args, **_fields: None)
    saved = json.loads((image_directory(case) / "organs.json").read_text(encoding="utf-8"))
    assert saved["device"] == "kaggle"
    assert seen == ["lung_nodules"]
    assert "Lésions proposées par lung_nodules" in result["detail"]
    assert "AI lesion detection" in result["detail"]


def test_detection_numbers_the_ai_lesion_after_the_column_was_emptied(clients, monkeypatch):
    from app.lung_api import current_mask, image_for, save_revision
    from app.models import AnnotationHead, AnnotationRevision
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "cpu")
    image = image_for(study)
    blank = np.zeros(tuple(reversed(image.GetSize())), np.uint8)
    with SessionLocal() as db:
        head = db.get(AnnotationHead, study)
        save_revision(db, head, image, blank, "delete-mask", {"scope": "selected_nodule"}, [], changed_nodule=None)
        db.commit()

    def runner(task, source_path, output, *, fast):
        volume = sitk.ReadImage(str(source_path))
        labels = np.zeros(tuple(reversed(volume.GetSize())), np.uint16)
        labels[0, 0, :4] = 1
        painted = sitk.GetImageFromArray(labels)
        painted.CopyInformation(volume)
        sitk.WriteImage(painted, str(output), True)

    monkeypatch.setattr(exam_autoseg, "class_names", lambda task: {1: "liver"} if task == "total" else {1: "lung_nodule"})
    result = exam_autoseg.execute_case(case.id, study, runner=runner, report=lambda *_args, **_fields: None)
    assert result["seeded"] is True
    with SessionLocal() as db:
        head = db.get(AnnotationHead, study)
        saved = db.get(AnnotationRevision, head.revision_id)
    assert [(item["id"], item["name"]) for item in saved.details["nodules"]] == [("N2", "AI lesion detection")]
    assert int(current_mask(head, image)[0, 0, 0]) == 2


def test_a_covered_draft_still_receives_the_algorithm_name(clients, monkeypatch):
    from app.lung_api import current_mask, image_for, save_revision
    from app.models import AnnotationHead, AnnotationRevision
    from app.services import exam_autoseg
    from app.services.nodules import new_nodule
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "cpu")
    image = image_for(study)
    draft = np.zeros(tuple(reversed(image.GetSize())), np.uint8)
    draft[0, 0, :4] = 1
    draft[0, 1, :4] = 1
    nodule = new_nodule(1)
    nodule["name"] = "Tumeur"
    with SessionLocal() as db:
        head = db.get(AnnotationHead, study)
        save_revision(db, head, image, draft, "source-segmentation", {"source": "draft"}, [nodule])
        db.commit()

    def runner(task, source_path, output, *, fast):
        volume = sitk.ReadImage(str(source_path))
        labels = np.zeros(tuple(reversed(volume.GetSize())), np.uint16)
        labels[0, 0, :4] = 1
        painted = sitk.GetImageFromArray(labels)
        painted.CopyInformation(volume)
        sitk.WriteImage(painted, str(output), True)

    monkeypatch.setattr(exam_autoseg, "class_names", lambda task: {1: "liver"} if task == "total" else {1: "lung_nodule"})
    result = exam_autoseg.execute_case(case.id, study, runner=runner, report=lambda *_args, **_fields: None)
    assert "déjà couverte" in result["detail"]
    with SessionLocal() as db:
        head = db.get(AnnotationHead, study)
        saved = db.get(AnnotationRevision, head.revision_id)
        assert [item["name"] for item in saved.details["nodules"]] == ["Tumeur"]
        mask = current_mask(head, image_for(study))
    assert int(mask[0, 0, 0]) == 1
    assert int(mask[0, 1, 0]) == 1
    organs = sitk.GetArrayFromImage(sitk.ReadImage(str(image_directory(case) / "organ_labels.nii.gz")))
    assert int(organs[0, 0, 0]) == 65000
    assert int(organs[0, 1, 0]) != 65000
    assert admin.get(f"/api/lung/studies/{study}").json()["segmentation_file"] is False


def test_ai_segmentation_is_reserved_for_an_administrator(clients, monkeypatch):
    admin, reader, _reviewer = clients
    seen = {}

    def fake(project_id, user_id):
        seen["project"] = project_id
        seen["user"] = user_id
        return {"state": "running", "detail": "Lecture des examens…", "error": "", "total": 0, "done": 0, "skipped": 0, "failed": 0, "current": []}

    monkeypatch.setattr("app.services.cohort_autoseg.start_cohort", fake)
    assert reader.post("/api/projects/liver-ct/ai-segmentation").status_code == 403
    started = admin.post("/api/projects/liver-ct/ai-segmentation")
    assert started.status_code == 202
    assert started.json()["state"] == "running"
    assert seen["project"] == "liver-ct"
    assert admin.get("/api/projects/liver-ct/ai-segmentation").status_code == 200


def test_dice_score_measures_overlap_with_the_reference_segment():
    from app.services.exam_autoseg import dice_score
    predicted = np.zeros((2, 2), dtype=bool)
    reference = np.zeros((2, 2), dtype=bool)
    predicted[0, :] = True
    reference[:, 0] = True
    assert dice_score(predicted, reference) == 0.5
    assert dice_score(predicted, np.zeros((3, 3), dtype=bool)) is None
    assert dice_score(np.zeros((2, 2), dtype=bool), np.zeros((2, 2), dtype=bool)) is None
    from app.services import exam_autoseg
    assert exam_autoseg.output_percent("\x1b[32m 42%|██ | 8/20") == 42
    assert exam_autoseg.output_percent("rien") is None
    assert exam_autoseg.span_percent(4, 46, 50) == 25
    assert exam_autoseg.remote_percent("GPU Kaggle : RUNNING") == 62
    case_id = "progress-case"
    exam_autoseg._status.pop(case_id, None)
    started = time.time() - 30
    exam_autoseg._set_status(case_id, state="running", detail="Segmentation des organes…", percent=10, started_at=started, error="", seeded=False)
    exam_autoseg._set_status(case_id, state="running", percent=4, detail="plus tard")
    assert exam_autoseg.detection_status(case_id)["percent"] == 10
    exam_autoseg._set_status(case_id, state="done", detail="fini", seeded=False)
    exam_autoseg._status[case_id]["finished_at"] = started + 12
    assert exam_autoseg.detection_status(case_id)["elapsed_s"] == 12
    assert exam_autoseg.detection_status(case_id)["percent"] == 100
    exam_autoseg._status.pop(case_id, None)


def test_cancel_stops_the_running_detection(clients, monkeypatch):
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    started = threading.Event()
    release = threading.Event()
    monkeypatch.setattr("app.services.kaggle_autoseg.cancel_remote_session", lambda: None)

    def blocked(case_id, study_id, runner=None, report=None, device=None):
        started.set()
        release.wait(3)
        return {"detail": "ne doit pas remplacer l’annulation", "seeded": False, "dice": None}

    monkeypatch.setattr(exam_autoseg, "execute_case", blocked)
    launched = admin.post(f"/api/studies/{study}/autoseg")
    assert launched.status_code == 202
    assert started.wait(2)
    cancelled = admin.post(f"/api/studies/{study}/autoseg/cancel")
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"
    assert cancelled.json()["detail"] == "Détection annulée."
    release.set()
    deadline = time.time() + 2
    while time.time() < deadline:
        if admin.get(f"/api/studies/{study}/autoseg").json()["state"] == "cancelled":
            break
        time.sleep(0.05)
    assert admin.get(f"/api/studies/{study}/autoseg").json()["state"] == "cancelled"
    exam_autoseg._status.pop(case.id, None)
    exam_autoseg._active_case = None


def test_the_detect_button_can_choose_local_while_the_server_defaults_to_kaggle(clients, monkeypatch):
    from app.services import exam_autoseg
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    seen = {}

    def blocked(case_id, study_id, runner=None, report=None, device=None):
        seen["device"] = device
        return {"detail": "local", "seeded": False, "dice": None}

    monkeypatch.setenv("ONCOMETRA_TOTALSEG_DEVICE", "kaggle")
    monkeypatch.setattr(exam_autoseg, "execute_case", blocked)
    launched = admin.post(f"/api/studies/{study}/autoseg", json={"device": "cpu"})
    assert launched.status_code == 202
    assert launched.json()["device"] == "cpu"
    assert "locale" in launched.json()["detail"]
    deadline = time.time() + 2
    while time.time() < deadline and seen.get("device") != "cpu":
        time.sleep(0.05)
    assert seen["device"] == "cpu"
    refused = admin.post(f"/api/studies/{study}/autoseg", json={"device": "cloud"})
    assert refused.status_code == 422
    exam_autoseg._status.pop(case.id, None)
    exam_autoseg._active_case = None


def _share_patient(case, patient, timepoint, organs=None, lesions=None):
    from app.services.exam_autoseg import series_result_dir
    uid = f"series-{case.id}"
    if organs is not None:
        image = sitk.ReadImage(str(image_directory(case) / "image.nii.gz"))
        dest = series_result_dir(uid)
        dest.mkdir(parents=True, exist_ok=True)
        for name, array in (("organs.nii.gz", organs), ("lesions.nii.gz", lesions)):
            volume = sitk.GetImageFromArray(np.asarray(array, dtype=np.uint16))
            volume.CopyInformation(image)
            sitk.WriteImage(volume, str(dest / name), True)
    with SessionLocal() as db:
        stored = db.get(WorkspaceCase, case.id)
        source = dict(stored.source or {})
        source.update({
            "series_instance_uid": uid,
            "local_path": "tests",
            "local_patient": patient,
            "local_timepoint": timepoint,
        })
        stored.source = source
        db.commit()


def test_the_folder_segmentation_joins_the_column_beside_the_ai_lesion(clients):
    from app.lung_api import current_mask, image_for, save_revision
    from app.models import AnnotationHead
    from app.services.nodules import new_nodule
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    with SessionLocal() as db:
        row = db.get(WorkspaceCase, case.id)
        source = dict(row.source or {})
        source["tumor_from_seg"] = True
        row.source = source
        image = image_for(study)
        mask = np.zeros(tuple(reversed(image.GetSize())), np.uint8)
        mask[0, 0, :4] = 2
        head = db.get(AnnotationHead, study)
        nodule = new_nodule(2)
        nodule["name"] = "AI lesion detection"
        save_revision(db, head, image, mask, "ai-lesion", {"source": "AI lesion detection"}, [nodule], changed_nodule=2)
        db.commit()
    opened = admin.get(f"/api/lung/studies/{study}")
    assert opened.status_code == 200, opened.text
    names = [item["name"] for item in opened.json()["nodules"]]
    assert names == ["AI lesion detection", "Tumeur"]
    again = admin.get(f"/api/lung/studies/{study}")
    assert [item["name"] for item in again.json()["nodules"]] == names
    assert again.json()["version"] == opened.json()["version"]
    with SessionLocal() as db:
        head = db.get(AnnotationHead, study)
        stored = current_mask(head, image_for(study))
    assert int(stored[0, 0, 0]) == 2
    assert int(stored[8, 8, 8]) != 2
    assert int(stored[8, 8, 8]) > 0


def test_the_mask_button_reads_the_folder_segmentation(clients):
    admin, _, _ = clients
    case = fixture_case()
    study = assigned(admin, case)
    response = admin.get(f"/api/studies/{study}/segmentation")
    assert response.status_code == 200, response.text
    payload = response.content
    if payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)
    labels = np.frombuffer(payload, dtype=np.uint8).reshape(24, 24, 24)
    assert int(labels[0, 0, 0]) == 0
    assert int(labels[8, 8, 8]) == 1
    bare = fixture_case()
    (image_directory(bare) / "reference.nii.gz").unlink()
    refused = admin.get(f"/api/studies/{assigned(admin, bare)}/segmentation")
    assert refused.status_code == 404


def test_follow_numbers_one_liver_lesion_across_dates_and_skips_a_bare_exam(clients, monkeypatch):
    admin, _, _ = clients
    patient = "HCC-" + str(uuid4())[:8]
    first, second, bare = fixture_case(), fixture_case(), fixture_case()
    organs = np.full((24, 24, 24), 5, np.uint16)
    lesions = np.zeros((24, 24, 24), np.uint16)
    lesions[8:12, 8:12, 8:12] = 1
    _share_patient(first, patient, "1999-04-30/series-a", organs, lesions)
    _share_patient(second, patient, "1999-06-01/series-b", organs, lesions)
    _share_patient(bare, patient, "1999-08-01/series-c")
    alone = assigned(admin, fixture_case())
    assert admin.post(f"/api/studies/{alone}/lesion-tracking").status_code == 422

    class Identity:
        def warp_labels(self, fixed, moving, labels):
            return np.asarray(labels)

    monkeypatch.setattr("app.services.lesion_tracking.make_registrar", lambda *_args, **_kwargs: Identity())
    study = assigned(admin, second)
    launched = admin.post(f"/api/studies/{study}/lesion-tracking")
    assert launched.status_code == 202
    assert launched.json()["state"] == "running"
    deadline = time.time() + 5
    status = launched.json()
    while time.time() < deadline and status["state"] == "running":
        time.sleep(0.05)
        status = admin.get(f"/api/studies/{study}/lesion-tracking").json()
    assert status["state"] == "done", status
    assert status["percent"] == 100
    assert status["elapsed_s"] >= 0
    assert status["baseline"] == "1999-04-30"
    assert status["skipped"] == ["1999-08-01"]
    assert "1 examen ignoré" in status["detail"]
    rows = {(row["time_id"], row["lesion_id"]): row for row in status["lesions"]}
    assert rows[("1999-04-30", 1)]["status"] == "nouvelle"
    assert rows[("1999-06-01", 1)]["status"] == "stable"
    assigned(admin, first)
    view = admin.get(f"/api/studies/{study}/longitudinal")
    assert view.status_code == 200, view.text
    body = view.json()
    assert [item["time_id"] for item in body["dates"]] == ["1999-04-30", "1999-06-01"]
    assert body["dates"][0]["lesions"][0]["axial_index"] == 10
    assert body["rows"][0]["delta_percent"] == 0
    labels = admin.get(f"/api/studies/{study}/longitudinal/labels", params={"time": "1999-06-01"})
    assert labels.status_code == 200
    assert labels.content
    saved = admin.get(f"/api/studies/{assigned(admin, first)}/lesion-tracking").json()
    assert saved["baseline"] == "1999-04-30"
    assert saved["stored"] is True


def test_a_follow_up_date_is_shown_without_opening_it(clients):
    admin, _, _ = clients
    patient = "HCC-" + str(uuid4())[:8]
    first, second = fixture_case(), fixture_case()
    _share_patient(first, patient, "1999-04-30/series-a")
    _share_patient(second, patient, "1999-06-01/series-b")
    from app.services.lesion_followup import tracking_folder
    folder = tracking_folder(second.id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "tracking.json").write_text(json.dumps({
        "baseline": "1999-04-30",
        "times": ["1999-04-30", "1999-06-01"],
        "lesions": [
            {"lesion_id": 1, "time_id": "1999-04-30", "status": "nouvelle", "volume_cm3": 1.2, "registered_z_mm": 10.4},
            {"lesion_id": 1, "time_id": "1999-06-01", "status": "stable", "volume_cm3": 1.2, "registered_z_mm": 10.4},
        ],
    }), encoding="utf-8")
    study = assigned(admin, second)
    view = admin.get(f"/api/studies/{study}/longitudinal")
    assert view.status_code == 200, view.text
    body = view.json()
    assert [item["time_id"] for item in body["dates"]] == ["1999-04-30", "1999-06-01"]
    assert "study_id" not in body["dates"][0]
    volume = admin.get(f"/api/studies/{study}/longitudinal/volume", params={"time": "1999-04-30"})
    assert volume.status_code == 200, volume.text
    payload = volume.content
    if payload[:2] == b"\x1f\x8b":
        import gzip
        payload = gzip.decompress(payload)
    assert len(payload) == 24 * 24 * 24 * 4
    refused = admin.get(f"/api/studies/{study}/longitudinal/volume", params={"time": "1999-01-01"})
    assert refused.status_code == 404
    from app.oncometra_models import WorkspaceAssignment
    from sqlalchemy import func, select
    with SessionLocal() as db:
        opened = db.scalar(select(func.count()).select_from(WorkspaceAssignment).where(WorkspaceAssignment.case_id == first.id))
    assert opened == 0


def _annotation_mask(client, study, revision_id):
    payload = client.get(f"/api/lung/studies/{study}/mask", params={"revision_id": revision_id}).content
    if payload[:2] == b"\x1f\x8b":
        payload = gzip.decompress(payload)
    return np.frombuffer(payload, dtype=np.uint8).reshape(24, 24, 24).copy()


def test_ai_lesion_matches_for_every_role_and_only_a_brush_lesion_can_be_deleted(clients):
    admin, reader, _ = clients
    case = fixture_case()
    image = sitk.ReadImage(str(image_directory(case) / "image.nii.gz"))
    labels = np.zeros((24, 24, 24), np.uint16)
    labels[0, :, :] = 5
    labels[1, 1, :4] = 65000
    volume = sitk.GetImageFromArray(labels)
    volume.CopyInformation(image)
    sitk.WriteImage(volume, str(image_directory(case) / "organ_labels.nii.gz"), True)
    (image_directory(case) / "organs.json").write_text(json.dumps({
        "legend": [
            {"id": 5, "name": "liver", "label": "liver"},
            {"id": 65000, "name": "lesion", "label": "AI lesion detection", "color": [0, 188, 255]},
        ]
    }), encoding="utf-8")
    with SessionLocal() as db:
        stored = db.get(WorkspaceCase, case.id)
        source = dict(stored.source or {})
        source["tumor_from_seg"] = True
        stored.source = source
        db.commit()
    admin_study = assigned(admin, case)
    reader_study = assigned(reader, case)

    def opened(client, study):
        response = client.get(f"/api/lung/studies/{study}")
        assert response.status_code == 200, response.text
        return response.json()

    admin_state = opened(admin, admin_study)
    reader_state = opened(reader, reader_study)
    assert opened(admin, admin_study)["version"] == admin_state["version"]
    assert opened(reader, reader_study)["version"] == reader_state["version"]

    def region(client, study, state, name):
        label = next(item["label"] for item in state["nodules"] if item["name"] == name)
        return _annotation_mask(client, study, state["revision_id"]) == label

    assert np.array_equal(
        region(admin, admin_study, admin_state, "AI lesion detection"),
        region(reader, reader_study, reader_state, "AI lesion detection"),
    )
    assert int(region(reader, reader_study, reader_state, "AI lesion detection").sum()) == 4
    assert np.array_equal(
        region(admin, admin_study, admin_state, "Tumeur"),
        region(reader, reader_study, reader_state, "Tumeur"),
    )
    base = f"/api/lung/studies/{reader_study}"
    ai_label = next(item["label"] for item in reader_state["nodules"] if item["name"] == "AI lesion detection")
    tumor_label = next(item["label"] for item in reader_state["nodules"] if item["name"] == "Tumeur")
    version = reader_state["version"]
    for label in (ai_label, tumor_label):
        assert reader.post(f"{base}/delete-mask", json={"version": version, "nodule_label": label}).status_code == 409
        assert reader.post(f"{base}/clear", json={"version": version, "nodule_label": label}).status_code == 409
        assert reader.post(f"{base}/strokes", json={
            "version": version, "nodule_label": label, "plane": "axial", "slice_index": 2,
            "points": [[2, 2], [3, 3]], "radius_mm": 2, "erase": True,
        }).status_code == 409
    assert admin.post(f"/api/lung/studies/{admin_study}/delete-mask", json={
        "version": admin_state["version"], "nodule_label": next(item["label"] for item in admin_state["nodules"] if item["name"] == "AI lesion detection"),
    }).status_code == 409
    added = reader.post(f"{base}/nodules", json={"version": version})
    assert added.status_code == 200, added.text
    added_body = added.json()
    brush = next(item for item in added_body["nodules"] if item.get("origin") == "brush")
    painted = reader.post(f"{base}/strokes", json={
        "version": added_body["version"], "nodule_label": brush["label"], "plane": "axial", "slice_index": 12,
        "points": [[12, 12], [14, 13]], "radius_mm": 2,
    })
    assert painted.status_code == 200, painted.text
    deleted = reader.post(f"{base}/delete-mask", json={"version": painted.json()["version"], "nodule_label": brush["label"]})
    assert deleted.status_code == 200, deleted.text
    remaining = {item["name"] for item in deleted.json()["nodules"]}
    assert remaining == {"AI lesion detection", "Tumeur"}
    kept = _annotation_mask(reader, reader_study, deleted.json()["revision_id"])
    assert int((kept == ai_label).sum()) == 4
