"""Authenticated Oncometra demonstration using the versioned annotation engine.

The app runs as one local process. Metadata lives in SQLite and images live
under APP_STORAGE_ROOT. Clinical validation is a separate gate.
"""

from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import csv
import gzip
import hashlib
import hmac
import io
import json
import logging
import os
from pathlib import Path
import secrets
import shutil
import threading
import tempfile
import zipfile
from uuid import UUID, uuid4

import numpy as np
import SimpleITK as sitk
from fastapi import FastAPI, Depends, HTTPException, Request, Response, UploadFile, File, Form
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError

from app.db import Base, engine, SessionLocal
from app.models import (
    Patient, StudyRecord, WorklistItem, Report, AiTask, AiArtifact, Appointment,
    BillingItem, ViewerMeasurement, AnnotationHead, AnnotationRevision, AnnotationReviewEvent,
    AnnotationTaskEvent, LungSegmentationJob,
)
from app.oncometra_models import WorkspaceUser, WorkspaceSession, WorkspaceCase, WorkspaceAssignment, WorkspaceFeatureJob, WorkspaceAudit
from app.oncometra_models import WorkspaceProject, CaseSourceLink, ProjectDataset, CatalogDataset
from app.platform_services import seed_projects, visible_projects, project_payload, prepare_import_link
from app import lung_api as lung
from app.services.annotation_review import annotation_db, latest_task_event, task_status, actor_for
from app.services.storage import DATA_ROOT
from app.services.feature_protocol import FeatureRequest

ROOT = Path(__file__).resolve().parents[1]
COOKIE = "oncometra_session"
SECURE = os.getenv("COOKIE_SECURE") == "true"
PROJECTS = [
    {"id": "pancreas-ct", "name": "Pancreas", "modality": "CT", "target": "Pancreatic tumor", "color": "#2a86ff"},
    {"id": "liver-ct", "name": "Liver", "modality": "CT", "target": "Liver tumor", "color": "#00a6a0"},
    {"id": "lung-ct", "name": "Lung", "modality": "CT", "target": "Lung tumor", "color": "#527dea"},
    {"id": "brain-mr", "name": "Brain", "modality": "MR", "target": "Tumor and associated subregions", "color": "#8c71c5"},
    {"id": "brain-ct", "name": "Brain", "modality": "CT", "target": "Brain tumor", "color": "#7493aa", "pending": "A rights-cleared tumor-positive CT case is required."},
    {"id": "colon-ct", "name": "Colon", "modality": "CT", "target": "Colon primary tumor", "color": "#d18640"},
    {"id": "rectum-mr", "name": "Rectum", "modality": "MR", "target": "Rectal tumor", "color": "#ab7290", "pending": "TCGA-READ MRI selection awaits image and tumor verification."},
]
PROJECT_IDS = [project["id"] for project in PROJECTS]
_feature_slot = threading.Lock()
_login_attempts = {}
_login_lock = threading.Lock()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def password_hash(password, salt=None):
    salt = salt or secrets.token_hex(16)
    value = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600000).hex()
    return f"{salt}${value}"


def user_payload(user):
    return {"id": user.id, "name": user.name, "username": user.username, "role": user.role,
            "projects": user.projects, "identity_mode": "authenticated"}


def audit(db, user, action, subject=None, details=None):
    db.add(WorkspaceAudit(user_id=user.id, action=action, subject_id=subject, details=details or {}))


def current_user(request: Request):
    token = request.cookies.get(COOKIE, "")
    with SessionLocal() as db:
        session = db.get(WorkspaceSession, digest(token)) if token else None
        if not session or session.expires_at <= datetime.utcnow():
            raise HTTPException(401, "Sign in to continue")
        user = db.get(WorkspaceUser, session.user_id)
        if not user:
            raise HTTPException(401, "Session no longer valid")
        return user


def require_admin(user):
    if user.role != "admin":
        raise HTTPException(403, "Administrator access required")


def can_review(user):
    # The initial owner is explicitly a reviewer + administrator in this demo.
    return user.role in ("reviewer", "admin")


def require_project(user, project_id):
    with SessionLocal() as db:
        if not db.get(WorkspaceProject, project_id):
            raise HTTPException(404, "Project not found")
    if user.role != "admin" and project_id not in user.projects:
        raise HTTPException(403, "Project access required")


def get_assignment(db, study_id, user):
    assignment = db.get(WorkspaceAssignment, str(study_id))
    if not assignment:
        raise HTTPException(404, "Assignment not found")
    case = db.get(WorkspaceCase, assignment.case_id)
    require_project(user, case.project_id)
    if assignment.user_id != user.id and not can_review(user):
        raise HTTPException(403, "This is another reader's independent assignment")
    return assignment, case


def workspace_db(request: Request, user=Depends(current_user)):
    with SessionLocal() as db:
        actor = user_payload(user)
        if user.role == "admin":
            actor["role"] = "reviewer"
        db.info["annotation_actor"] = actor
        if "study_id" in request.path_params:
            assignment, case = get_assignment(db, request.path_params["study_id"], user)
            own = assignment.user_id == user.id
            action = request.url.path.rsplit("/", 1)[-1]
            db.info["read_only_annotation"] = not own
            db.info["independent_approval"] = not own
            if request.method not in ("GET", "HEAD"):
                if action in ("approve", "undo-approval"):
                    if not can_review(user) or own:
                        raise HTTPException(403, "Approval requires a different reviewer from the annotator")
                elif action == "reopen" and can_review(user):
                    pass
                elif action == "open" and not own:
                    pass
                elif not own:
                    raise HTTPException(403, "Use adjudication to create your own editable copy")
            db.info["workspace_case"] = case.id
        yield db


def state_for(db, assignment):
    head = db.get(AnnotationHead, assignment.study_id)
    event = latest_task_event(db, head) if head else None
    status = task_status(head, event) if head else "new"
    revision = db.get(AnnotationRevision, head.revision_id) if head and head.revision_id else None
    lesions = [n for n in (revision.details.get("nodules", []) if revision else []) if n.get("voxel_count", 0)]
    return {"status": status, "version": head.version if head else 0,
            "revision_id": head.revision_id if head else None, "lesions": len(lesions),
            "volume_ml": sum(n.get("volume_ml", 0) for n in lesions)}


def assignment_payload(db, assignment):
    case = db.get(WorkspaceCase, assignment.case_id)
    owner = db.get(WorkspaceUser, assignment.user_id)
    return {"id": assignment.study_id, "case_id": case.id, "project_id": case.project_id,
            "patient_id": case.patient_id, "modality": case.modality, "reader": owner.name,
            "user_id": owner.id, "kind": assignment.kind,
            "guidelines": assignment.provenance.get("guidelines", ""),
            "project_version": assignment.provenance.get("project_version"), **state_for(db, assignment)}


def _remember_seg_status(case) -> bool:
    source = dict(case.source or {})
    if "seg_present" in source and "seg_used" in source:
        return False
    present = False
    folder, timepoint = source.get("local_path"), source.get("local_timepoint")
    if folder and timepoint:
        try:
            from app.services.dicom_seg import study_has_seg
            from app.services.local_dicom_import import resolve_data_dir
            series = (resolve_data_dir(folder) / timepoint).resolve()
            present = series.is_dir() and study_has_seg(series)
        except Exception:
            present = False
    source["seg_present"] = present
    source["seg_used"] = bool(source.get("tumor_from_seg"))
    case.source = source
    return True


def image_directory(case):
    return DATA_ROOT / "workspace" / "cases" / case.id


