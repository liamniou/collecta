"""Flask app: web UI + JSON API, backed by an in-process job worker and scheduler."""
import os
import queue
import shutil
import threading
import time
import traceback
from datetime import datetime, timedelta

from flask import Flask, Response, jsonify, render_template, request, send_from_directory
from flask_cors import CORS

from . import config, content_kb, extract, frames, ingest, metrics, models, settings, tmdb
from .models import (
    APPROVED, AWAITING_APPROVAL, DONE, EXTRACTING, INGESTING, MATCHING, REJECTED,
    REVIEW, Job, JobSource, Match, Publish, Schedule, get_session,
)
from .publishers import kometa, radarr, tmdb_list

app = Flask(__name__, template_folder="templates")
CORS(app)


@app.context_processor
def _template_helpers():
    from markupsafe import Markup

    from .icons import ICONS, svg

    return {"icon": lambda name, size=16, cls="": Markup(svg(name, size, cls)), "ICONS": ICONS}

# Items are (kind, id): ("job", job_id) for one-off parsings, ("schedule", schedule_id) for scheduled
# ones and ("import", job_source_id) for sources merged into an existing list.
_job_queue: "queue.Queue[tuple[str, str | int]]" = queue.Queue()


# ---------------------------------------------------------------- worker

def start_worker() -> None:
    metrics.register_state_collector(_job_queue.qsize)
    _reset_interrupted_schedules()
    threading.Thread(target=_worker_loop, daemon=True).start()
    threading.Thread(target=_scheduler_loop, daemon=True).start()


def _worker_loop() -> None:
    while True:
        kind, item_id = _job_queue.get()
        try:
            if kind == "schedule":
                _run_schedule(int(item_id))
            elif kind == "import":
                _run_import(int(item_id))
            else:
                _process_job(str(item_id))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            if kind == "schedule":
                _finish_schedule(int(item_id), "error", traceback.format_exc(limit=3), 0, None)
            else:
                _fail(str(item_id), traceback.format_exc(limit=3))
        finally:
            _job_queue.task_done()


def _set_stage(job_id: str, status: str, stage: str) -> None:
    with get_session() as session:
        job = session.get(Job, job_id)
        if job:
            job.status = status
            job.stage = stage


def _fail(job_id: str, message: str, what: str = "rescan") -> None:
    with get_session() as session:
        job = session.get(Job, job_id)
        if job:
            job.error = message
            if job.matches:
                # A failed rescan/import must not hide a list that already has titles.
                job.status = AWAITING_APPROVAL
                job.stage = f"Last {what} failed"
            else:
                job.status = models.ERROR


_ACTIVE_JOB = (models.QUEUED, INGESTING, EXTRACTING, MATCHING)
_job_locks: dict[str, threading.Lock] = {}
_job_locks_guard = threading.Lock()


def _job_lock(job_id: str) -> threading.Lock:
    """Serializes publishes per list so concurrent clicks/schedules can't create duplicate TMDB lists."""
    with _job_locks_guard:
        return _job_locks.setdefault(job_id, threading.Lock())


def _process_job(job_id: str) -> None:
    _parse_into_job(job_id, fresh=True, auto_approve=True, kind="job")


def _parse_into_job(job_id: str, fresh: bool, auto_approve: bool, kind: str,
                    source: tuple[str, str, int] | None = None) -> tuple[int, int, int]:
    try:
        result = _parse_into_job_inner(job_id, fresh, auto_approve, kind, source)
    except Exception:
        metrics.PARSE_RUNS.labels(kind, "error").inc()
        raise
    return result


def _parse_into_job_inner(job_id: str, fresh: bool, auto_approve: bool, kind: str,
                          source: tuple[str, str, int] | None = None) -> tuple[int, int, int]:
    """Ingest → extract → match, merging only titles not seen in earlier runs of this job.

    `fresh` jobs show stage progress and end in review; re-runs of an existing job stay
    silent so the review page keeps working while a scheduled parse is in progress.
    `source` = (url, content_type, job_source_id) parses another source into this list.
    Returns (new matches, new approved matches, titles extracted from the source).
    """
    with get_session() as session:
        job = session.get(Job, job_id)
        url, content_type, source_id = source or (job.source_url, job.content_type or "auto", None)

    def stage(status: str, text: str) -> None:
        if fresh:
            _set_stage(job_id, status, text)

    work_dir = os.path.join(config.JOBS_DIR, str(job_id) + ("-import" if source else ""))
    list_mode = content_kb.strategy_for(content_type) == "list_page"

    prefix = "Importing: " if source else ""
    stage(INGESTING, prefix + ("Fetching the list page" if list_mode else "Downloading & transcribing"))
    with metrics.stage_timer("ingest"):
        ingested = ingest.ingest(url, work_dir, content_type)

    with get_session() as session:
        # Kept so each match can show the line it was found in.
        if source:
            session.get(JobSource, source_id).source_text = ingested["source_text"]
        else:
            session.get(Job, job_id).source_text = ingested["source_text"]

    stage(EXTRACTING, prefix + "Finding movie titles")
    with metrics.stage_timer("extract"):
        candidates = extract.extract_titles(
            ingested["source_text"], ingested["image_paths"], list_mode=list_mode
        )
    has_evidence = bool(ingested["source_text"].strip() or ingested["image_paths"])
    outcome = "ok" if candidates else ("no_titles" if has_evidence else "no_text")
    metrics.PARSE_RUNS.labels(kind, outcome).inc()
    match_started = time.monotonic()

    stage(MATCHING, prefix + "Matching posters on TMDB")
    added = added_approved = 0
    with get_session() as session:
        job = session.get(Job, job_id)
        # Titles from previous runs are never re-added, so user rejections/swaps stick.
        seen_raw = {(c.raw_title or "").strip().lower() for c in job.candidates}
        seen_tmdb = {m.tmdb_id for m in job.matches if m.tmdb_id}
        seen_unmatched = {(m.title or "").strip().lower() for m in job.matches if not m.tmdb_id}
        # Rescans add the missing frame to this source's older matches.
        frameless = [m for m in job.matches
                     if m.source_id == source_id and not m.evidence_image and m.evidence != MANUAL_EVIDENCE]

        def add_missing_frame(image_path: str, same) -> None:
            for m in frameless:
                if image_path and not m.evidence_image and same(m):
                    m.evidence_image = frames.save(image_path)

        for cand in candidates:
            raw_key = cand["title"].strip().lower()
            image_path = cand.get("image_path", "")
            if raw_key in seen_raw:
                add_missing_frame(image_path, lambda m: (m.raw_title or m.title or "").strip().lower() == raw_key)
                continue
            seen_raw.add(raw_key)
            evidence = extract.locate_evidence(
                ingested["source_text"], cand["title"], cand.get("evidence", ""))
            if not evidence and ingested["image_paths"]:
                evidence = "Seen in an image or video frame of the post (not in its text)."
            origin = {"raw_title": cand["title"], "evidence": evidence, "source_id": source_id,
                      "evidence_image": ""}
            session.add(models.Candidate(
                job_id=job_id, raw_title=cand["title"],
                year_hint=cand["year"], confidence=cand["confidence"], evidence=evidence,
            ))
            matched = tmdb.match(cand)
            if not matched:
                # Keep the title visible with a placeholder so the user can resolve it.
                if raw_key in seen_unmatched:
                    continue
                seen_unmatched.add(raw_key)
                origin["evidence_image"] = frames.save(image_path) if image_path else ""
                session.add(Match(
                    job_id=job_id, tmdb_id=None, title=cand["title"],
                    year=cand["year"], poster_path="", overview="", state=REVIEW,
                    alternates_json="[]", **origin,
                ))
                added += 1
                metrics.TITLES.labels(kind, "unmatched").inc()
                continue
            best = matched["best"]
            if best["tmdb_id"] in seen_tmdb:
                add_missing_frame(image_path, lambda m: m.tmdb_id == best["tmdb_id"])
                continue
            seen_tmdb.add(best["tmdb_id"])
            origin["evidence_image"] = frames.save(image_path) if image_path else ""
            state = APPROVED if auto_approve and cand["confidence"] >= 0.6 else REVIEW
            session.add(Match(
                job_id=job_id, tmdb_id=best["tmdb_id"], title=best["title"],
                year=best["year"], poster_path=best["poster_path"],
                overview=best["overview"], state=state,
                alternates_json=models.json.dumps(matched["alternates"]), **origin,
            ))
            added += 1
            added_approved += state == APPROVED
            metrics.TITLES.labels(kind, "matched").inc()

    metrics.STAGE_SECONDS.labels("match").observe(time.monotonic() - match_started)

    # Suggest a list name from the analysis (before flipping to review so it's never blank).
    with get_session() as session:
        job = session.get(Job, job_id)
        if not (job.list_name or "").strip():
            titles = [m.title for m in job.matches]
            job.list_name = extract.suggest_list_name(job.source_text, titles)

    stage(AWAITING_APPROVAL, "Review the matches")
    # Downloaded media is no longer needed once matching is done.
    shutil.rmtree(work_dir, ignore_errors=True)
    return added, added_approved, len(candidates)


