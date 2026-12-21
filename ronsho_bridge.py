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


def list_archived_entries(sqlite_path: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
    """Return recently processed/archived ronsho sessions so users can inspect or re-apply them."""
    entries: list[dict[str, Any]] = []

    if db.is_postgres():
        try:
            conn = db.get_connection(sqlite_path=sqlite_path)
            c = conn.cursor()
            c.execute(
                "SELECT id, file_name, session_date, payload_json FROM ronsho_inbox "
                "WHERE status = 'archived' ORDER BY id DESC LIMIT ?",
                (int(limit),),
            )
            for row in c.fetchall():
                rid, fname, sdate, raw_json = row[0], row[1], row[2], row[3]
                payload = raw_json if isinstance(raw_json, dict) else json.loads(str(raw_json))
                entries.append(
                    {
                        "source": "db_archived",
                        "key": f"db_arch_{rid}",
                        "db_id": int(rid),
                        "name": str(fname or f"cloud_session_{rid}.json"),
                        "session_date": str(sdate or payload.get("sessionDate", "")),
                        "payload": payload,
                    }
                )
            conn.close()
        except Exception:
            pass

    if PROCESSED_DIR.exists():
        for p in sorted(PROCESSED_DIR.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:limit]:
            try:
                payload = load_session_file(p)
            except Exception:
                continue
            entries.append(
                {
                    "source": "file_archived",
                    "key": f"file_arch_{p.stem}",
                    "path": p,
                    "name": p.name,
                    "session_date": str(payload.get("sessionDate", "")),
                    "payload": payload,
                }
            )
    return entries[:limit]


def build_link_key(mapped_subject: str, chapter: str, field: str, topic: str) -> str:
    """Build a stable key for remembering which parent task a ronsho chapter/topic maps to."""
    subj = str(mapped_subject or "").strip()
    unit = str(chapter or "").strip() or str(field or "").strip() or str(topic or "").strip()
    return f"{subj}::{unit}" if unit else subj


def load_saved_parent_links(settings_map: dict[str, str] | None) -> dict[str, int]:
    """Parse saved ronsho_parent_links JSON from settings dict."""
    if not settings_map:
        return {}
    raw = settings_map.get("ronsho_parent_links", "")
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            return {}
        out: dict[str, int] = {}
        for k, v in parsed.items():
            try:
                out[str(k)] = int(v)
            except (TypeError, ValueError):
                continue
        return out
    except Exception:
        return {}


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


def _extract_chapter_numbers(text: str) -> list[int]:
    """Extract chapter/section numbers from topic/chapter strings such as:
    '1.監査総論', '1-6.適用される...', '論証2章', '論証集15.連結...', '論文集1〜2章'.
    """
    s = str(text or "").strip()
    if not s:
        return []
    # Normalize full-width digits
    s = s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))

    # Range like '1〜2章' or '3~4章' or '1-2章'
    m_range = re.search(r"(\d+)\s*[〜～~\-]\s*(\d+)\s*章", s)
    if m_range:
        lo, hi = int(m_range.group(1)), int(m_range.group(2))
        if 0 < lo <= hi and (hi - lo) <= 10:
            return list(range(lo, hi + 1))

    # Explicit '第N章' or 'N章'
    m_ch = re.search(r"第?(\d+)\s*章", s)
    if m_ch:
        return [int(m_ch.group(1))]

    # '論証集15.' or '論証15.'
    m_ron = re.search(r"論証集?\s*(\d+)", s)
    if m_ron:
        return [int(m_ron.group(1))]

    # Leading number like '1.監査総論' or '2-3.監査人の...'
    m_lead = re.match(r"^\s*(\d+)(?:[\.\-・\s]|$)", s)
    if m_lead:
        return [int(m_lead.group(1))]

    return []