def _seed_tumor_overlay(db, study_id, reference: Path, user):
    """Add the folder segmentation to the lesion column without replacing another lesion."""
    from fastapi import HTTPException
    from app.models import AnnotationRevision
    from app.services.nodules import MAX_NODULE_LABEL, new_nodule
    if not reference.is_file():
        return
    head = db.get(AnnotationHead, study_id)
    if head is None:
        return
    try:
        lung.check_editable(db, head)
        image = lung.image_for(study_id)
    except HTTPException:
        return
    segment = sitk.GetArrayFromImage(sitk.ReadImage(str(reference))) > 0
    if segment.shape != tuple(reversed(image.GetSize())) or not int(segment.sum()):
        return
    mask = lung.current_mask(head, image)
    if mask.shape != segment.shape:
        return
    if head.revision_id:
        nodules = lung.nodules_for(db, head)
        if any(item.get("name") == "Tumeur" for item in nodules):
            return
        revision = db.get(AnnotationRevision, head.revision_id)
        used = [int(item["label"]) for item in nodules]
        if revision is not None:
            used.append(int((revision.details or {}).get("max_nodule_label") or 0))
        label = max(used, default=0) + 1
        if label > MAX_NODULE_LABEL:
            return
    else:
        nodules = []
        label = 1
    nodule = new_nodule(label)
    nodule["name"] = "Tumeur"
    nodule["color"] = [220, 38, 38]
    nodule["origin"] = "reference"
    painted = segment & ((mask == 0) | (mask == label))
    if int(painted.sum()):
        mask[painted] = np.uint8(label)
    db.info["annotation_actor"] = user_payload(user)
    lung.save_revision(db, head, image, mask, "source-segmentation",
                       {"source": "DICOM SEG tumor", "nodule_label": label}, [*nodules, nodule], changed_nodule=label)


def create_assignment(db, case, user, kind="reader", source=None):
    existing = db.scalar(select(WorkspaceAssignment).where(WorkspaceAssignment.case_id == case.id,
                         WorkspaceAssignment.user_id == user.id, WorkspaceAssignment.kind == kind))
    if existing:
        return existing
    study_id = str(uuid4())
    patient = db.scalar(select(Patient).where(Patient.patient_id == case.patient_id))
    if not patient:
        patient = Patient(patient_id=case.patient_id, display_name=case.patient_id)
        db.add(patient)
        db.flush()
    folder = lung.store.study_dir(study_id)
    folder.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(image_directory(case) / "image.nii.gz", folder / "baseline.nii.gz")
    original_dicom = image_directory(case) / "original-dicom.zip"
    if original_dicom.exists():
        lung.store.dicom_archive_path(study_id).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original_dicom, lung.store.dicom_archive_path(study_id))
    lung.store.write_meta(study_id, {"patient_id": case.patient_id, "modality": case.modality,
                                   "description": case.source.get("sequence") or case.project_id,
                                   "source": case.source, "comparison_uploaded": False})
    study = StudyRecord(id=study_id, patient_pk=patient.id, accession_number=study_id,
                        modality=case.modality, description=case.source.get("sequence") or case.project_id,
                        body_part=case.project_id.split("-")[0], baseline_path=str(folder / "baseline.nii.gz"))
    db.add(study)
    db.flush()
    db.add(WorklistItem(study_id=study_id, status="new", assignee=user.name))
    project = db.get(WorkspaceProject, case.project_id)
    provenance = {"project_version": project.version, "guidelines": project.guidelines,
                  "cancer_origin": project.cancer_origin, "lesion_sites": project.lesion_sites}
    if source:
        provenance.update({"source_assignment": source.study_id, "source_revision": state_for(db, source)["revision_id"]})
    assignment = WorkspaceAssignment(study_id=study_id, case_id=case.id, user_id=user.id, kind=kind, provenance=provenance)
    db.add(assignment)
    db.add(AnnotationHead(study_id=study_id, version=0))
    db.commit()
    if source:
        source_head = db.get(AnnotationHead, source.study_id)
        if source_head and source_head.revision_id:
            db.info["annotation_actor"] = {**user_payload(user), "role": "reviewer"}
            image = lung.image_for(study_id)
            lung.save_revision(db, db.get(AnnotationHead, study_id), image, lung.current_mask(source_head, image),
                "adjudication-copy", assignment.provenance, lung.nodules_for(db, source_head))
    return assignment