# ---------------------------------------------------------------- imports

def _run_import(source_id: int) -> None:
    with get_session() as session:
        src = session.get(JobSource, source_id)
        if not src:
            return
        src.status = "running"
        job_id, url, content_type = src.job_id, src.url, src.content_type
    try:
        added, approved, extracted = _parse_into_job(
            job_id, fresh=True, auto_approve=True, kind="import", source=(url, content_type, source_id))
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        _fail(job_id, traceback.format_exc(limit=3), what="import")
        _finish_import(source_id, "error", f"Import failed: {exc}", 0, 0)
        return
    if not extracted:
        _finish_import(source_id, "error", "No titles found in this source.", 0, 0)
        return
    msg = f"{extracted} titles found, {added} new" + (f" ({approved} auto-approved)" if added else "")
    _finish_import(source_id, "ok", msg, extracted, added)


def _finish_import(source_id: int, status: str, message: str, extracted: int, added: int) -> None:
    with get_session() as session:
        src = session.get(JobSource, source_id)
        if src:
            src.status, src.message, src.extracted, src.added = status, message, extracted, added


# ---------------------------------------------------------------- scheduler

_ACTIVE = ("queued", "running")


def _scheduler_loop() -> None:
    while True:
        try:
            _enqueue_due_schedules()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
        time.sleep(config.SCHEDULER_TICK_SECONDS)


def _enqueue_due_schedules() -> None:
    now = datetime.utcnow()
    with get_session() as session:
        due = [
            s for s in session.query(Schedule).filter(Schedule.enabled.is_(True)).all()
            if s.next_run_at and s.next_run_at <= now and (s.last_status or "") not in _ACTIVE
        ]
        for s in due:
            s.last_status = "queued"
        ids = [s.id for s in due]
    for sid in ids:
        _job_queue.put(("schedule", sid))


def _reset_interrupted_schedules() -> None:
    """The queue is in-memory, so runs queued/running at shutdown must be re-picked."""
    with get_session() as session:
        for src in session.query(JobSource).filter(JobSource.status.in_(_ACTIVE)).all():
            src.status, src.message = "error", "Interrupted by a restart; import it again."
            job = session.get(Job, src.job_id)
            if job and job.status in _ACTIVE_JOB and job.matches:
                job.status, job.stage = AWAITING_APPROVAL, "Last import was interrupted"
        for s in session.query(Schedule).filter(Schedule.last_status.in_(_ACTIVE)).all():
            s.last_status = "error"
            s.last_message = "Interrupted by a restart; will retry."
            s.next_run_at = datetime.utcnow()


def _finish_schedule(schedule_id: int, status: str, message: str, added: int,
                     extracted: int | None) -> None:
    metrics.SCHEDULE_RUNS.labels("ok" if status == "ok" else "error").inc()
    with get_session() as session:
        s = session.get(Schedule, schedule_id)
        if not s:
            return
        now = datetime.utcnow()
        s.last_run_at = now
        s.next_run_at = now + timedelta(hours=max(1, s.interval_hours or 24))
        s.last_status = status
        s.last_message = message
        s.last_added = added
        if extracted is not None:
            s.last_extracted = extracted


def _run_schedule(schedule_id: int) -> None:
    with get_session() as session:
        s = session.get(Schedule, schedule_id)
        if not s:
            return
        s.last_status = "running"
        s.last_message = "Parsing…"
        job_id = s.job_id or models.job_id_for_url(s.source_url, s.content_type)
        job = session.get(Job, job_id)
        if not job:
            job = Job(id=job_id, source_url=s.source_url, list_name=s.name or "",
                      content_type=s.content_type or "auto", status=models.QUEUED)
            session.add(job)
        s.job_id = job_id
        fresh = job.status not in (AWAITING_APPROVAL, DONE)
        auto_approve = bool(s.auto_approve)
        targets = [t for t, on in (("tmdb", s.publish_tmdb), ("radarr", s.publish_radarr),
                                   ("kometa", s.publish_kometa)) if on]

    try:
        added, added_approved, extracted = _parse_into_job(
            job_id, fresh=fresh, auto_approve=auto_approve, kind="schedule")
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        if fresh:
            _fail(job_id, traceback.format_exc(limit=3))
        _finish_schedule(schedule_id, "error", f"Parsing failed: {exc}", 0, 0)
        return

    notes = [f"{extracted} titles on the page, {added} new"
             + (f" ({added_approved} auto-approved)" if added else "")]
    status = "ok"
    if not extracted:
        # An empty result for a scheduled list means the page/parser broke, not "nothing new".
        status = "error"
        notes.append("no titles extracted — the page layout or parser may have changed")
    with get_session() as session:
        job = session.get(Job, job_id)
        published = {p.target for p in job.publishes if p.status == "ok"}
    # Every enabled target is reported on every run so run summaries are comparable;
    # full publisher output goes to the list's Activity log.
    for target in targets:
        label = _TARGET_LABELS[target]
        # Radarr only needs registering once (it re-reads the TMDB list itself);
        # TMDB/Kometa are re-synced whenever new approved titles arrived.
        if target in published and (target == "radarr" or not added_approved):
            notes.append(f"{label} up to date")
            continue
        result, detail = _PUBLISHERS[target](job_id)
        if result == "ok":
            notes.append(f"{label} {_TARGET_DONE[target]}")
        else:
            status = "error" if result == "error" else status
            notes.append(f"{label} {'failed' if result == 'error' else 'skipped'}: {detail[:160]}")
    _finish_schedule(schedule_id, status, " · ".join(notes), added, extracted)


