"""岗位和 JD 共用导入流程的版本及评估失效规则。"""
from hashlib import sha256
import json
import secrets

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.db import get_db
from app.models import Application, Candidate, Evaluation, Job
from app.services.workflow import get_or_create_job_version, hash_jd_content, lock_record, write_audit_log


def _fields(title: str = Form("", max_length=200), recruitment_type: str = Form(""),
            department: str = Form("", max_length=120), owner: str = Form("", max_length=120),
            jd_raw: str = Form("", max_length=10000)):
    if not title.strip() or not jd_raw.strip():
        raise HTTPException(422, "请填写岗位名称和岗位职责与要求")
    if recruitment_type not in {"autumn", "internship"}:
        raise HTTPException(422, "请选择秋招或实习")
    return {"title": title.strip(), "recruitment_type": recruitment_type, "jd_raw": jd_raw.strip(),
            "department": department.strip() or None, "owner": owner.strip() or None}


def _current(job):
    return next((v for v in reversed(job.versions) if v.is_current), None)


def _snapshot(job, version):
    return {"title": job.title, "recruitment_type": job.recruitment_type, "department": job.department,
            "owner": job.owner, "job_version_id": version.id if version else None}


def _revision(snapshot):
    # 投递入库也会更新岗位时间，只校验表单实际依赖的字段。
    return sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def _saved(request, job, version):
    kind = "all" if request.session.get("recruitment_type", "all") == "all" else job.recruitment_type
    return {"ok": True, "job_id": job.id, "job_version_id": version.id, "message": "岗位已保存",
            "redirect": f"/jobs?job_id={job.id}&recruitment_type={kind}"}


def jobs_router(render, recruitment_type):
    router = APIRouter()

    @router.get("/jobs")
    def jobs_page(request: Request, job_id: int | None = None, session: Session = Depends(get_db)):
        kind = recruitment_type(request)
        # 已归档投递也锁定招聘类型，但列表数量与候选人默认筛选一致。
        query = (select(Job, func.count(Application.id), func.count(Candidate.id))
                 .outerjoin(Job.applications).outerjoin(Application.candidate.and_(Candidate.archived.is_(False)))
                 .group_by(Job.id).order_by(Job.id.desc()))
        if kind != "all":
            query = query.where(Job.recruitment_type == kind)
        rows = session.execute(query).all()
        selected = next((row for row in rows if row[0].id == job_id), None)
        if job_id is not None and not selected:
            raise HTTPException(404, "当前招聘类型下没有此岗位")
        job, total, count = selected or (None, 0, 0)
        current = _current(job) if job else None
        return render(request, session, "jobs.html", "jobs", rows=rows, job=job, current=current,
                      total=total, count=count, request_key=secrets.token_hex(16),
                      revision=_revision(_snapshot(job, current)) if job else None)

    @router.post("/api/jobs")
    def create_job(request: Request, request_key: str = Form("", max_length=64),
                   fields: dict = Depends(_fields), session: Session = Depends(get_db)):
        source = {"platform": "manual", "source_job_id": request_key.strip() or secrets.token_hex(16)}
        # 在 SQLite 写事务内核对重复提交，防止重放创建表单变成更新岗位。
        if session.execute(update(Job).filter_by(**source).values(id=Job.id)).rowcount:
            job = session.scalar(select(Job).filter_by(**source))
            version = _current(job)
            if (not version or version.version_hash != hash_jd_content(fields["jd_raw"])
                    or any(getattr(job, k) != v for k, v in fields.items() if k != "jd_raw")):
                raise HTTPException(409, "该表单已创建岗位，请刷新后再操作")
            return _saved(request, job, version)
        job, version, _ = get_or_create_job_version(session, {**source, **fields}, actor="HR")
        session.commit()
        return _saved(request, job, version)

    @router.post("/api/jobs/{job_id}")
    def edit_job(job_id: int, request: Request, revision: str = Form(""),
                 fields: dict = Depends(_fields), session: Session = Depends(get_db)):
        try:
            job = lock_record(session, Job, job_id)
        except ValueError as exc:
            raise HTTPException(404, "岗位不存在") from exc
        current = _current(job)
        before = _snapshot(job, current)
        if revision != _revision(before):
            raise HTTPException(409, "岗位资料已更新，请刷新页面后重新核对")
        try:
            job, version, created = get_or_create_job_version(
                session, {**fields, "platform": job.platform, "source_job_id": job.source_job_id}, actor="HR")
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        # 相同正文复用历史版本。恢复旧版或仅改岗位名也会改变评估输入。
        if not version.is_current:
            if current:
                current.is_current = False
            version.is_current = True
        if not created and (current != version or before["title"] != job.title):
            session.execute(update(Evaluation).where(Evaluation.application_id.in_(
                select(Application.id).where(Application.job_id == job.id))).values(is_stale=True))
        after = _snapshot(job, version)
        if before != after:
            write_audit_log(session, actor="HR", action="job.updated", entity_type="job",
                            entity_id=job.id, before_data=before, after_data=after)
        session.commit()
        return _saved(request, job, version)

    return router
