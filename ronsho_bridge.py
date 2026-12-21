import difflib
import json
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Any

import db_adapter as db

INBOX_DIR = Path(__file__).resolve().parent / "ronsho_inbox"
PROCESSED_DIR = INBOX_DIR / "processed"


def ensure_inbox_dirs() -> None:
    INBOX_DIR.mkdir(parents=True, exist_ok=True)
    PROCESSED_DIR.mkdir(parents=True, exist_ok=True)


def list_pending_sessions() -> list[Path]:
    if not INBOX_DIR.exists():
        return []
    return sorted(INBOX_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)


def list_pending_entries(sqlite_path: str | None = None) -> list[dict[str, Any]]:
    """Return pending ronsho sessions from Supabase (when cloud DB is active) and/or local inbox."""
    entries: list[dict[str, Any]] = []

    if db.is_postgres():
        try:
            conn = db.get_connection(sqlite_path=sqlite_path)
            c = conn.cursor()
            c.execute(
                "SELECT id, file_name, session_date, payload_json FROM ronsho_inbox "
                "WHERE status = 'pending' ORDER BY id DESC"
            )
            for row in c.fetchall():
                rid, fname, sdate, raw_json = row[0], row[1], row[2], row[3]
                payload = raw_json if isinstance(raw_json, dict) else json.loads(str(raw_json))
                entries.append(
                    {
                        "source": "db",
                        "key": f"db_{rid}",
                        "db_id": int(rid),
                        "name": str(fname or f"cloud_session_{rid}.json"),
                        "session_date": str(sdate or payload.get("sessionDate", "")),
                        "payload": payload,
                    }
                )
            conn.close()
        except Exception:
            pass

    for p in list_pending_sessions():
        try:
            payload = load_session_file(p)
        except Exception:
            continue
        entries.append(
            {
                "source": "file",
                "key": f"file_{p.stem}",
                "path": p,
                "name": p.name,
                "session_date": str(payload.get("sessionDate", "")),
                "payload": payload,
            }
        )
    return entries


def archive_entry(entry: dict[str, Any], sqlite_path: str | None = None) -> None:
    if entry.get("source") == "db" and entry.get("db_id") is not None:
        conn = db.get_connection(sqlite_path=sqlite_path)
        c = conn.cursor()
        c.execute("UPDATE ronsho_inbox SET status = 'archived' WHERE id = ?", (int(entry["db_id"]),))
        conn.commit()
        conn.close()
    elif entry.get("source") == "file" and entry.get("path") is not None:
        archive_session_file(Path(entry["path"]))