# ---------------------------------------------------------------- publishing

def _approved_movies(session, job_id: str) -> list[dict]:
    matches = session.query(Match).filter_by(job_id=job_id, state=APPROVED).all()
    return [
        {"tmdb_id": m.tmdb_id, "title": m.title, "year": m.year, "poster_path": m.poster_path}
        for m in matches
    ]


def _do_publish_tmdb_unlocked(job_id: str) -> tuple[str, str]:
    """Returns (status, detail): status is ok | error | skip (nothing recorded on skip)."""
    with get_session() as session:
        movies = _approved_movies(session, job_id)
        job = session.get(Job, job_id)
        list_name = job.list_name if job else "Collecta list"
        existing = (job.tmdb_list_id if job else "") or ""
    if not movies:
        return "skip", "No approved movies."
    try:
        result = tmdb_list.create_or_update_list(list_name, movies, existing or None)
        detail = f"Synced {result['added']} movie(s) to TMDB list {result['id']}: {result['url']}"
        status = "ok"
        with get_session() as session:
            job = session.get(Job, job_id)
            if job:
                job.tmdb_list_id = result["id"]
    except Exception as exc:  # noqa: BLE001
        detail, status = str(exc), "error"
    with get_session() as session:
        _record_publish(session, job_id, "tmdb", status, detail)
    return status, detail


def _do_publish_radarr_unlocked(job_id: str) -> tuple[str, str]:
    with get_session() as session:
        job = session.get(Job, job_id)
        list_name = job.list_name if job else "Collecta list"
        tmdb_list_id = (job.tmdb_list_id if job else "") or ""
    if not tmdb_list_id:
        return "skip", "Create the TMDB list first, then add it to Radarr."
    try:
        detail = radarr.add_tmdb_list(tmdb_list_id, list_name)
        status = "ok"
    except Exception as exc:  # noqa: BLE001
        detail, status = str(exc), "error"
    with get_session() as session:
        _record_publish(session, job_id, "radarr", status, detail)
    return status, detail


def _do_publish_kometa_unlocked(job_id: str) -> tuple[str, str]:
    with get_session() as session:
        movies = _approved_movies(session, job_id)
        job = session.get(Job, job_id)
        list_name = job.list_name if job else "Collecta list"
        source_url = job.source_url if job else ""
        tmdb_list_id = (job.tmdb_list_id if job else "") or ""
        collection_order = job.kometa_order if job else config.DEFAULT_KOMETA_ORDER
    if not movies:
        return "skip", "No approved movies."
    try:
        detail = kometa.create_collection(
            list_name, movies, source_url, tmdb_list_id, collection_order=collection_order)
        detail += " " + kometa.trigger_run(list_name)
        status = "ok"
    except Exception as exc:  # noqa: BLE001
        detail, status = str(exc), "error"
    with get_session() as session:
        _record_publish(session, job_id, "kometa", status, detail)
    return status, detail


def _do_publish_tmdb(job_id: str) -> tuple[str, str]:
    with _job_lock(job_id):
        return _do_publish_tmdb_unlocked(job_id)


def _do_publish_radarr(job_id: str) -> tuple[str, str]:
    with _job_lock(job_id):
        return _do_publish_radarr_unlocked(job_id)


def _do_publish_kometa(job_id: str) -> tuple[str, str]:
    with _job_lock(job_id):
        return _do_publish_kometa_unlocked(job_id)


_TARGET_LABELS = {"tmdb": "TMDB", "radarr": "Radarr", "kometa": "Kometa"}
_TARGET_DONE = {"tmdb": "synced", "radarr": "list registered", "kometa": "collection updated"}

_PUBLISHERS = {"tmdb": _do_publish_tmdb, "radarr": _do_publish_radarr, "kometa": _do_publish_kometa}


def _publish_all(job_id: str, targets: list[str]) -> list[dict]:
    """Run the publishers in order. Radarr reads the TMDB list, so it is skipped if TMDB failed."""
    results = []
    for target in targets:
        if target == "radarr" and any(r["target"] == "tmdb" and r["status"] != "ok" for r in results):
            results.append({"target": "radarr", "status": "skip",
                            "detail": "Skipped: the TMDB list wasn't synced."})
            continue
        status, detail = _PUBLISHERS[target](job_id)
        results.append({"target": target, "status": status, "detail": detail})
    return results


# ---------------------------------------------------------------- rename

def _rename_list(job_id: str, new_name: str) -> dict:
    """Rename a list everywhere it was published. Returns {list_name, results: [{target, status, detail}]}."""
    with _job_lock(job_id):
        with get_session() as session:
            job = session.get(Job, job_id)
            if not job:
                raise LookupError("not found")
            old_name = job.list_name or ""
            if new_name == old_name:
                return {"list_name": old_name, "results": []}
            slug = kometa.collection_path(new_name)
            for other in session.query(Job).filter(Job.id != job_id).all():
                if other.list_name and kometa.collection_path(other.list_name) == slug:
                    raise ValueError(f"Another list already uses this name: '{other.list_name}'.")
            published = {p.target for p in job.publishes if p.status == "ok"}
            old_tmdb = job.tmdb_list_id or ""
            movies = _approved_movies(session, job_id)
            source_url, order = job.source_url, job.kometa_order
            job.list_name = new_name
            for sched in session.query(Schedule).filter_by(job_id=job_id).all():
                sched.name = new_name

        results = [{"target": "collecta", "status": "ok", "detail": f"Renamed '{old_name}' to '{new_name}'."}]

        def record(target, status, detail):
            results.append({"target": target, "status": status, "detail": detail})
            with get_session() as session:
                _record_publish(session, job_id, target, status, detail)

        # TMDB v3 can't rename lists, so recreate it under the new name and move everything over.
        new_tmdb = old_tmdb
        if old_tmdb and movies:
            try:
                created = tmdb_list.create_or_update_list(new_name, movies, None)
                new_tmdb = created["id"]
                with get_session() as session:
                    session.get(Job, job_id).tmdb_list_id = new_tmdb
                record("tmdb", "ok", f"Recreated as '{new_name}': TMDB list {new_tmdb} "
                                     f"({created['added']} movies): {created['url']}")
            except Exception as exc:  # noqa: BLE001
                record("tmdb", "error", f"Could not recreate the TMDB list under the new name: {exc}")

        moved_ok = True
        if "radarr" in published and old_tmdb:
            try:
                record("radarr", "ok", radarr.rename_import_list(old_name, new_name, old_tmdb, new_tmdb))
            except Exception as exc:  # noqa: BLE001
                moved_ok = False
                record("radarr", "error", str(exc))
        if "kometa" in published and movies:
            try:
                detail = kometa.rename_collection(old_name, new_name, movies, source_url, new_tmdb, order,
                                                  old_tmdb_list_id=old_tmdb)
                record("kometa", "ok", detail + " " + kometa.trigger_run(new_name))
            except Exception as exc:  # noqa: BLE001
                moved_ok = False
                record("kometa", "error", str(exc))

        if new_tmdb != old_tmdb:
            if moved_ok:
                try:
                    tmdb_list.delete_list(old_tmdb)
                    results.append({"target": "tmdb", "status": "ok", "detail": f"Deleted old TMDB list {old_tmdb}."})
                except Exception as exc:  # noqa: BLE001
                    record("tmdb", "error", f"Old TMDB list {old_tmdb} could not be deleted: {exc}")
            else:
                # Something still reads the old list; deleting it would break that target.
                results.append({"target": "tmdb", "status": "warning",
                                "detail": f"Kept old TMDB list {old_tmdb} because a target still uses it."})
        return {"list_name": new_name, "results": results}