def _match_parent_task(
    mapped_subject: str,
    raw_subject: str,
    topic: str,
    chapter: str,
    field: str,
    tasks: list[dict[str, Any]],
) -> tuple[int | None, float, str]:
    """Find the best existing parent task in study_plan.db for a ronsho record/group."""
    if not tasks:
        return None, 0.0, "既存タスクがありません"

    query_terms = [t for t in [chapter, field, topic] if str(t or "").strip()]
    norm_queries = [_norm(q) for q in query_terms if _norm(q)]

    # Extract chapter number from chapter/field first, then topic
    q_ch_nums: list[int] = []
    for src in (chapter, field, topic):
        nums = _extract_chapter_numbers(src)
        if nums:
            q_ch_nums = nums
            break

    best_id: int | None = None
    best_score = -1.0

    for t in tasks:
        t_subj = str(t.get("subject") or "")
        t_topic = str(t.get("topic") or "")
        norm_t = _norm(t_topic)

        score = 0.0
        # Subject match
        if t_subj == mapped_subject or t_subj == raw_subject:
            score += 0.40
        elif mapped_subject and t_subj[:2] == mapped_subject[:2]:
            score += 0.25
        else:
            score -= 0.30

        # Prefer 論証 / 理論 parent tasks over Output問題 / 計算答練
        if "論証" in t_topic or "論文集" in t_topic:
            score += 0.08
        elif "output" in t_topic.lower() or "答練" in t_topic:
            score -= 0.12

        # Chapter number alignment (e.g. '1.監査総論' -> '論証1章', NOT '論証2章')
        t_ch_nums = _extract_chapter_numbers(t_topic)
        if q_ch_nums and t_ch_nums:
            if any(n in t_ch_nums for n in q_ch_nums):
                score += 0.35
            else:
                score -= 0.25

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

        score += best_text_sim * 0.40

        if score > best_score:
            best_score = score
            best_id = int(t["id"])

    if best_id is None or best_score < 0.35:
        return best_id, max(0.0, best_score), "❓ 近い親タスクが見つかりませんでした（下のリストから選択してください）"
    if best_score >= 0.75:
        return best_id, best_score, "🎯 親タスクと高一致"
    return best_id, best_score, "🔍 候補タスク（念のため確認してください）"


def _build_ronsho_memo_line(session_date: str, group_records: list[dict[str, Any]]) -> str:
    """Create a clean multi-line summary block suitable for attaching to a parent task's memo."""
    mmdd = session_date[5:].replace("-", "/") if len(session_date) >= 10 else session_date
    failed = [r for r in group_records if not r.get("passed", False)]
    avg_score = round(sum(int(r.get("score", 0)) for r in group_records) / max(1, len(group_records)))

    if not failed:
        return f"【ronsho {mmdd}】全{len(group_records)}問合格（平均{avg_score}点）"

    header = f"【ronsho {mmdd}】全{len(group_records)}問中 要復習{len(failed)}問（平均{avg_score}点）"
    bullet_lines: list[str] = []
    for r in failed[:8]:
        qno = str(r.get("questionNo") or "").strip()
        topic = str(r.get("topic") or "").strip()
        if qno:
            label = f"No.{qno}" if not qno.lower().startswith("no") else qno
            if topic and topic != label:
                label = f"{label} {topic[:16]}"
        elif topic:
            label = topic[:20] + ("…" if len(topic) > 20 else "")
        else:
            qtxt = str(r.get("question") or "").strip().replace("\n", " ")
            label = (qtxt[:18] + "…") if len(qtxt) > 18 else (qtxt or "問")

        score = int(r.get("score", 0))
        missing = [str(k).strip() for k in (r.get("missingKeywords") or []) if str(k).strip()]
        traps = [str(t).strip() for t in (r.get("trapTags") or []) if str(t).strip()]

        detail = ""
        if missing:
            detail = "・".join(missing[:2]) + "抜け"
        elif traps:
            detail = traps[0]

        if detail:
            bullet_lines.append(f"・{label} ({score}点: {detail})")
        else:
            bullet_lines.append(f"・{label} ({score}点)")

    if len(failed) > 8:
        bullet_lines.append(f"・ほか要復習 {len(failed) - 8}問")

    return "\n".join([header] + bullet_lines)