def load_session_file(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def load_session_bytes(raw_bytes: bytes) -> dict[str, Any]:
    return json.loads(raw_bytes.decode("utf-8"))


def archive_session_file(path: Path) -> Path | None:
    if not path.exists():
        return None
    ensure_inbox_dirs()
    dest = PROCESSED_DIR / path.name
    if dest.exists():
        stem = path.stem
        stamp = datetime.now().strftime("%H%M%S")
        dest = PROCESSED_DIR / f"{stem}_{stamp}{path.suffix}"
    shutil.move(str(path), str(dest))
    return dest


def _norm(text: str) -> str:
    s = str(text or "").lower().strip()
    s = re.sub(r"[\s\-_・、。,:：/（）()「」『』\[\]【】]", "", s)
    return s


def map_ronsho_subject(raw_subject: str, registered_subjects: list[str]) -> str:
    """Map a ronsho-app sheet/subject name to the user's registered review-app subject.
    Since ronsho-app focuses on theory/arguments (論証), prefer 理論 over 計算 when both exist.
    """
    raw = str(raw_subject or "").strip()
    if not raw:
        return registered_subjects[0] if registered_subjects else "その他"

    if raw in registered_subjects:
        return raw

    # Theory-first preference for CPA subjects
    theory_prefs: list[tuple[str, list[str]]] = [
        ("財務", ["財務理論", "財務会計論", "財務計算"]),
        ("財理", ["財務理論", "財務会計論"]),
        ("管理", ["管理理論", "管理会計論", "管理計算"]),
        ("監査", ["監査論"]),
        ("企業", ["企業法"]),
        ("会社", ["企業法"]),
        ("租税", ["租税法"]),
        ("法人税", ["租税法"]),
        ("所得税", ["租税法"]),
        ("消費税", ["租税法"]),
        ("経営", ["経営学"]),
    ]
    for kw, candidates in theory_prefs:
        if kw in raw:
            for cand in candidates:
                if cand in registered_subjects:
                    return cand

    # Prefix / substring match against any custom registered subject
    for subj in registered_subjects:
        if subj and subj != "その他" and (subj in raw or raw in subj):
            return subj
    for subj in registered_subjects:
        if len(raw) >= 2 and subj.startswith(raw[:2]):
            return subj

    return registered_subjects[0] if registered_subjects else raw


def _match_parent_task(
    mapped_subject: str,
    raw_subject: str,
    topic: str,
    chapter: str,
    field: str,
    tasks: list[dict[str, Any]],
) -> tuple[int | None, float, str]:
    """Find the best existing parent task in study_plan.db for a grouped ronsho topic."""
    if not tasks:
        return None, 0.0, "既存タスクがありません"

    query_terms = [t for t in [topic, chapter, field] if str(t or "").strip()]
    norm_queries = [_norm(q) for q in query_terms if _norm(q)]

    best_id: int | None = None
    best_score = -1.0

    for t in tasks:
        t_subj = str(t.get("subject") or "")
        t_topic = str(t.get("topic") or "")
        norm_t = _norm(t_topic)

        score = 0.0
        # Subject match
        if t_subj == mapped_subject or t_subj == raw_subject:
            score += 0.38
        elif mapped_subject and t_subj[:2] == mapped_subject[:2]:
            score += 0.25
        else:
            score -= 0.20

        # Topic / chapter / field similarity
        best_text_sim = 0.0
        for nq in norm_queries:
            if not norm_t:
                continue
            if nq == norm_t:
                sim = 1.0
            elif nq in norm_t or norm_t in nq:
                sim = 0.85
            else:
                sim = difflib.SequenceMatcher(None, nq, norm_t).ratio()
            if sim > best_text_sim:
                best_text_sim = sim

        score += best_text_sim * 0.62

        if score > best_score:
            best_score = score
            best_id = int(t["id"])

    if best_id is None or best_score < 0.35:
        return best_id, max(0.0, best_score), "❓ 近い親タスクが見つかりませんでした（下のリストから選択してください）"
    if best_score >= 0.72:
        return best_id, best_score, "🎯 親タスクと高一致"
    return best_id, best_score, "🔍 候補タスク（念のため確認してください）"


def _build_ronsho_memo_line(session_date: str, group_records: list[dict[str, Any]]) -> str:
    """Create a concise one-line summary suitable for attaching to a parent task's memo."""
    mmdd = session_date[5:].replace("-", "/") if len(session_date) >= 10 else session_date
    failed = [r for r in group_records if not r.get("passed", False)]
    avg_score = round(sum(int(r.get("score", 0)) for r in group_records) / max(1, len(group_records)))

    if not failed:
        return f"【ronsho {mmdd}】全{len(group_records)}問合格（平均{avg_score}点）"

    snippets: list[str] = []
    for r in failed[:5]:
        qno = str(r.get("questionNo") or "").strip()
        if qno:
            label = f"No.{qno}" if not qno.lower().startswith("no") else qno
        else:
            qtxt = str(r.get("question") or "").strip().replace("\n", " ")
            label = (qtxt[:14] + "…") if len(qtxt) > 14 else (qtxt or "問")

        score = int(r.get("score", 0))
        missing = [str(k).strip() for k in (r.get("missingKeywords") or []) if str(k).strip()]
        traps = [str(t).strip() for t in (r.get("trapTags") or []) if str(t).strip()]

        detail = ""
        if missing:
            detail = "・".join(missing[:2]) + "抜け"
        elif traps:
            detail = traps[0]

        if detail:
            snippets.append(f"{label}({score}点:{detail})")
        else:
            snippets.append(f"{label}({score}点)")

    extra = f" ほか{len(failed) - 5}問" if len(failed) > 5 else ""
    return f"【ronsho {mmdd}】要注意: " + ", ".join(snippets) + extra


def merge_ronsho_memo(existing_memo: str, new_ronsho_line: str) -> str:
    """Merge a new 【ronsho ...】 line into a task's memo, replacing any previous 【ronsho ...】
    entry while preserving all other multi-line user notes cleanly.
    """
    existing = str(existing_memo or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    new_line = str(new_ronsho_line or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not new_line:
        return existing
    if not existing:
        return new_line

    kept_lines: list[str] = []
    for raw_line in existing.split("\n"):
        # Handle legacy single-line " / " joined memos cleanly without breaking user newlines
        if " / 【ronsho" in raw_line or (raw_line.strip().startswith("【ronsho") and " / " in raw_line):
            sub_parts = [p.strip() for p in re.split(r"\s+/\s+|\s*／\s*|\s*\|\s*", raw_line) if p.strip()]
            for sp in sub_parts:
                if not sp.startswith("【ronsho"):
                    kept_lines.append(sp)
        else:
            if not raw_line.strip().startswith("【ronsho"):
                kept_lines.append(raw_line.rstrip())

    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()

    kept_lines.append(new_line)
    return "\n".join(kept_lines)


def aggregate_session_by_topic(
    payload: dict[str, Any],
    tasks: list[dict[str, Any]],
    registered_subjects: list[str],
) -> list[dict[str, Any]]:
    """Aggregate fine-grained ronsho-app drill records into parent-task (subject x topic) groups."""
    raw_records = payload.get("records")
    if not isinstance(raw_records, list) or not raw_records:
        return []

    session_date = str(payload.get("sessionDate") or datetime.now().strftime("%Y-%m-%d"))[:10]
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for rec in raw_records:
        if not isinstance(rec, dict):
            continue
        raw_subj = str(rec.get("subject") or "").strip()
        topic = str(rec.get("topic") or "").strip()
        chapter = str(rec.get("chapter") or "").strip()
        field = str(rec.get("field") or "").strip()
        group_topic = topic or chapter or field or "論証演習"
        grouped.setdefault((raw_subj, group_topic), []).append(rec)

    summaries: list[dict[str, Any]] = []
    for (raw_subj, group_topic), recs in grouped.items():
        mapped_subj = map_ronsho_subject(raw_subj, registered_subjects)
        chapter = next((str(r.get("chapter") or "").strip() for r in recs if r.get("chapter")), "")
        field = next((str(r.get("field") or "").strip() for r in recs if r.get("field")), "")

        total = len(recs)
        passed = sum(1 for r in recs if r.get("passed"))
        failed = total - passed
        avg_score = round(sum(int(r.get("score", 0)) for r in recs) / max(1, total))

        if failed == 0:
            suggested_fb = "Easy" if avg_score >= 90 else "Good"
        else:
            suggested_fb = "Again" if avg_score < 50 else "Hard"

        memo_line = _build_ronsho_memo_line(session_date, recs)
        matched_id, match_score, match_note = _match_parent_task(
            mapped_subj, raw_subj, group_topic, chapter, field, tasks
        )

        summaries.append(
            {
                "raw_subject": raw_subj,
                "mapped_subject": mapped_subj,
                "topic": group_topic,
                "chapter": chapter,
                "field": field,
                "session_date": session_date,
                "total_count": total,
                "passed_count": passed,
                "failed_count": failed,
                "avg_score": avg_score,
                "records": recs,
                "suggested_memo": memo_line,
                "suggested_feedback": suggested_fb,
                "matched_task_id": matched_id,
                "match_score": match_score,
                "match_note": match_note,
            }
        )

    # Show groups with failed items first
    summaries.sort(key=lambda g: (0 if g["failed_count"] > 0 else 1, g["avg_score"]))
    return summaries