def _publish_response(status: str, detail: str):
    if status == "skip":
        return jsonify({"error": detail}), 400
    return jsonify({"status": status, "detail": detail}), (200 if status == "ok" else 400)


# ---------------------------------------------------------------- serialization

MANUAL_EVIDENCE = "__manual__"


def _match_origin(job: Job, m: Match, sources: dict) -> dict:
    """Where a match came from: extracted title, source line and which source."""
    src = sources.get(m.source_id) if m.source_id else None
    manual = m.evidence == MANUAL_EVIDENCE
    evidence = "" if manual else (m.evidence or "")
    if not evidence and not manual:
        # Matches made before evidence was stored: look the title up in the saved text.
        text = src.source_text if src else job.source_text
        evidence = extract.locate_evidence(text or "", m.raw_title or m.title or "")
    return {
        "raw_title": m.raw_title or "",
        "evidence": evidence,
        "image_url": f"/api/frames/{m.evidence_image}" if m.evidence_image else "",
        "source_label": ("Pasted text" if src.content_type == "pasted_text" else src.url) if src else "",
        "source_id": m.source_id,
        "manual": manual,
    }


def _job_dict(session, job: Job) -> dict:
    sources = {src.id: src for src in job.sources}
    return {
        "id": job.id,
        "source_url": job.source_url,
        "list_name": job.list_name,
        "status": job.status,
        "stage": job.stage,
        "error": job.error,
        "content_type": job.content_type or "auto",
        "tmdb_list_id": job.tmdb_list_id or "",
        "kometa_order": job.kometa_order,
        "radarr_status": models.json.loads(job.radarr_status) if job.radarr_status else {},
        "radarr_checked_at": job.radarr_checked_at.isoformat() if job.radarr_checked_at else "",
        "matches": [
            {
                "id": m.id,
                "tmdb_id": m.tmdb_id,
                "title": m.title,
                "year": m.year,
                "poster_url": tmdb.poster_url(m.poster_path),
                "overview": m.overview,
                "state": m.state,
                **_match_origin(job, m, sources),
                "alternates": [
                    {**a, "poster_url": tmdb.poster_url(a.get("poster_path", ""))}
                    for a in m.alternates
                ],
            }
            # Unmatched (no TMDB id) first so they are easy to resolve.
            for m in sorted(job.matches, key=lambda x: (x.tmdb_id is not None, x.id))
        ],
        "publishes": [
            {"target": p.target, "status": p.status, "detail": p.detail, "at": _iso(p.created_at)}
            for p in sorted(job.publishes, key=lambda x: x.id)
        ],
        "schedule": next((
            {"id": s.id, "interval_hours": s.interval_hours, "enabled": bool(s.enabled),
             "next_run_at": _iso(s.next_run_at), "last_run_at": _iso(s.last_run_at)}
            for s in session.query(Schedule).filter_by(job_id=job.id).limit(1)
        ), None),
        "imports": [
            {"id": src.id, "url": "" if src.content_type == "pasted_text" else src.url,
             "content_type": src.content_type, "status": src.status, "message": src.message,
             "added": src.added, "at": _iso(src.created_at)}
            for src in sorted(job.sources, key=lambda x: x.id, reverse=True)
        ],
        "unsynced": _unsynced(job),
    }


def _unsynced(job: Job) -> dict:
    """Approved titles added after each target's last successful sync (Radarr reads TMDB)."""
    out = {}
    for target in ("tmdb", "kometa"):
        last = max((p.created_at for p in job.publishes if p.target == target and p.status == "ok"),
                   default=None)
        if last:
            out[target] = sum(1 for m in job.matches if m.state == APPROVED and m.tmdb_id
                              and m.created_at and m.created_at > last)
    return out


def _record_publish(session, job_id: str, target: str, status: str, detail: str) -> None:
    metrics.PUBLISHES.labels(target, "ok" if status == "ok" else "error").inc()
    session.add(Publish(job_id=job_id, target=target, status=status, detail=detail))


# ---------------------------------------------------------------- routes

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/job/<job_id>")
def job_page(job_id: str):
    return render_template("job.html", job_id=job_id, radarr_web_url=config.RADARR_WEB_URL,
                           kometa_order_options=config.KOMETA_ORDER_OPTIONS,
                           publish_all_targets=list(config.PUBLISH_ALL_TARGETS))


@app.route("/api/content-types")
def content_types():
    url = (request.args.get("url") or "").strip()
    return jsonify({
        "types": content_kb.list_types(),
        "suggested": content_kb.detect(url) if url else "auto",
    })


@app.route("/api/jobs", methods=["POST"])
def create_job():
    data = request.get_json(force=True)
    url = (data.get("url") or "").strip()
    text = (data.get("text") or "").strip()
    if not url and not text:
        return jsonify({"error": "url or text is required"}), 400
    list_name = (data.get("list_name") or "").strip()  # optional; suggested after analysis
    content_type = (data.get("content_type") or "auto").strip() or "auto"
    if text and not url:
        # Pasted text has no link to fetch; store the text itself as the source.
        url, content_type = text, "pasted_text"
    force = bool(data.get("force"))
    job_id = models.job_id_for_url(url, content_type)
    with get_session() as session:
        existing = session.get(Job, job_id)
        if existing and not force:
            return jsonify({"id": job_id, "cached": True})
        if existing:
            # Rescan merges new titles into the list; approvals, TMDB list and publishes are kept.
            if existing.status in _ACTIVE_JOB:
                return jsonify({"id": job_id, "error": "This list is already being parsed."}), 409
            existing.status, existing.stage, existing.error = models.QUEUED, "", ""
        else:
            session.add(Job(id=job_id, source_url=url, list_name=list_name,
                            content_type=content_type, status=models.QUEUED))
    shutil.rmtree(os.path.join(config.JOBS_DIR, job_id), ignore_errors=True)
    _job_queue.put(("job", job_id))
    return jsonify({"id": job_id})