def merge_ronsho_memo(existing_memo: str, new_ronsho_line: str) -> str:
    """Merge a new 【ronsho ...】 block into a task's memo, replacing any previous 【ronsho ...】
    block (including its bullet lines) while preserving all other multi-line user notes cleanly.
    """
    existing = str(existing_memo or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    new_block = str(new_ronsho_line or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not new_block:
        return existing
    if not existing:
        return new_block

    kept_lines: list[str] = []
    in_ronsho_block = False

    for raw_line in existing.split("\n"):
        stripped = raw_line.strip()
        if " / 【ronsho" in raw_line or (stripped.startswith("【ronsho") and " / " in raw_line):
            sub_parts = [p.strip() for p in re.split(r"\s+/\s+|\s*／\s*|\s*\|\s*", raw_line) if p.strip()]
            for sp in sub_parts:
                if not sp.startswith("【ronsho"):
                    kept_lines.append(sp)
            in_ronsho_block = False
            continue

        if stripped.startswith("【ronsho"):
            in_ronsho_block = True
            continue

        if in_ronsho_block:
            if stripped.startswith("・"):
                continue
            in_ronsho_block = False

        kept_lines.append(raw_line.rstrip())

    while kept_lines and not kept_lines[-1].strip():
        kept_lines.pop()

    kept_lines.append(new_block)
    return "\n".join(kept_lines)


def aggregate_session_by_topic(
    payload: dict[str, Any],
    tasks: list[dict[str, Any]],
    registered_subjects: list[str],
    saved_links: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate fine-grained ronsho-app drill records into parent-task units (1 parent task = 1 card)
    so 10 questions inside the same chapter never create 10 duplicate history entries.
    Uses user-learned saved_links first, then chapter/text matching.
    """
    raw_records = payload.get("records")
    if not isinstance(raw_records, list) or not raw_records:
        return []

    session_date = str(payload.get("sessionDate") or datetime.now().strftime("%Y-%m-%d"))[:10]
    tasks_by_id = {int(t["id"]): t for t in tasks if t.get("id") is not None}
    links = saved_links or {}

    grouped: dict[tuple[str, ...], dict[str, Any]] = {}

    for rec in raw_records:
        if not isinstance(rec, dict):
            continue
        raw_subj = str(rec.get("subject") or "").strip()
        mapped_subj = map_ronsho_subject(raw_subj, registered_subjects)
        topic = str(rec.get("topic") or "").strip()
        chapter = str(rec.get("chapter") or "").strip()
        field = str(rec.get("field") or "").strip()
        lkey = build_link_key(mapped_subj, chapter, field, topic)

        # 1) Check user-learned explicit link first (100% deterministic!)
        learned_tid = links.get(lkey)
        if learned_tid is not None and int(learned_tid) in tasks_by_id:
            matched_id = int(learned_tid)
            match_score = 1.0
            match_note = "📌 記憶済みの紐づけ"
        else:
            matched_id, match_score, match_note = _match_parent_task(
                mapped_subj, raw_subj, topic, chapter, field, tasks
            )

        # Group by matched parent task when confidently matched so each parent task appears ONCE!
        if matched_id is not None and match_score >= 0.45 and matched_id in tasks_by_id:
            parent_task = tasks_by_id[matched_id]
            gkey = ("task", str(matched_id))
            display_topic = str(parent_task.get("topic") or chapter or topic or "論証演習")
            display_subj = str(parent_task.get("subject") or mapped_subj)
        else:
            fallback_name = chapter or field or topic or "論証演習"
            gkey = ("fallback", mapped_subj, fallback_name)
            display_topic = fallback_name
            display_subj = mapped_subj

        if gkey not in grouped:
            grouped[gkey] = {
                "raw_subject": raw_subj,
                "mapped_subject": display_subj,
                "topic": display_topic,
                "chapter": chapter,
                "field": field,
                "matched_task_id": matched_id,
                "match_score": match_score,
                "match_note": match_note,
                "link_keys": [lkey] if lkey else [],
                "records": [],
            }
        else:
            if lkey and lkey not in grouped[gkey]["link_keys"]:
                grouped[gkey]["link_keys"].append(lkey)
            # Keep highest confidence note if multiple records merged into same group
            if match_score > grouped[gkey]["match_score"]:
                grouped[gkey]["match_score"] = match_score
                grouped[gkey]["match_note"] = match_note

        grouped[gkey]["records"].append(rec)

    summaries: list[dict[str, Any]] = []
    for entry in grouped.values():
        recs = entry["records"]
        total = len(recs)
        passed = sum(1 for r in recs if r.get("passed"))
        failed = total - passed
        avg_score = round(sum(int(r.get("score", 0)) for r in recs) / max(1, total))

        if failed == 0:
            suggested_fb = "Easy" if avg_score >= 90 else "Good"
        else:
            suggested_fb = "Again" if avg_score < 50 else "Hard"

        memo_line = _build_ronsho_memo_line(session_date, recs)
        sub_topics = list(dict.fromkeys(str(r.get("topic") or "").strip() for r in recs if str(r.get("topic") or "").strip()))

        summaries.append(
            {
                "raw_subject": entry["raw_subject"],
                "mapped_subject": entry["mapped_subject"],
                "topic": entry["topic"],
                "sub_topics": sub_topics,
                "chapter": entry["chapter"],
                "field": entry["field"],
                "session_date": session_date,
                "total_count": total,
                "passed_count": passed,
                "failed_count": failed,
                "avg_score": avg_score,
                "records": recs,
                "suggested_memo": memo_line,
                "suggested_feedback": suggested_fb,
                "matched_task_id": entry["matched_task_id"],
                "match_score": entry["match_score"],
                "match_note": entry["match_note"],
                "link_keys": entry["link_keys"],
            }
        )

    # Show groups with failed items first
    summaries.sort(key=lambda g: (0 if g["failed_count"] > 0 else 1, g["avg_score"]))
    return summaries