class BootstrapUser(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{2,79}$")
    name: str = Field(min_length=1, max_length=120)
    password_hash: str = Field(pattern=r"^[a-f0-9]{32}\$[a-f0-9]{64}$")
    role: str = Field(pattern=r"^(junior_annotator|senior_annotator|reviewer|admin)$")


def demo_case_keys():
    keys = set()
    for manifest in (ROOT / "demo-cases").glob("*/case.json"):
        info = json.loads(manifest.read_text())
        keys.add((info["project_id"], info["patient_id"]))
    return keys


def _storage_path(path):
    resolved = Path(path).resolve()
    root = DATA_ROOT.resolve()
    if resolved != root and root not in resolved.parents:
        raise RuntimeError(f"Refusing to delete a path outside storage: {resolved}")
    return resolved


_STUDY_ROWS = (
    WorkspaceFeatureJob, LungSegmentationJob, AnnotationTaskEvent, AnnotationReviewEvent,
    AnnotationRevision, ViewerMeasurement, AiArtifact, AiTask, Report, Appointment,
    BillingItem, WorklistItem, AnnotationHead, WorkspaceAssignment,
)


def _drop_studies(db, study_ids):
    if not study_ids:
        return
    for model in _STUDY_ROWS:
        db.execute(delete(model).where(model.study_id.in_(study_ids)))
    db.execute(delete(StudyRecord).where(StudyRecord.id.in_(study_ids)))


def remove_storage(path):
    """Delete one workspace file or folder. A path outside storage is refused."""
    target = _storage_path(path)
    if not target.exists():
        return
    if target.is_file():
        target.unlink()
        return
    shutil.rmtree(target)


def delete_opened_cohort(db, project_id: str):
    """Remove one opened cohort. The catalog dataset, its index and its manifest stay."""
    from app.services.cohort_autoseg import cohort_status, forget_cohort
    from app.services.lesion_followup import _tracking_dir, patient_token

    project = db.get(WorkspaceProject, project_id)
    if project is None:
        raise HTTPException(404, "Cohorte introuvable.")
    link = db.scalar(select(ProjectDataset).where(ProjectDataset.project_id == project_id))
    if link is None:
        raise HTTPException(409, "Cette entrée n’est pas une cohorte ouverte depuis un dataset.")
    if cohort_status(project_id).get("state") == "running":
        raise HTTPException(409, "La segmentation IA de cette cohorte est en cours. Attendez la fin du calcul avant de la supprimer.")
    dataset_id = link.dataset_id
    cases = list(db.scalars(select(WorkspaceCase).where(WorkspaceCase.project_id == project_id)))
    case_ids = [case.id for case in cases]
    paths = [image_directory(case) for case in cases]
    seen = set()
    for case in cases:
        token = patient_token(case)
        if token in seen:
            continue
        seen.add(token)
        paths.append(_tracking_dir(token))
    study_ids = list(db.scalars(select(WorkspaceAssignment.study_id).where(
        WorkspaceAssignment.case_id.in_(case_ids)))) if case_ids else []
    paths.extend(lung.store.study_dir(study_id) for study_id in study_ids)
    _drop_studies(db, study_ids)
    db.execute(delete(CaseSourceLink).where(CaseSourceLink.project_id == project_id))
    db.flush()
    for case in cases:
        patient = db.scalar(select(Patient).where(Patient.patient_id == case.patient_id))
        db.delete(case)
        db.flush()
        if patient and not db.scalar(select(StudyRecord.id).where(StudyRecord.patient_pk == patient.id)):
            db.delete(patient)
    for account in db.scalars(select(WorkspaceUser)):
        current = list(account.projects or [])
        if project_id in current:
            account.projects = [item for item in current if item != project_id]
    db.execute(delete(ProjectDataset).where(ProjectDataset.project_id == project_id))
    paths.append(forget_cohort(project_id))
    db.delete(project)
    return dataset_id, paths


def retire_seeded_demo_cases(db):
    """Remove MSD demonstration volumes seeded into the workspace.

    Projects stay. Cases the user imported under another source stay.
    """
    keys = demo_case_keys()
    cases = [case for case in db.scalars(select(WorkspaceCase))
             if (case.project_id, case.patient_id) in keys
             and (case.source or {}).get("source") == "Medical Segmentation Decathlon"]
    if not cases:
        return []
    case_ids = [case.id for case in cases]
    study_ids = list(db.scalars(select(WorkspaceAssignment.study_id).where(WorkspaceAssignment.case_id.in_(case_ids))))
    paths = [image_directory(case) for case in cases]
    paths.extend(lung.store.study_dir(study_id) for study_id in study_ids)
    _drop_studies(db, study_ids)
    if case_ids:
        db.execute(delete(CaseSourceLink).where(CaseSourceLink.case_id.in_(case_ids)))
    db.flush()
    for case in cases:
        patient = db.scalar(select(Patient).where(Patient.patient_id == case.patient_id))
        if patient and not db.scalar(select(StudyRecord.id).where(StudyRecord.patient_pk == patient.id)):
            db.delete(patient)
        db.delete(case)
    return paths


def import_demo_cases(db):
    for manifest in sorted((ROOT / "demo-cases").glob("*/case.json")):
        info = json.loads(manifest.read_text())
        if db.scalar(select(WorkspaceCase).where(WorkspaceCase.project_id == info["project_id"], WorkspaceCase.patient_id == info["patient_id"])):
            continue
        case = WorkspaceCase(id=str(uuid4()), project_id=info["project_id"], patient_id=info["patient_id"], modality=info["modality"], source=info)
        destination = image_directory(case)
        destination.mkdir(parents=True, exist_ok=True)
        for name in ("image.nii.gz", "reference.nii.gz"):
            data = (manifest.parent / name).read_bytes()
            if hashlib.sha256(data).hexdigest() != info[name + "_sha256"]:
                raise RuntimeError(f"Demo asset checksum mismatch: {manifest.parent.name}/{name}")
            (destination / name).write_bytes(data)
        db.add(case)


def seed_demo():
    Base.metadata.create_all(engine)
    from app.platform_services import ensure_imaging_index_schema
    ensure_imaging_index_schema(engine)
    removed_paths = []
    with SessionLocal() as db:
        seed_projects(db, PROJECTS)
        # Restarted work is never falsely reported as finished.
        for job in db.scalars(select(WorkspaceFeatureJob).where(WorkspaceFeatureJob.status.in_(["running", "queued"]))):
            job.status, job.error = "failed", "Worker restarted. Run extraction again; no result was published."
        if not db.scalar(select(WorkspaceUser).limit(1)):
            password = os.getenv("ONCOMETRA_ADMIN_PASSWORD")
            if not password:
                password = secrets.token_urlsafe(24)
                DATA_ROOT.mkdir(parents=True, exist_ok=True)
                secret_path = DATA_ROOT / "admin-password.txt"
                secret_path.write_text(password)
                secret_path.chmod(0o600)
            if len(password) < 12:
                raise RuntimeError("ONCOMETRA_ADMIN_PASSWORD must be at least 12 characters")
            db.add(WorkspaceUser(username="saad", name="Saad Slimani", password_hash=password_hash(password),
                                 role="admin", projects=PROJECT_IDS))
        for entry in json.loads(os.getenv("ONCOMETRA_BOOTSTRAP_USERS", "[]")):
            account = BootstrapUser.model_validate(entry)
            if not db.scalar(select(WorkspaceUser).where(WorkspaceUser.username == account.username)):
                db.add(WorkspaceUser(**account.model_dump(), projects=PROJECT_IDS))
        if os.getenv("ONCOMETRA_SEED_DEMO_CASES") == "true":
            import_demo_cases(db)
        else:
            removed_paths = retire_seeded_demo_cases(db)
        db.commit()
    for path in removed_paths:
        target = _storage_path(path)
        if target.exists():
            shutil.rmtree(target)


@asynccontextmanager
async def lifespan(app):
    seed_demo()
    lung.recover_jobs()
    stop_catalog = threading.Event()
    catalog_thread = None
    if os.getenv("CATALOG_WORKER_MODE", "external") == "inline":
        from app.catalog_worker import loop
        catalog_thread = threading.Thread(target=loop, args=(stop_catalog,), daemon=True)
        catalog_thread.start()
    yield
    stop_catalog.set()
    if catalog_thread:
        catalog_thread.join(timeout=2)
    lung.stop_jobs()


app = FastAPI(title="Oncometra Imaging Workspace", version="0.3.0", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.dependency_overrides[annotation_db] = workspace_db


@app.middleware("http")
async def boundaries(request, call_next):
    length = request.headers.get("content-length")
    if length and (not length.isdigit() or int(length) > 270 * 1024 * 1024):
        return JSONResponse({"detail": "Request exceeds the 256-MB demo upload limit"}, status_code=413)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and origin != str(request.base_url).rstrip("/"):
            return JSONResponse({"detail": "Cross-origin writes are not allowed"}, status_code=403)
    try:
        if request.url.path.startswith("/api/") and request.url.path != "/api/auth/login":
            current_user(request)
    except HTTPException as error:
        return JSONResponse({"detail": error.detail}, status_code=error.status_code)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "same-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
def health():
    return {"status": "ok", "application": "oncometra", "version": "0.3.0"}


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=80)
    password: str = Field(min_length=1, max_length=200)


@app.post("/api/auth/login")
def login(req: Login, request: Request, response: Response):
    key = (request.client.host if request.client else "unknown", req.username.lower())
    now = datetime.utcnow()
    with _login_lock:
        recent = [t for t in _login_attempts.get(key, []) if (now - t).total_seconds() < 300]
        if len(recent) >= 10:
            raise HTTPException(429, "Too many attempts. Try again in five minutes.")
        _login_attempts[key] = recent + [now]
        if len(_login_attempts) > 5000:
            _login_attempts.clear()
    with SessionLocal() as db:
        user = db.scalar(select(WorkspaceUser).where(WorkspaceUser.username == req.username.lower()))
        saved = user.password_hash if user else password_hash("invalid")
        if not hmac.compare_digest(password_hash(req.password, saved.split("$")[0]), saved) or not user:
            raise HTTPException(401, "Username or password is incorrect")
        token = secrets.token_urlsafe(32)
        db.add(WorkspaceSession(token_hash=digest(token), user_id=user.id, expires_at=now + timedelta(hours=12)))
        audit(db, user, "signed_in")
        db.commit()
        response.set_cookie(COOKIE, token, max_age=43200, httponly=True, secure=SECURE, samesite="strict")
        return user_payload(user)


@app.post("/api/auth/logout")
def logout(request: Request, response: Response, user=Depends(current_user)):
    with SessionLocal() as db:
        session = db.get(WorkspaceSession, digest(request.cookies.get(COOKIE, "")))
        if session:
            db.delete(session)
            db.commit()
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.get("/api/auth/me")
def me(user=Depends(current_user)):
    return user_payload(user)


@app.get("/api/lung/identities")
def identity(user=Depends(current_user)):
    actor = user_payload(user)
    if user.role == "admin":
        actor["role"] = "reviewer"
    return {"current": actor, "identities": [actor], "notice": "Authenticated account. Final approval requires an independent reviewer."}


@app.get("/api/workspace")
def overview(user=Depends(current_user)):
    with SessionLocal() as db:
        available_projects = visible_projects(db, user)
        cases = list(db.scalars(select(WorkspaceCase).where(WorkspaceCase.project_id.in_([p.id for p in available_projects]))))
        if any(_remember_seg_status(case) for case in cases):
            db.commit()
        assignments = list(db.scalars(select(WorkspaceAssignment).where(WorkspaceAssignment.case_id.in_([case.id for case in cases]))))
        visible = assignments if can_review(user) else [a for a in assignments if a.user_id == user.id]
        rows = [assignment_payload(db, assignment) for assignment in visible]
        project_ids = [stored.id for stored in available_projects]
        links = {row.project_id: row.dataset_id for row in db.scalars(select(ProjectDataset).where(ProjectDataset.project_id.in_(project_ids)))} if project_ids else {}
        linked = {row.id: row for row in db.scalars(select(CatalogDataset).where(CatalogDataset.id.in_(set(links.values()))))} if links else {}
        projects = []
        for stored_project in available_projects:
            project = project_payload(stored_project)
            project_cases = [case for case in cases if case.project_id == project["id"]]
            project_rows = [row for row in rows if row["project_id"] == project["id"]]
            dataset = linked.get(links.get(project["id"]))
            if dataset:
                project["dataset"] = {"id": dataset.id, "name": dataset.name, "commercial_use": dataset.commercial_use,
                    "access": dataset.access, "segmentations": dataset.segmentations, "license_name": dataset.license_name}
            projects.append({**project, "cases": len(project_cases), "assignments": len(project_rows),
                "completed": len({r["case_id"] for r in project_rows if r["status"] in ("completed", "approved")}),
                "approved": len({r["case_id"] for r in project_rows if r["status"] == "approved"}),
                "lesion_observations": sum(r["lesions"] for r in project_rows),
                "in_progress": sum(r["status"] == "in_progress" for r in project_rows)})
        return {"projects": projects, "assignments": rows,
            "cases": [{"id": c.id, "project_id": c.project_id, "patient_id": c.patient_id,
                       "modality": c.modality, "source": c.source} for c in cases],
            "storage": "ephemeral" if os.getenv("DEMO_EPHEMERAL", "false") == "true" else "persistent",
            "notice": "Public de-identified cohorts. Not a clinical decision system.",
            "counts_scope": "Visible assignments. Lesion counts are reader observations, not adjudicated unique tumors."}


@app.get("/api/worklist")
def viewer_worklist(user=Depends(current_user)):
    rows = overview(user)["assignments"]
    return {"items": [{**row, "study_id": row["id"], "patient": {"patient_id": row["patient_id"]},
                       "description": row["project_id"], "annotation_status": row["status"],
                       "worklist": {"status": row["status"]}} for row in rows]}


@app.get("/api/cases/{case_id}/preview")
def preview(case_id: UUID, user=Depends(current_user)):
    from PIL import Image
    with SessionLocal() as db:
        case = db.get(WorkspaceCase, str(case_id))
        if not case:
            raise HTTPException(404, "Case not found")
        require_project(user, case.project_id)
        directory = image_directory(case)
        path = directory / "preview.png"
        if not path.exists():
            volume = sitk.GetArrayFromImage(sitk.ReadImage(str(directory / "image.nii.gz")))
            mask_path = directory / "reference.nii.gz"
            mask = sitk.GetArrayFromImage(sitk.ReadImage(str(mask_path))) if mask_path.exists() else np.zeros_like(volume, dtype=np.uint8)
            z = int(np.argmax(np.count_nonzero(mask, axis=(1, 2)))) if mask.any() else volume.shape[0] // 2
            level, width = (-600, 1500) if case.project_id == "lung-ct" else (40, 400)
            if case.modality == "MR":
                lo, hi = np.percentile(volume, [1, 99])
                level, width = (lo + hi) / 2, max(1, hi - lo)
            values = (np.clip((volume[z] - level + width / 2) / width, 0, 1) * 255).astype(np.uint8)
            rgb = np.repeat(values[..., None], 3, axis=2)
            selected = mask[z] > 0
            rgb[selected] = (rgb[selected] * .55 + np.array([40, 155, 242]) * .45).astype(np.uint8)
            output = Image.fromarray(rgb)
            output.thumbnail((400, 240))
            output.save(path)
        return FileResponse(path)


@app.post("/api/import", status_code=201)
async def import_images(project_id: str = Form(...), patient_id: str = Form(...),
                        deidentified: bool = Form(False), files: list[UploadFile] = File(...),
                        cohort_item_id: str = Form(""), user=Depends(current_user)):
    from app.services.imaging import discover_dicom_series, read_dicom_series_from_dir
    from app.services.dicom_archive import stage_dicom_inputs, preserve_series
    require_project(user, project_id)
    if not deidentified or not 1 <= len(files) <= 3000 or not 1 <= len(patient_id.strip()) <= (120 if cohort_item_id else 80):
        raise HTTPException(422, "Provide a case ID and confirm de-identification; maximum 3,000 files")
    with tempfile.TemporaryDirectory() as temporary, SessionLocal() as db:
        project = project_payload(db.get(WorkspaceProject, project_id))
        cohort_item, dataset = prepare_import_link(db, project_id, cohort_item_id) if cohort_item_id else (None, None)
        if cohort_item and (cohort_item.modality != project["modality"] or cohort_item.patient_id != patient_id.strip()):
            raise HTTPException(422, "The manifest patient ID and modality must match this import")
        source, flat = Path(temporary) / "uploads", Path(temporary) / "dicom"
        source.mkdir()
        total = 0
        for index, upload in enumerate(files):
            name = Path((upload.filename or "image.dcm").replace("\\", "/")).name
            if name.startswith("."):
                continue
            suffix = ".nii.gz" if name.endswith(".nii.gz") else Path(name).suffix.lower()
            path = source / f"{index:05d}{suffix}"
            with path.open("wb") as output:
                while chunk := await upload.read(1024 * 1024):
                    total += len(chunk)
                    if total > 256 * 1024 * 1024:
                        raise HTTPException(413, "This demo accepts up to 256 MB per batch")
                    output.write(chunk)
        nifti = list(source.glob("*.nii*"))
        candidates = []
        try:
            if nifti:
                if len(files) != 1:
                    raise ValueError("Import one NIfTI separately from DICOM files")
                candidates = [(None, {"modality": project["modality"], "series_description": "NIfTI upload"}, nifti[0])]
            else:
                stage_dicom_inputs(source, flat)
                candidates = [(item["series_id"], item, None) for item in discover_dicom_series(flat)]
            if not candidates or len(candidates) > 20:
                raise ValueError("Select a batch with 1-20 CT/MRI series")
            if cohort_item and len(candidates) != 1:
                raise ValueError("Link one imaging series at a time to its cohort identity")
            imported, errors = [], []
            for index, (series_id, metadata, nifti_path) in enumerate(candidates):
                if metadata.get("modality") != project["modality"]:
                    errors.append("Series modality does not match the project")
                    continue
                if cohort_item and series_id and cohort_item.series_uid and series_id != cohort_item.series_uid:
                    raise ValueError("DICOM SeriesInstanceUID does not match the selected cohort item")
                if cohort_item and series_id and cohort_item.study_uid and metadata.get("study_instance_uid") != cohort_item.study_uid:
                    raise ValueError("DICOM StudyInstanceUID does not match the selected cohort item")
                case_id = patient_id.strip() + (f"-S{index + 1}" if len(candidates) > 1 else "")
                if cohort_item:
                    case_id = patient_id.strip()[:60] + "-" + cohort_item.id
                if db.scalar(select(WorkspaceCase).where(WorkspaceCase.project_id == project_id, WorkspaceCase.patient_id == case_id)):
                    errors.append(f"Case ID already exists: {case_id}")
                    continue
                # Check headers before materializing a NIfTI volume on a small instance.
                if nifti_path:
                    reader = sitk.ImageFileReader()
                    reader.SetFileName(str(nifti_path))
                    reader.ReadImageInformation()
                    if reader.GetDimension() != 3 or np.prod(reader.GetSize()) > 20_000_000:
                        raise ValueError("Demo volumes must be scalar 3D and at most 20 million voxels")
                    image = reader.Execute()
                else:
                    names = sitk.ImageSeriesReader.GetGDCMSeriesFileNames(str(flat), series_id)
                    reader = sitk.ImageFileReader()
                    reader.SetFileName(names[0])
                    reader.ReadImageInformation()
                    if np.prod(reader.GetSize()) * len(names) > 20_000_000:
                        errors.append(f"Series {index + 1} exceeds the 20-million-voxel demo limit")
                        continue
                    image = read_dicom_series_from_dir(flat, series_id)
                lung.validate_image(image)
                if not np.isfinite(sitk.GetArrayViewFromImage(image)).all():
                    raise ValueError("Nonfinite image intensities are unsupported")
                image = sitk.DICOMOrient(image, "LPS")
                if not np.allclose(image.GetDirection(), np.eye(3).ravel(), atol=1e-4):
                    raise ValueError("Oblique acquisitions require a validated resampling step; not supported in this demo")
                case = WorkspaceCase(id=str(uuid4()), project_id=project_id, patient_id=case_id,
                    modality=project["modality"], source={"source": "User-supplied de-identified images", "license": "User-provided; rights attested",
                        "sequence": metadata.get("series_description"), "derived": bool(nifti_path),
                        "series_instance_uid": metadata.get("series_instance_uid"), "reference_voxels": 0})
                if cohort_item:
                    case.source = {**case.source, "dataset_id": dataset.id, "cohort_item_id": cohort_item.id,
                        "source": dataset.name, "source_url": dataset.url, "license": dataset.license_name,
                        "source_patient_id": cohort_item.patient_id,
                        "study_uid": metadata.get("study_instance_uid") or cohort_item.study_uid,
                        "series_uid": series_id or cohort_item.series_uid, "visit": cohort_item.visit,
                        "catalog_version": dataset.version, "commercial_use": dataset.commercial_use,
                        "identity_verified_by": ("DICOM manifest UID match" if series_id and
                            (cohort_item.series_uid or cohort_item.study_uid) else
                            "Uploader supplied manifest (DICOM)" if series_id else
                            "Uploader supplied manifest (NIfTI)")}
                folder = image_directory(case)
                folder.mkdir(parents=True, exist_ok=True)
                sitk.WriteImage(image, str(folder / "image.nii.gz"), True)
                if series_id:
                    preserve_series(flat, series_id, folder / "original-dicom.zip")
                db.add(case)
                audit(db, user, "images_imported", case.id, {"project": project_id, "modality": case.modality})
                try:
                    if cohort_item:
                        db.flush()
                        db.add(CaseSourceLink(case_id=case.id, project_id=project_id, cohort_item_id=cohort_item.id))
                    db.commit()
                except IntegrityError:
                    db.rollback()
                    shutil.rmtree(folder, ignore_errors=True)
                    raise HTTPException(409, "This cohort image was imported concurrently. Existing work was preserved.")
                imported.append(case.id)
            if not imported:
                raise HTTPException(422, "; ".join(errors) or "No supported series")
            return {"case_ids": imported, "warnings": errors}
        except (ValueError, RuntimeError) as error:
            raise HTTPException(422, str(error)) from error


class LocalFolderImport(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    deidentified: bool = False


@app.post("/api/projects/{project_id}/import-folder", status_code=202)
def begin_local_import(project_id: str, req: LocalFolderImport, user=Depends(current_user)):
    from app.services.local_dicom_import import start_folder_import
    require_project(user, project_id)
    if not req.deidentified:
        raise HTTPException(422, "Confirmez que ces images sont dé-identifiées et autorisées.")
    try:
        return start_folder_import(project_id, req.path, user.id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/projects/{project_id}/import-folder")
def local_import_status(project_id: str, user=Depends(current_user)):
    from app.services.local_dicom_import import import_status
    require_project(user, project_id)
    return import_status(project_id)


class LocalCatalogScan(BaseModel):
    path: str = Field(min_length=1, max_length=1024)


@app.post("/api/projects/{project_id}/local-catalog/scan", status_code=202)
def begin_local_catalog_scan(project_id: str, req: LocalCatalogScan, user=Depends(current_user)):
    from app.services.local_dicom_import import start_catalog_scan
    require_project(user, project_id)
    try:
        return start_catalog_scan(req.path)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/projects/{project_id}/local-catalog/scan")
def local_catalog_scan(project_id: str, path: str = "", user=Depends(current_user)):
    from app.services.local_dicom_import import catalog_scan_status
    require_project(user, project_id)
    try:
        return catalog_scan_status(path)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/projects/{project_id}/local-catalog")
def local_catalog(project_id: str, path: str = "", user=Depends(current_user)):
    from app.services.local_dicom_import import scan_catalog
    require_project(user, project_id)
    try:
        return scan_catalog(path)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/projects/{project_id}/local-catalog/patient")
def local_catalog_patient(project_id: str, path: str = "", patient_id: str = "", user=Depends(current_user)):
    from app.services.local_dicom_import import patient_navigation
    require_project(user, project_id)
    try:
        return patient_navigation(project_id, path, patient_id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


class LocalExam(BaseModel):
    path: str = Field(min_length=1, max_length=1024)
    patient_id: str = Field(min_length=1, max_length=200)
    timepoint_id: str = Field(min_length=1, max_length=500)


@app.post("/api/projects/{project_id}/local-catalog/open")
def open_local_exam(project_id: str, req: LocalExam, user=Depends(current_user)):
    from app.services.local_dicom_import import catalog_position, ensure_local_case
    require_project(user, project_id)
    try:
        case_id = ensure_local_case(project_id, req.path, req.patient_id, req.timepoint_id)
        position = catalog_position(req.path, req.patient_id, req.timepoint_id)
        from app.services.exam_autoseg import attach_stored_result
        attach_stored_result(case_id)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    with SessionLocal() as db:
        case = db.get(WorkspaceCase, case_id)
        account = db.get(WorkspaceUser, user.id)
        assignment = create_assignment(db, case, account)
        if (case.source or {}).get("tumor_from_seg"):
            _seed_tumor_overlay(db, assignment.study_id, image_directory(case) / "reference.nii.gz", account)
        audit(db, account, "local_exam_opened", assignment.study_id, {"patient": req.patient_id, "timepoint": req.timepoint_id})
        study_id = assignment.study_id
        db.commit()
    from app.services.exam_autoseg import place_available_masks
    try:
        place_available_masks(case_id, study_id)
    except Exception:
        logging.getLogger(__name__).exception("Le masque déjà calculé n’a pas pu être posé sur %s", case_id)
    return {"study_id": study_id, **position}


@app.post("/api/projects/{project_id}/ai-segmentation", status_code=202)
def start_ai_segmentation(project_id: str, user=Depends(current_user)):
    from app.services.cohort_autoseg import CohortAutosegError, start_cohort
    require_admin(user)
    require_project(user, project_id)
    try:
        return start_cohort(project_id, user.id)
    except CohortAutosegError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/projects/{project_id}/ai-segmentation")
def ai_segmentation_status(project_id: str, user=Depends(current_user)):
    from app.services.cohort_autoseg import cohort_status
    require_admin(user)
    require_project(user, project_id)
    return cohort_status(project_id)


@app.get("/api/studies/{study_id}/organs")
def study_organs(study_id: UUID, user=Depends(current_user)):
    from app.services.exam_autoseg import load_organ_table
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        payload = load_organ_table(image_directory(case))
        folder = image_directory(case)
        seg_reference = bool((case.source or {}).get("tumor_from_seg"))
    if payload is None:
        raise HTTPException(404, "Cet examen n’a pas encore de mesures d’organes.")
    from app.services.exam_autoseg import _dice_against_reference, _note_for_display, _with_ai_color
    detected = any(int(item.get("id", 0)) == 65000 for item in payload.get("legend") or [])
    dice = _dice_against_reference(folder) if detected and seg_reference else None
    payload = {**payload, "legend": _with_ai_color(payload.get("legend") or []), "dice": dice,
               "tumor_note": _note_for_display(payload.get("tumor_note") or "", dice)}
    return payload


@app.get("/api/studies/{study_id}/dataset-info")
def study_dataset_info(study_id: UUID, user=Depends(current_user)):
    """Points, pair and file list for the dataset folder this exam was opened from."""
    from app.services.dataset_info import dataset_notes
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        source = dict(case.source or {})
        image_path = image_directory(case) / "image.nii.gz"
    return dataset_notes(source, image_path)


@app.get("/api/studies/{study_id}/dataset-info/mask")
def study_dataset_mask(study_id: UUID, user=Depends(current_user)):
    from app.services.dataset_info import dataset_mask
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        source = dict(case.source or {})
        image_path = image_directory(case) / "image.nii.gz"
    labels = dataset_mask(source, image_path)
    if labels is None:
        raise HTTPException(404, "Aucune information à dessiner sur ce scanner.")
    return Response(content=gzip.compress(np.ascontiguousarray(labels).tobytes(), compresslevel=1),
                    media_type="application/octet-stream",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


@app.get("/api/studies/{study_id}/dataset-info/registered")
def study_dataset_registered(study_id: UUID, user=Depends(current_user)):
    from app.services.dataset_info import dataset_registered
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        source = dict(case.source or {})
        image_path = image_directory(case) / "image.nii.gz"
    pixels = dataset_registered(source, image_path)
    if pixels is None:
        raise HTTPException(404, "Ce suivi n’a pas de recalage fourni avec le dataset.")
    return Response(content=gzip.compress(np.ascontiguousarray(pixels).tobytes(), compresslevel=1),
                    media_type="application/octet-stream",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


class DetectionStart(BaseModel):
    device: str = ""


class LesionNumberChange(BaseModel):
    lesion_id: int
    number: int
    swap: bool = False


@app.post("/api/studies/{study_id}/autoseg", status_code=202)
def start_study_autoseg(study_id: UUID, body: DetectionStart | None = None, user=Depends(current_user)):
    from app.services.exam_autoseg import start_detection
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        return start_detection(case_id, str(study_id), (body.device if body else "") or None)
    except RuntimeError as error:
        status = 422 if "inconnu" in str(error) else 409
        raise HTTPException(status, str(error)) from error


@app.post("/api/studies/{study_id}/autoseg/cancel")
def cancel_study_autoseg(study_id: UUID, user=Depends(current_user)):
    from app.services.exam_autoseg import cancel_detection
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        return cancel_detection(case.id)


@app.get("/api/studies/{study_id}/autoseg")
def study_autoseg_status(study_id: UUID, user=Depends(current_user)):
    from app.services.exam_autoseg import detection_status
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        return detection_status(case.id)


@app.post("/api/studies/{study_id}/lesion-tracking", status_code=202)
def start_study_followup(study_id: UUID, user=Depends(current_user)):
    from app.services.lesion_followup import start_followup
    from app.services.lesion_tracking import LesionTrackingError
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        return start_followup(case_id)
    except LesionTrackingError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/studies/{study_id}/lesion-tracking")
def study_followup_status(study_id: UUID, user=Depends(current_user)):
    from app.services.lesion_followup import followup_status
    from app.services.lesion_tracking import LesionTrackingError
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        return followup_status(case_id)
    except LesionTrackingError as error:
        raise HTTPException(404, str(error)) from error


@app.get("/api/studies/{study_id}/longitudinal")
def study_longitudinal(study_id: UUID, user=Depends(current_user)):
    from app.services.longitudinal import LongitudinalError, longitudinal_bundle
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        bundle = longitudinal_bundle(case_id)
    except LongitudinalError as error:
        raise HTTPException(404, str(error)) from error
    if user.role != "admin":
        from app.services.longitudinal import without_registration_scores
        without_registration_scores(bundle)
    return bundle


@app.get("/api/studies/{study_id}/longitudinal/volume")
def study_longitudinal_volume(study_id: UUID, time: str, user=Depends(current_user)):
    """CT of one date in this patient's follow-up. Opening that date is not required."""
    from app.services.longitudinal import LongitudinalError, timeline_volume
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        pixels = timeline_volume(case_id, time)
    except LongitudinalError as error:
        raise HTTPException(404, str(error)) from error
    return Response(content=gzip.compress(pixels.tobytes(), compresslevel=1), media_type="application/octet-stream",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


@app.get("/api/studies/{study_id}/longitudinal/labels")
def study_longitudinal_labels(study_id: UUID, time: str, user=Depends(current_user)):
    from app.services.longitudinal import LongitudinalError, label_volume
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        labels = label_volume(case_id, time)
    except LongitudinalError as error:
        raise HTTPException(404, str(error)) from error
    return Response(content=gzip.compress(labels.tobytes(), compresslevel=1), media_type="application/octet-stream",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


@app.post("/api/studies/{study_id}/longitudinal/number")
def study_longitudinal_number(study_id: UUID, body: LesionNumberChange, user=Depends(current_user)):
    """Give one lesion another number for every date. An occupied number is exchanged, never merged."""
    from app.services.longitudinal import LongitudinalError, NumberSwapRequired, renumber_lesion
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        case_id = case.id
    try:
        return renumber_lesion(case_id, body.lesion_id, body.number, swap=body.swap)
    except NumberSwapRequired as error:
        raise HTTPException(409, str(error)) from error
    except LongitudinalError as error:
        raise HTTPException(422, str(error)) from error


@app.get("/api/studies/{study_id}/segmentation")
def study_segmentation(study_id: UUID, user=Depends(current_user)):
    """The Mask button reads the segmentation file shipped with the exam, never the AI lesion."""
    from app.services.exam_autoseg import _reference_mask
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        folder = image_directory(case)
        image_path = folder / "image.nii.gz"
        if not image_path.is_file():
            raise HTTPException(404, "Cet examen n’a pas de fichier de segmentation.")
        reference = _reference_mask(folder, sitk.ReadImage(str(image_path)))
    if reference is None:
        raise HTTPException(404, "Cet examen n’a pas de fichier de segmentation.")
    payload = np.ascontiguousarray(reference.astype(np.uint8))
    return Response(content=gzip.compress(payload.tobytes(), compresslevel=1), media_type="application/octet-stream",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


@app.get("/api/studies/{study_id}/organ-overlay")
def study_organ_overlay(study_id: UUID, user=Depends(current_user)):
    from app.services.exam_autoseg import organ_overlay
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        seg_reference = bool((case.source or {}).get("tumor_from_seg"))
        payload = organ_overlay(image_directory(case), seg_reference=seg_reference)
    if payload is None:
        raise HTTPException(404, "Cet examen n’a pas encore de carte d’organes.")
    return payload


@app.get("/api/studies/{study_id}/organ-overlay/voxels")
def study_organ_voxels(study_id: UUID, user=Depends(current_user)):
    with SessionLocal() as db:
        _, case = get_assignment(db, study_id, user)
        path = image_directory(case) / "organ_labels.nii.gz"
    if not path.is_file():
        raise HTTPException(404, "Cet examen n’a pas encore de carte d’organes.")
    labels = np.ascontiguousarray(sitk.GetArrayFromImage(sitk.ReadImage(str(path))).astype("<u2"))
    return Response(content=gzip.compress(labels.tobytes(), compresslevel=1), media_type="application/octet-stream",
                    headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"})


@app.get("/api/studies/{study_id}/dicom/download")
def source_dicom(study_id: UUID, user=Depends(current_user)):
    with SessionLocal() as db:
        get_assignment(db, study_id, user)
        path = lung.store.dicom_archive_path(str(study_id))
        if not path.exists():
            raise HTTPException(404, "This volume has no original DICOM archive")
        audit(db, user, "dicom_exported", str(study_id))
        db.commit()
        return FileResponse(path, filename=f"dicom-{study_id}.zip")


class ReturnRequest(lung.VersionRequest):
    comment: str = Field(min_length=1, max_length=1000)


@app.post("/api/assignments/{study_id}/return")
def return_assignment(study_id: UUID, req: ReturnRequest, user=Depends(current_user)):
    if not can_review(user):
        raise HTTPException(403, "Reviewer access required")
    with SessionLocal() as db:
        assignment, _ = get_assignment(db, study_id, user)
        head = lung.study_head(db, study_id)
        lung.check_version(head, req.version)
        if state_for(db, assignment)["status"] not in ("completed", "approved"):
            raise HTTPException(409, "Only submitted work can be returned")
        db.info["annotation_actor"] = {**user_payload(user), "role": "reviewer", "comment": req.comment}
        audit(db, user, "changes_requested", str(study_id), {"comment": req.comment, "revision_id": head.revision_id})
        return lung.transition(db, head, "changes_requested", "in_progress")


class Comparison(BaseModel):
    a: UUID
    b: UUID


@app.post("/api/review/compare")
def compare(req: Comparison, user=Depends(current_user)):
    if not can_review(user):
        raise HTTPException(403, "Reviewer access required")
    with SessionLocal() as db:
        first, case = get_assignment(db, req.a, user)
        second, _ = get_assignment(db, req.b, user)
        if first.case_id != second.case_id or first.study_id == second.study_id:
            raise HTTPException(422, "Select two different readings of the same examination")
        if any(state_for(db, a)["status"] not in ("completed", "approved") for a in (first, second)):
            raise HTTPException(409, "Both readings must be submitted")
        image = lung.image_for(first.study_id)
        a = lung.current_mask(db.get(AnnotationHead, first.study_id), image) > 0
        b = lung.current_mask(db.get(AnnotationHead, second.study_id), image) > 0
        count_a, count_b = int(a.sum()), int(b.sum())
        if not count_a + count_b:
            raise HTTPException(422, "No lesion voxels to compare")
        return {"dice": 2 * int(np.count_nonzero(a & b)) / (count_a + count_b),
                "volume_difference_ml": float((count_a - count_b) * np.prod(image.GetSpacing()) / 1000),
                "notice": "Union-mask comparison only; not lesion matching, surface-distance benchmarking, or clinical validation. Practice reference imports may make agreement optimistic."}


class Assign(BaseModel):
    user_id: UUID | None = None


@app.post("/api/cases/{case_id}/assign")
def assign(case_id: UUID, req: Assign, user=Depends(current_user)):
    with SessionLocal() as db:
        case = db.get(WorkspaceCase, str(case_id))
        if not case:
            raise HTTPException(404, "Case not found")
        require_project(user, case.project_id)
        target = db.get(WorkspaceUser, str(req.user_id)) if req.user_id else user
        if not target:
            raise HTTPException(404, "Reader not found")
        if target.id != user.id and not can_review(user):
            raise HTTPException(403, "Only reviewers can allocate another reader")
        require_project(target, case.project_id)
        try:
            assignment = create_assignment(db, case, target)
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "Assignment was created concurrently. Refresh the worklist.")
        audit(db, user, "assigned", assignment.study_id, {"reader": target.id})
        db.commit()
        return assignment_payload(db, assignment)


@app.post("/api/assignments/{study_id}/reference")
def use_reference(study_id: UUID, req: lung.VersionRequest, user=Depends(current_user)):
    with SessionLocal() as db:
        assignment, case = get_assignment(db, study_id, user)
        if assignment.user_id != user.id:
            raise HTTPException(403, "Only your own practice assignment can use the reference")
        if assignment.kind != "reader":
            raise HTTPException(409, "Reference import is not available for adjudication")
        reference = image_directory(case) / "reference.nii.gz"
        if not reference.exists():
            raise HTTPException(404, "No reference mask supplied")
        head = lung.study_head(db, study_id)
        lung.check_version(head, req.version)
        db.info["annotation_actor"] = user_payload(user)
        if head.revision_id:
            raise HTTPException(409, "Reference loading is available only on an empty new draft. Existing work is never replaced.")
        image = lung.image_for(str(study_id))
        mask = sitk.ReadImage(str(reference))
        lung.same_grid(mask, image)
        return lung.save_revision(db, head, image, sitk.GetArrayFromImage(mask), "reference-import",
                                  {"source": case.source, "practice_only": True})


@app.post("/api/assignments/{study_id}/adjudicate")
def adjudicate(study_id: UUID, user=Depends(current_user)):
    if not can_review(user):
        raise HTTPException(403, "Reviewer access required")
    with SessionLocal() as db:
        source, case = get_assignment(db, study_id, user)
        if state_for(db, source)["status"] not in ("completed", "approved"):
            raise HTTPException(409, "Only submitted work can be adjudicated")
        result = create_assignment(db, case, user, kind="adjudication", source=source)
        audit(db, user, "adjudication_started", result.study_id, {"source": source.study_id})
        db.commit()
        return assignment_payload(db, result)


class NewUser(BaseModel):
    username: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{2,79}$")
    name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=12, max_length=200)
    role: str = Field(pattern=r"^(junior_annotator|senior_annotator|reviewer|admin)$")
    projects: list[str] | None = None


@app.get("/api/users")
def users(user=Depends(current_user)):
    if not can_review(user):
        raise HTTPException(403, "Reviewer access required")
    with SessionLocal() as db:
        return [user_payload(row) for row in db.scalars(select(WorkspaceUser).order_by(WorkspaceUser.created_at))]


@app.post("/api/users", status_code=201)
def add_user(req: NewUser, user=Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        if db.scalar(select(WorkspaceUser).where(WorkspaceUser.username == req.username)):
            raise HTTPException(409, "Username already exists")
        project_ids = list(dict.fromkeys(PROJECT_IDS if req.projects is None else req.projects))
        if any(not db.get(WorkspaceProject, project_id) for project_id in project_ids):
            raise HTTPException(422, "Unknown project")
        created = WorkspaceUser(username=req.username, name=req.name, password_hash=password_hash(req.password), role=req.role, projects=project_ids)
        db.add(created)
        db.flush()
        audit(db, user, "user_created", created.id, {"role": created.role})
        db.commit()
        return user_payload(created)


@app.get("/api/audit")
def audit_log(user=Depends(current_user)):
    require_admin(user)
    with SessionLocal() as db:
        return [{"action": row.action, "subject_id": row.subject_id, "details": row.details,
                 "created_at": row.created_at.isoformat(), "user_id": row.user_id}
                for row in db.scalars(select(WorkspaceAudit).order_by(WorkspaceAudit.created_at.desc()).limit(100))]


class UserRoleChange(BaseModel):
    model_config = ConfigDict(extra="forbid")
    role: str = Field(pattern=r"^(junior_annotator|senior_annotator|reviewer|admin)$")
    expected_role: str = Field(pattern=r"^(junior_annotator|senior_annotator|reviewer|admin)$")


@app.patch("/api/users/{user_id}/role")
def change_user_role(user_id: UUID, req: UserRoleChange, user=Depends(current_user)):
    require_admin(user)
    if str(user_id) == user.id and req.role != "admin":
        raise HTTPException(409, "An administrator cannot demote their own account")
    with SessionLocal() as db:
        target = db.get(WorkspaceUser, str(user_id))
        if target is None:
            raise HTTPException(404, "User not found")
        if not set(target.projects).issubset(user.projects):
            raise HTTPException(403, "Cannot manage users outside your projects")
        if target.role != req.expected_role:
            raise HTTPException(409, "The user's role changed. Refresh before trying again.")
        if target.role != req.role:
            changed = db.execute(update(WorkspaceUser).where(WorkspaceUser.id == target.id,
                WorkspaceUser.role == req.expected_role).values(role=req.role))
            if changed.rowcount != 1:
                raise HTTPException(409, "The user's role changed. Refresh before trying again.")
            db.execute(delete(WorkspaceSession).where(WorkspaceSession.user_id == target.id))
            audit(db, user, "user_role_changed", target.id, {"from": req.expected_role, "to": req.role})
            db.commit()
            db.refresh(target)
        return user_payload(target)


def extract_features(job_id, slot):
    try:
        _extract_features(job_id)
    finally:
        slot.__exit__(None, None, None)


def _extract_features(job_id):
    with SessionLocal() as db:
        job = db.get(WorkspaceFeatureJob, job_id)
        try:
            job.status = "running"
            db.commit()
            try:
                from radiomics import featureextractor, __version__ as radiomics_version
            except ImportError as error:
                raise RuntimeError(
                    "PyRadiomics is not installed for this Python. "
                    "No build is published for Python 3.14, so feature extraction is unavailable."
                ) from error
            image_path = lung.store.image_path(job.study_id, "baseline")
            mask_path = lung.revision_path(job.study_id, job.revision_id)
            image, mask = sitk.ReadImage(str(image_path)), sitk.ReadImage(str(mask_path))
            lung.same_grid(mask, image)
            spacing = job.protocol["setting"].get("resampledPixelSpacing")
            if spacing and np.prod(np.asarray(image.GetSize()) * np.asarray(image.GetSpacing()) / spacing) > 20_000_000:
                raise ValueError("Requested resampling exceeds the demo memory limit. Use a coarser spacing or native grid.")
            extractor = featureextractor.RadiomicsFeatureExtractor({key: value for key, value in job.protocol.items() if key in ("setting", "imageType", "featureClass")})
            labels = np.unique(sitk.GetArrayViewFromImage(mask))
            rows = []
            for label in labels[labels > 0]:
                values = extractor.execute(image, mask, label=int(label))
                # PyRadiomics returns both Python scalars and zero-dimensional arrays.
                features = {key: float(value) for key, value in values.items()
                            if not key.startswith("diagnostics_") and np.asarray(value).ndim == 0
                            and np.isfinite(float(value))}
                diagnostics = {key: str(value) for key, value in values.items() if key.startswith("diagnostics_")}
                rows.append({"lesion_label": int(label), "features": features, "diagnostics": diagnostics})
            if not rows:
                raise ValueError("No nonempty lesion masks")
            job.result = {"rows": rows, "pyradiomics_version": radiomics_version,
                "image_sha256": hashlib.sha256(image_path.read_bytes()).hexdigest(),
                "mask_sha256": hashlib.sha256(mask_path.read_bytes()).hexdigest(),
                "protocol_sha256": digest(json.dumps(job.protocol, sort_keys=True)),
                "revision_id": job.revision_id, "study_id": job.study_id,
                "disclaimer": "Demonstration features, not validated predictive biomarkers."}
            job.status = "succeeded"
        except Exception as error:
            job.status, job.error = "failed", f"{type(error).__name__}: {str(error)[:500]}"
        db.commit()


@app.post("/api/assignments/{study_id}/radiomics", status_code=202)
def run_features(study_id: UUID, req: FeatureRequest, user=Depends(current_user)):
    with _feature_slot, SessionLocal() as db:
        assignment, case = get_assignment(db, study_id, user)
        state = state_for(db, assignment)
        if state["status"] != "approved":
            raise HTTPException(409, "Independent approval is required before generating a feature file")
        head = lung.study_head(db, study_id)
        lung.check_version(head, req.version)
        if state["revision_id"] != str(req.revision_id):
            raise HTTPException(409, "The approved revision changed. Refresh before generating a file.")
        active = db.scalar(select(WorkspaceFeatureJob).where(WorkspaceFeatureJob.status.in_(["queued", "running"])))
        if active:
            raise HTTPException(409, "One extraction is already active. This demo runs one job at a time.")
        protocol = req.settings.protocol(case.modality)
        protocol["submission_status"] = state["status"]
        protocol["sequence"] = case.source.get("sequence")
        approval = latest_task_event(db, head)
        protocol["approval_event_id"] = approval.id
        protocol["approval_version"] = state["version"]
        protocol["reviewer"] = approval.actor
        job = WorkspaceFeatureJob(id=str(uuid4()), study_id=str(study_id), user_id=user.id,
                                  revision_id=state["revision_id"], protocol=protocol)
        slot = lung.worker_slot()
        slot.__enter__()
        try:
            lung.lock_head(db, head)
            db.add(job)
            audit(db, user, "feature_file_requested", str(study_id), {"revision_id": state["revision_id"], "protocol": protocol})
            db.commit()
            threading.Thread(target=extract_features, args=(job.id, slot), daemon=True).start()
        except Exception:
            slot.__exit__(None, None, None)
            raise
        return {"id": job.id, "status": job.status}


@app.get("/api/radiomics")
def feature_jobs(study_id: UUID | None = None, user=Depends(current_user)):
    with SessionLocal() as db:
        result = []
        query = select(WorkspaceFeatureJob).order_by(WorkspaceFeatureJob.created_at.desc())
        if study_id:
            get_assignment(db, study_id, user)
            query = query.where(WorkspaceFeatureJob.study_id == str(study_id))
        for job in db.scalars(query.limit(100)):
            try:
                assignment, case = get_assignment(db, job.study_id, user)
            except HTTPException:
                continue
            state = state_for(db, assignment)
            result.append({"id": job.id, "study_id": job.study_id, "patient_id": case.patient_id,
                "project_id": case.project_id, "status": job.status, "error": job.error,
                "revision_id": job.revision_id, "protocol": job.protocol,
                "stale": state["revision_id"] != job.revision_id or state["status"] != "approved"
                    or state["version"] != job.protocol.get("approval_version"),
                "result": job.result, "created_at": job.created_at.isoformat()})
        return result


@app.get("/api/radiomics/{job_id}/export")
def feature_export(job_id: UUID, format: str = "csv", user=Depends(current_user)):
    if format not in ("csv", "json", "zip"):
        raise HTTPException(422, "Supported formats are csv, json and zip")
    with SessionLocal() as db:
        job = db.get(WorkspaceFeatureJob, str(job_id))
        if not job:
            raise HTTPException(404, "Run not found")
        assignment, case = get_assignment(db, job.study_id, user)
        state = state_for(db, assignment)
        if state["status"] != "approved" or state["revision_id"] != job.revision_id or state["version"] != job.protocol.get("approval_version"):
            raise HTTPException(409, "This file's approval is no longer current. Generate a file from the current approved revision.")
        if job.status != "succeeded":
            raise HTTPException(409, "Extraction is not complete")
        audit(db, user, "radiomics_exported", job.id)
        db.commit()
        manifest = {**job.result, "protocol": job.protocol, "source": case.source}
        if format == "json":
            return JSONResponse(manifest, headers={"Content-Disposition": f'attachment; filename="features-{job.id}.json"'})
        rows = [{"patient_id": case.patient_id, "study_id": job.study_id, "revision_id": job.revision_id,
                 "protocol": job.protocol["id"], "lesion_label": row["lesion_label"], **row["features"]} for row in job.result["rows"]]
        fields = list(dict.fromkeys(key for row in rows for key in row))
        output = io.StringIO()
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        writer.writerows({key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")) else value
                          for key, value in row.items()} for row in rows)
        if format == "zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
                package.writestr("features.csv", output.getvalue())
                package.writestr("manifest.json", json.dumps(manifest, indent=2))
                package.writestr("pyradiomics-settings.json", json.dumps({key: job.protocol[key] for key in ("setting", "imageType", "featureClass")}, indent=2))
            return Response(archive.getvalue(), media_type="application/zip", headers={"Content-Disposition": f'attachment; filename="features-{job.id}.zip"'})
        return Response(output.getvalue(), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="features-{job.id}.csv"'})


@app.get("/")
def home():
    return FileResponse(ROOT / "app/static/oncometra.html")


@app.get("/viewer")
def viewer(user=Depends(current_user)):
    return FileResponse(ROOT / "app/static/annotate.html")


from app.platform_api import build_router

app.include_router(build_router(current_user, require_admin, require_project, audit))
app.include_router(lung.router)
app.mount("/assets", StaticFiles(directory=ROOT / "app/static"), name="assets")


@app.get("/{filename}")
def viewer_asset(filename: str):
    if filename not in {"annotate.css", "annotate.js", "import-files.mjs", "viewer-controls.mjs", "annotation-workflow.mjs", "nodule-controls.mjs", "mask-editing.mjs", "longitudinal.mjs"}:
        raise HTTPException(404, "Not found")
    return FileResponse(ROOT / "app/static" / filename)


def main():
    """Start the workspace with whatever `python` is on PATH."""
    os.environ.setdefault("DEMO_EPHEMERAL", "false")
    os.environ.setdefault("CATALOG_WORKER_MODE", "inline")
    from app.services.kaggle_autoseg import prefer_remote_gpu
    prefer_remote_gpu()
    import uvicorn
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8020"))
    print(f"Open http://{host}:{port}")
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