@app.route("/api/jobs")
def all_jobs():
    with get_session() as session:
        schedules = {s.job_id: s for s in session.query(Schedule).all() if s.job_id}
        out = []
        for j in session.query(Job).order_by(Job.created_at.desc()).all():
            s = schedules.get(j.id)
            out.append({
                "id": j.id,
                "source_url": j.source_url if j.content_type != "pasted_text" else "",
                "list_name": j.list_name,
                "status": j.status,
                "content_type": j.content_type or "auto",
                "count": len(j.matches),
                "approved": sum(1 for m in j.matches if m.state == APPROVED),
                "unmatched": sum(1 for m in j.matches if not m.tmdb_id and m.state != REJECTED),
                "published": sorted({p.target for p in j.publishes if p.status == "ok"}),
                "tmdb_list_id": j.tmdb_list_id or "",
                "created_at": _iso(j.created_at),
                "schedulable": (j.content_type or "auto") != "pasted_text",
                "schedule": {
                    "id": s.id, "interval_hours": s.interval_hours, "enabled": bool(s.enabled),
                    "next_run_at": _iso(s.next_run_at), "last_status": s.last_status or "",
                } if s else None,
            })
        return jsonify({"jobs": out})


@app.route("/lists")
def lists_page():
    return render_template("lists.html")


@app.route("/api/jobs/recent")
def recent_jobs():
    with get_session() as session:
        jobs = session.query(Job).order_by(Job.created_at.desc()).limit(5).all()
        return jsonify({"jobs": [
            {
                "id": j.id,
                "source_url": j.source_url,
                "list_name": j.list_name,
                "status": j.status,
                "count": len(j.matches),
                "content_type": j.content_type or "auto",
            }
            for j in jobs
        ]})


@app.route("/api/jobs/<job_id>")
def get_job(job_id: str):
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        return jsonify(_job_dict(session, job))


@app.route("/api/jobs/<job_id>", methods=["DELETE"])
def delete_job(job_id: str):
    shutil.rmtree(os.path.join(config.JOBS_DIR, str(job_id)), ignore_errors=True)
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        _delete_job(session, job)
    return jsonify({"ok": True})


def _delete_job(session, job: Job) -> None:
    # Otherwise the next scheduled run would silently recreate the list.
    session.query(Schedule).filter_by(job_id=job.id).delete()
    images = {m.evidence_image for m in job.matches if m.evidence_image}
    session.delete(job)  # cascades to candidates/matches/publishes
    session.flush()
    frames.delete_unused(session, images)


@app.route("/api/jobs/<job_id>/kometa-run", methods=["POST"])
def kometa_run(job_id: str):
    with get_session() as session:
        job = session.get(Job, job_id)
        list_name = job.list_name if job else ""
    if not list_name:
        return jsonify({"error": "no list name"}), 400
    return jsonify({"detail": kometa.trigger_run(list_name)})


@app.route("/api/jobs/<job_id>/name", methods=["POST"])
@app.route("/api/jobs/<job_id>/rename", methods=["POST"])
def rename_job(job_id: str):
    data = request.get_json(force=True) or {}
    name = " ".join(str(data.get("list_name") or data.get("name") or "").split())[:200]
    if not name:
        return jsonify({"error": "Name can't be empty."}), 400
    try:
        return jsonify(_rename_list(job_id, name))
    except LookupError:
        return jsonify({"error": "not found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 409


@app.route("/api/jobs/<job_id>/import", methods=["POST"])
def import_into_job(job_id: str):
    """Parse another link (or pasted text) and merge its titles into this list."""
    data = request.get_json(force=True) or {}
    url = (data.get("url") or "").strip()
    text = (data.get("text") or "").strip()
    content_type = (data.get("content_type") or "auto").strip() or "auto"
    if text and not url:
        url, content_type = text, "pasted_text"
    if not url:
        return jsonify({"error": "url or text is required"}), 400
    if content_type != "pasted_text" and not url.startswith(("http://", "https://")):
        return jsonify({"error": "A valid http(s) URL is required."}), 400
    if content_type == "auto":
        content_type = content_kb.detect(url)
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        if job.status in _ACTIVE_JOB:
            return jsonify({"error": "This list is already being parsed."}), 409
        if url == job.source_url:
            return jsonify({"error": "That's this list's own source — use Rescan instead."}), 400
        src = JobSource(job_id=job_id, url=url, content_type=content_type, status="queued")
        session.add(src)
        job.status, job.stage, job.error = models.QUEUED, "Queued import", ""
        session.flush()
        source_id = src.id
    _job_queue.put(("import", source_id))
    return jsonify({"id": job_id, "import_id": source_id})


@app.route("/api/jobs/<job_id>/add-to", methods=["POST"])
def add_to_list(job_id: str):
    """Merge this list's reviewed titles into another list, optionally removing this one."""
    data = request.get_json(force=True) or {}
    target_id = str(data.get("target_id") or "").strip()
    if not target_id:
        return jsonify({"error": "Pick a list to add the titles to."}), 400
    if target_id == job_id:
        return jsonify({"error": "Pick a different list."}), 400
    with get_session() as session:
        job, target = session.get(Job, job_id), session.get(Job, target_id)
        if not job or not target:
            return jsonify({"error": "not found"}), 404
        if job.status in _ACTIVE_JOB or target.status in _ACTIVE_JOB:
            return jsonify({"error": "Wait for parsing to finish."}), 409
        moving = [m for m in sorted(job.matches, key=lambda x: x.id) if m.state != REJECTED]
        if not moving:
            return jsonify({"error": "This list has no titles to add."}), 400
        added = _merge_matches(session, job, target, moving)
        if target.status == models.ERROR:
            target.status, target.stage, target.error = AWAITING_APPROVAL, "Review the matches", ""
        if data.get("remove"):
            _delete_job(session, job)
    return jsonify({"id": target_id, "added": added, "skipped": len(moving) - added})


def _merge_matches(session, job: Job, target: Job, moving: list[Match]) -> int:
    """Copy matches with their review state and origin, skipping titles `target` already has."""
    seen_tmdb = {m.tmdb_id for m in target.matches if m.tmdb_id}
    seen_titles = {(m.raw_title or m.title or "").strip().lower() for m in target.matches}
    new = []
    for m in moving:
        title = (m.raw_title or m.title or "").strip().lower()
        if (m.tmdb_id in seen_tmdb) if m.tmdb_id else (title in seen_titles):
            continue
        seen_titles.add(title)
        if m.tmdb_id:
            seen_tmdb.add(m.tmdb_id)
        new.append(m)

    # The list's own source (None) plus the sources that had been imported into it.
    origins = {None: (job.source_url, job.content_type or "auto", job.source_text)}
    origins.update({s.id: (s.url, s.content_type, s.source_text) for s in job.sources})
    source_ids = {}
    for old_id in dict.fromkeys([None, *(m.source_id for m in new)]):
        url, content_type, text = origins.get(old_id, origins[None])
        count = sum(1 for m in new if m.source_id == old_id)
        src = JobSource(
            job_id=target.id, url=url, content_type=content_type, source_text=text, status="ok",
            extracted=sum(1 for m in moving if m.source_id == old_id), added=count,
            message=f"Added from the list '{job.list_name or 'Untitled list'}'")
        session.add(src)
        session.flush()
        source_ids[old_id] = src.id

    for m in new:
        session.add(Match(
            job_id=target.id, tmdb_id=m.tmdb_id, title=m.title, year=m.year,
            poster_path=m.poster_path, overview=m.overview, state=m.state,
            alternates_json=m.alternates_json, raw_title=m.raw_title, evidence=m.evidence,
            evidence_image=m.evidence_image, source_id=source_ids[m.source_id],
        ))
        if m.raw_title:
            # Rescans skip known raw titles, so swapped matches aren't re-added as the original guess.
            session.add(models.Candidate(job_id=target.id, raw_title=m.raw_title,
                                         year_hint=m.year, evidence=m.evidence))
    return len(new)


@app.route("/api/jobs/<job_id>/kometa-order", methods=["POST"])
def update_kometa_order(job_id: str):
    data = request.get_json(force=True)
    order = data.get("kometa_order") if isinstance(data, dict) else None
    if not isinstance(order, str) or order not in config.KOMETA_ORDER_OPTIONS:
        return jsonify({"error": "Unsupported Kometa collection order."}), 400
    with _job_lock(job_id):
        with get_session() as session:
            job = session.get(Job, job_id)
            if not job:
                return jsonify({"error": "not found"}), 404
            if order == "custom" and not job.tmdb_list_id:
                return jsonify({"error": "Create a TMDB list first to use TMDB list order."}), 400
            job.kometa_order = order
    return jsonify({"kometa_order": order})


@app.route("/api/tmdb/search")
def tmdb_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"results": []})
    results = tmdb.search(q, limit=10, include_adult=True)
    for r in results:
        r["poster_url"] = tmdb.poster_url(r["poster_path"])
    return jsonify({"results": results})


@app.route("/api/jobs/<job_id>/matches", methods=["POST"])
def update_matches(job_id: str):
    data = request.get_json(force=True)
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        for upd in data.get("updates", []):
            m = session.get(Match, upd.get("id"))
            if not m or m.job_id != job_id:
                continue
            if "state" in upd:
                m.state = upd["state"]
            for field in ("tmdb_id", "title", "year", "poster_path", "overview"):
                if field in upd and upd[field] is not None:
                    setattr(m, field, upd[field])
        for add in data.get("added", []):
            if not add.get("tmdb_id"):
                continue
            session.add(Match(
                job_id=job_id, tmdb_id=add["tmdb_id"], title=add.get("title"),
                year=add.get("year"), poster_path=add.get("poster_path", ""),
                overview=add.get("overview", ""), state=APPROVED, evidence=MANUAL_EVIDENCE,
            ))
        session.flush()
        return jsonify(_job_dict(session, job))


@app.route("/api/jobs/<job_id>/radarr-status")
def radarr_status(job_id: str):
    with get_session() as session:
        matches = session.query(Match).filter_by(job_id=job_id).all()
        ids = [m.tmdb_id for m in matches if m.tmdb_id]
    try:
        statuses = radarr.library_status(ids)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400
    payload = {str(k): v for k, v in statuses.items()}
    checked_at = datetime.utcnow()
    with get_session() as session:
        job = session.get(Job, job_id)
        if job:
            job.radarr_status = models.json.dumps(payload)
            job.radarr_checked_at = checked_at
    return jsonify({"statuses": payload, "checked_at": checked_at.isoformat()})


@app.route("/api/jobs/<job_id>/radarr-import", methods=["POST"])
def radarr_import(job_id: str):
    try:
        detail = radarr.import_downloads()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400
    return jsonify({"detail": detail})


@app.route("/api/jobs/<job_id>/radarr-rescue", methods=["POST"])
def radarr_rescue(job_id: str):
    with get_session() as session:
        matches = session.query(Match).filter_by(job_id=job_id).all()
        ids = [m.tmdb_id for m in matches if m.tmdb_id]
    try:
        detail = radarr.rescue_searching(ids)
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400
    return jsonify({"detail": detail})


@app.route("/api/jobs/<job_id>/radarr", methods=["POST"])
def publish_radarr(job_id: str):
    return _publish_response(*_do_publish_radarr(job_id))


@app.route("/api/jobs/<job_id>/kometa", methods=["POST"])
def publish_kometa(job_id: str):
    return _publish_response(*_do_publish_kometa(job_id))


@app.route("/api/jobs/<job_id>/publish-all", methods=["POST"])
def publish_all(job_id: str):
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        if job.status in _ACTIVE_JOB:
            return jsonify({"error": "Wait for parsing to finish."}), 409
    targets = list(config.PUBLISH_ALL_TARGETS) or list(settings.TARGETS)
    results = _publish_all(job_id, targets)
    ok = all(r["status"] == "ok" for r in results)
    return jsonify({"ok": ok, "results": results}), (200 if ok else 207)


@app.route("/api/jobs/<job_id>/source")
def job_source_text(job_id: str):
    with get_session() as session:
        job = session.get(Job, job_id)
        if not job:
            return jsonify({"error": "not found"}), 404
        texts = [{"id": None, "label": "Pasted text" if job.content_type == "pasted_text" else job.source_url,
                  "text": job.source_text or ""}]
        texts += [{"id": src.id, "label": "Pasted text" if src.content_type == "pasted_text" else src.url,
                   "text": src.source_text or ""} for src in sorted(job.sources, key=lambda x: x.id)]
        return jsonify({"sources": texts})


@app.route("/api/frames/<name>")
def frame_image(name: str):
    # Names are content hashes, so the browser can cache them for good.
    return send_from_directory(config.FRAMES_DIR, name, max_age=31536000)


@app.route("/api/jobs/<job_id>/tmdb", methods=["POST"])
def publish_tmdb(job_id: str):
    return _publish_response(*_do_publish_tmdb(job_id))


# ---- TMDB account authentication (v3 session) ----

@app.route("/api/tmdb/status")
def tmdb_status():
    return jsonify({"configured": tmdb_list.configured(), "authed": tmdb_list.is_authed()})


@app.route("/api/tmdb/auth", methods=["POST"])
def tmdb_auth():
    try:
        return jsonify(tmdb_list.start_auth())
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400


@app.route("/api/tmdb/auth/finish", methods=["POST"])
def tmdb_auth_finish():
    token = (request.get_json(force=True).get("request_token") or "").strip()
    if not token:
        return jsonify({"error": "request_token required"}), 400
    try:
        return jsonify({"authed": tmdb_list.finish_auth(token)})
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": str(exc)}), 400


# ---- Scheduled parsings ----

_SCHEDULE_FLAGS = ("enabled", "auto_approve", "publish_tmdb", "publish_radarr", "publish_kometa")


def _iso(dt: datetime | None) -> str:
    return dt.isoformat() + "Z" if dt else ""


def _schedule_dict(session, s: Schedule) -> dict:
    job = session.get(Job, s.job_id) if s.job_id else None
    matches = job.matches if job else []
    return {
        "id": s.id,
        "name": s.name or (job.list_name if job else "") or "",
        "source_url": s.source_url,
        "content_type": s.content_type or "auto",
        "interval_hours": s.interval_hours,
        **{f: bool(getattr(s, f)) for f in _SCHEDULE_FLAGS},
        "job_id": s.job_id if job else "",
        "list_name": job.list_name if job else "",
        "tmdb_list_id": (job.tmdb_list_id or "") if job else "",
        "published": sorted({p.target for p in job.publishes if p.status == "ok"}) if job else [],
        "count": len(matches),
        "approved": sum(1 for m in matches if m.state == APPROVED),
        "review": sum(1 for m in matches if m.state == REVIEW),
        "last_run_at": _iso(s.last_run_at),
        "next_run_at": _iso(s.next_run_at),
        "last_status": s.last_status or "",
        "last_message": s.last_message or "",
        "last_added": s.last_added or 0,
        "last_extracted": s.last_extracted or 0,
    }


def _apply_schedule_fields(s: Schedule, data: dict) -> str | None:
    """Validate and copy editable fields; returns an error message or None."""
    if "url" in data:
        url = (data.get("url") or "").strip()
        if not url.startswith(("http://", "https://")):
            return "A valid http(s) URL is required."
        s.source_url = url
    if "content_type" in data or not s.content_type:
        ctype = (data.get("content_type") or "auto").strip() or "auto"
        s.content_type = content_kb.detect(s.source_url) if ctype == "auto" else ctype
    if "name" in data:
        s.name = (data.get("name") or "").strip()[:200]
    if "interval_hours" in data:
        try:
            hours = int(data["interval_hours"])
        except (TypeError, ValueError):
            return "interval_hours must be a number."
        if not 1 <= hours <= 24 * 366:
            return "interval_hours must be between 1 and 8784."
        s.interval_hours = hours
        if s.last_run_at:
            s.next_run_at = s.last_run_at + timedelta(hours=hours)
    for flag in _SCHEDULE_FLAGS:
        if flag in data:
            setattr(s, flag, bool(data[flag]))
    return None


# ---- Kometa ----

@app.route("/kometa")
def kometa_page():
    return render_template("kometa.html")


@app.route("/api/kometa/status")
def kometa_status_api():
    from . import kometa_status
    try:
        data = kometa_status.status()
        data["runs"] = kometa_status.runs(25)
    except Exception as exc:  # noqa: BLE001 - e.g. logs dir not mounted
        return jsonify({"error": str(exc)}), 500
    return jsonify(data)


@app.route("/api/kometa/runs/<run_id>")
def kometa_run_details(run_id: str):
    from . import kometa_status
    try:
        return jsonify(kometa_status.run_details(run_id))
    except (ValueError, FileNotFoundError):
        return jsonify({"error": "not found"}), 404


@app.route("/api/kometa/runs/<run_id>/log")
def kometa_run_log(run_id: str):
    from . import kometa_status
    lines = max(50, min(int(request.args.get("lines") or 400), 3000))
    try:
        return jsonify(kometa_status.log_tail(run_id, lines, request.args.get("level", "")))
    except (ValueError, FileNotFoundError):
        return jsonify({"error": "not found"}), 404


def _collecta_collections(session) -> dict:
    """Plex collection title -> (job id, list name, Kometa file stem) for lists published to Kometa."""
    out = {}
    for job in session.query(Job).all():
        if any(p.target == "kometa" and p.status == "ok" for p in job.publishes) and job.list_name:
            stem = os.path.basename(kometa.collection_path(job.list_name))[:-4]
            out[job.list_name] = {"job_id": job.id, "file": stem}
    return out


@app.route("/api/kometa/collections")
def kometa_collections():
    from . import kometa_status
    try:
        items = kometa_status.plex_collections()
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Could not read Plex collections: {exc}"}), 502
    with get_session() as session:
        ours = _collecta_collections(session)
    for c in items:
        c["collecta"] = ours.get(c["title"])
    in_plex = {c["title"] for c in items}
    missing = [{"title": t, **v} for t, v in ours.items() if t not in in_plex]
    return jsonify({"collections": items, "missing": missing, "library": config.KOMETA_LIBRARY})


@app.route("/api/kometa/run", methods=["POST"])
def kometa_start_run():
    from . import kometa_status
    data = request.get_json(force=True) or {}
    mode, value = data.get("mode", ""), (data.get("value") or "").strip()
    with get_session() as session:
        ours = _collecta_collections(session)
    if mode == "collecta":
        files = [v["file"] for v in ours.values()
                 if os.path.exists(os.path.join(config.KOMETA_CONFIG_DIR, v["file"] + ".yml"))]
        if not files:
            return jsonify({"error": "No Collecta collections have been published to Kometa yet."}), 400
        mode, value = "files", "|".join(files)
    elif mode == "collection":
        try:
            known = {c["title"] for c in kometa_status.plex_collections()} | set(ours)
        except Exception:  # noqa: BLE001
            known = set(ours)
        if value not in known:
            return jsonify({"error": "Unknown collection."}), 400
    elif mode != "library":
        return jsonify({"error": "Unknown run type."}), 400
    latest = kometa_status.runs(1)
    if latest and latest[0]["state"] == "running":
        return jsonify({"error": "Kometa is already running; wait for it to finish."}), 409
    try:
        started = kometa_status.start_run(mode, value)
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception as exc:  # noqa: BLE001
        return jsonify({"error": f"Could not start Kometa: {exc}"}), 502
    return jsonify({"ok": True, "command": started})


# ---- Settings ----

@app.route("/settings")
def settings_page():
    return render_template("settings.html")


@app.route("/api/settings")
def get_settings():
    with get_session() as session:
        data = settings.public(session)
    data["tmdb"] = {"configured": tmdb_list.configured(), "authed": tmdb_list.is_authed()}
    return jsonify(data)


@app.route("/api/settings", methods=["POST"])
def save_settings():
    data = request.get_json(force=True) or {}
    try:
        with get_session() as session:
            settings.save(session, data.get("values") or {}, data.get("reset") or [])
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return get_settings()


@app.route("/api/settings/test/<group>", methods=["POST"])
def test_settings(group: str):
    """Check a service with the *saved* settings; returns {ok, detail, ...extras}."""
    try:
        return jsonify({"ok": True, **_TESTS[group]()})
    except KeyError:
        return jsonify({"error": "unknown group"}), 404
    except Exception as exc:  # noqa: BLE001
        return jsonify({"ok": False, "detail": str(exc)[:300]})


def _test_ai() -> dict:
    resp = extract._llm().chat.completions.create(
        model=config.LLM_MODEL, messages=[{"role": "user", "content": "Reply with the word OK."}],
        max_tokens=5, temperature=0)
    reply = ((resp.choices or [None])[0].message.content or "").strip() if resp.choices else ""
    try:
        models_list = sorted(m.id for m in extract._llm().models.list())
    except Exception:  # noqa: BLE001 - listing is optional
        models_list = []
    return {"detail": f"{config.LLM_MODEL} replied: {reply[:40] or '(empty)'}", "models": models_list}


def _test_radarr() -> dict:
    status = radarr._get("system/status")
    profiles = [p["name"] for p in radarr._get("qualityprofile")]
    folders = [f["path"] for f in radarr._get("rootfolder")]
    problems = []
    if config.RADARR_QUALITY_PROFILE not in profiles:
        problems.append(f"quality profile '{config.RADARR_QUALITY_PROFILE}' not found")
    if config.RADARR_ROOT_FOLDER not in folders:
        problems.append(f"root folder '{config.RADARR_ROOT_FOLDER}' not found")
    detail = f"Radarr {status.get('version', '?')}" + (f" — {'; '.join(problems)}" if problems else " — OK")
    return {"ok": not problems, "detail": detail, "profiles": profiles, "folders": folders}


def _test_tmdb() -> dict:
    import requests as _rq
    resp = _rq.get("https://api.themoviedb.org/3/configuration",
                   params={"api_key": config.TMDB_API_KEY}, timeout=15)
    if resp.status_code != 200:
        raise RuntimeError(f"TMDB rejected the API key ({resp.status_code}).")
    account = "connected" if tmdb_list.is_authed() else "not connected (needed to create lists)"
    return {"detail": f"API key OK; account {account}."}


def _test_kometa() -> dict:
    path = os.path.join(config.KOMETA_CONFIG_DIR, "config.yml")
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    import re as _re
    if not _re.search(rf"^  {_re.escape(config.KOMETA_LIBRARY)}:(\s|$)", text, _re.M):
        raise RuntimeError(f"Library '{config.KOMETA_LIBRARY}' not found in config.yml.")
    settings.parse_extra_yaml(config.KOMETA_EXTRA_YAML)
    import docker as _docker
    state = _docker.from_env().containers.get(config.KOMETA_CONTAINER).status
    return {"detail": f"config.yml has library '{config.KOMETA_LIBRARY}'; container "
                      f"'{config.KOMETA_CONTAINER}' is {state}."}


_TESTS = {"ai": _test_ai, "radarr": _test_radarr, "tmdb": _test_tmdb, "kometa": _test_kometa}


@app.route("/api/tmdb/disconnect", methods=["POST"])
def tmdb_disconnect():
    from .models import kv_set
    with get_session() as session:
        kv_set(session, "tmdb_session", "")
    return jsonify({"authed": False})


@app.route("/schedules")
def schedules_page():
    return render_template("schedules.html")


@app.route("/api/schedules")
def list_schedules():
    with get_session() as session:
        rows = session.query(Schedule).order_by(Schedule.created_at.desc()).all()
        return jsonify({"schedules": [_schedule_dict(session, s) for s in rows]})


@app.route("/api/schedules", methods=["POST"])
def create_schedule():
    data = request.get_json(force=True) or {}
    job_id = (data.get("job_id") or "").strip()
    if not job_id and not (data.get("url") or "").strip():
        return jsonify({"error": "url or job_id is required"}), 400
    data.setdefault("interval_hours", 168)
    run_now = data.get("run_now", True)
    with get_session() as session:
        s = Schedule(source_url="", content_type="", enabled=True, auto_approve=True)
        if job_id:
            # Schedule an existing list: its source is fixed, new titles merge into it.
            job = session.get(Job, job_id)
            if not job:
                return jsonify({"error": "list not found"}), 404
            if (job.content_type or "auto") == "pasted_text":
                return jsonify({"error": "Pasted text has no link to re-fetch."}), 400
            data = {k: v for k, v in data.items() if k not in ("url", "content_type")}
            s.source_url, s.content_type = job.source_url, job.content_type or "auto"
            data.setdefault("name", job.list_name or "")
        err = _apply_schedule_fields(s, data)
        if err:
            return jsonify({"error": err}), 400
        s.job_id = job_id or models.job_id_for_url(s.source_url, s.content_type)
        dup = session.query(Schedule).filter_by(job_id=s.job_id).first()
        if dup:
            return jsonify({"error": "This list already has a schedule.", "schedule_id": dup.id}), 409
        now = datetime.utcnow()
        s.next_run_at = now if run_now else now + timedelta(hours=s.interval_hours)
        session.add(s)
        session.flush()
        sid = s.id
    _enqueue_due_schedules()
    with get_session() as session:
        return jsonify(_schedule_dict(session, session.get(Schedule, sid))), 201


@app.route("/api/schedules/<int:schedule_id>", methods=["PATCH"])
def update_schedule(schedule_id: int):
    data = request.get_json(force=True) or {}
    with get_session() as session:
        s = session.get(Schedule, schedule_id)
        if not s:
            return jsonify({"error": "not found"}), 404
        old_key = (s.source_url, s.content_type)
        err = _apply_schedule_fields(s, data)
        if err:
            return jsonify({"error": err}), 400
        if (s.source_url, s.content_type) != old_key:
            # A different source means a different list; start it fresh on the next tick.
            new_job_id = models.job_id_for_url(s.source_url, s.content_type)
            if session.query(Schedule).filter(Schedule.job_id == new_job_id, Schedule.id != s.id).first():
                session.rollback()
                return jsonify({"error": "Another schedule already parses this link."}), 409
            s.job_id = new_job_id
            s.next_run_at = datetime.utcnow()
        session.flush()
        return jsonify(_schedule_dict(session, s))


@app.route("/api/schedules/<int:schedule_id>", methods=["DELETE"])
def delete_schedule(schedule_id: int):
    with get_session() as session:
        s = session.get(Schedule, schedule_id)
        if not s:
            return jsonify({"error": "not found"}), 404
        session.delete(s)  # the collected list (job) is kept
    return jsonify({"ok": True})


@app.route("/api/schedules/<int:schedule_id>/run", methods=["POST"])
def run_schedule_now(schedule_id: int):
    with get_session() as session:
        s = session.get(Schedule, schedule_id)
        if not s:
            return jsonify({"error": "not found"}), 404
        if (s.last_status or "") in _ACTIVE:
            return jsonify({"error": "Already queued or running."}), 409
        s.last_status = "queued"
        s.next_run_at = datetime.utcnow()
    _job_queue.put(("schedule", schedule_id))
    return jsonify({"ok": True})


@app.route("/metrics")
def prometheus_metrics():
    body, content_type = metrics.render()
    return Response(body, mimetype=content_type.split(";")[0], content_type=content_type)
