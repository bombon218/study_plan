import streamlit as st
import sqlite3
import pandas as pd
import altair as alt
from datetime import datetime, timedelta
from pathlib import Path
import plotly.express as px
from streamlit_calendar import calendar
import hashlib
import hmac
import html
import io
import json
import db_adapter as db
import voice_assistant as va
import ronsho_bridge as rb

# python -m streamlit run app.py
DB_PATH = str(Path(__file__).resolve().parent / 'study_plan.db')
BACKUP_DIR = Path(__file__).resolve().parent / 'backups'

IMPORTANCE_LEVELS = ["A", "B", "C"]
IMPORTANCE_BADGES = {"A": "🔴 A", "B": "🟡 B", "C": "⚪ C"}
IMPORTANCE_RANK = {"A": 0, "B": 1, "C": 2}

# --- データベースの初期化 ---
def init_db():
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    
    c.execute('''
        CREATE TABLE IF NOT EXISTS tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            subject TEXT,
            topic TEXT,
            next_review DATE,
            interval INTEGER,
            ease_factor REAL,
            is_review INTEGER DEFAULT 0 
        )
    ''')
    c.execute("PRAGMA table_info(tasks)")
    columns = [info[1] for info in c.fetchall()]
    if 'is_review' not in columns:
        c.execute("ALTER TABLE tasks ADD COLUMN is_review INTEGER DEFAULT 0")
    if 'memo' not in columns:
        c.execute("ALTER TABLE tasks ADD COLUMN memo TEXT DEFAULT ''")
    if 'importance' not in columns:
        c.execute("ALTER TABLE tasks ADD COLUMN importance TEXT DEFAULT 'B'")

    c.execute('''
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT
        )
    ''')
    
    c.execute('''
        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id INTEGER,
            subject TEXT,
            reviewed_date DATE,
            feedback TEXT
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS subjects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            color TEXT DEFAULT '#3498db',
            sort_order INTEGER DEFAULT 0
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS ronsho_inbox (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            file_name TEXT,
            session_date TEXT,
            payload_json TEXT NOT NULL,
            status TEXT DEFAULT 'pending',
            created_at TEXT DEFAULT ''
        )
    ''')

    c.execute("SELECT count(*) FROM subjects")
    if c.fetchone()[0] == 0:
        c.execute("SELECT DISTINCT subject FROM tasks WHERE subject IS NOT NULL AND TRIM(subject) != '' ORDER BY id ASC")
        existing_task_subjects = [row[0] for row in c.fetchall()]
        initial_subjects = list(dict.fromkeys(existing_task_subjects + va.DEFAULT_SUBJECTS))
        for idx, subj_name in enumerate(initial_subjects):
            c.execute(
                "INSERT OR IGNORE INTO subjects (name, color, sort_order) VALUES (?, ?, ?)",
                (subj_name, _default_color_for_subject(subj_name, idx), idx)
            )
    
    c.execute("SELECT count(*) FROM history")
    if c.fetchone()[0] == 0:
        today_str = datetime.now().strftime('%Y-%m-%d')
        c.execute("INSERT INTO history (task_id, subject, reviewed_date, feedback) SELECT id, subject, ?, 'Initial' FROM tasks WHERE is_review = 1", (today_str,))
        
    conn.commit()
    conn.close()

@st.cache_resource(show_spinner=False)
def ensure_db_initialized(db_path, is_pg):
    """Run schema initialization once per server process to avoid repeated remote DB round-trips."""
    init_db()
    return True

@st.cache_data(ttl=120, show_spinner=False)
def _load_db_snapshot(db_path, is_pg):
    """Fetch all core tables in a single DB connection and cache briefly to eliminate tab-switch latency."""
    conn = db.get_connection(db_path)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute(
        "SELECT id, subject, topic, next_review, interval, ease_factor, is_review, "
        "COALESCE(memo, '') AS memo, COALESCE(NULLIF(importance, ''), 'B') AS importance "
        "FROM tasks ORDER BY next_review ASC, id ASC"
    )
    tasks = []
    for r in c.fetchall():
        d = dict(r)
        if d.get("next_review") is not None:
            d["next_review"] = str(d["next_review"])[:10]
        tasks.append(d)

    c.execute("SELECT id, task_id, subject, reviewed_date, feedback FROM history ORDER BY reviewed_date ASC, id ASC")
    history = []
    for r in c.fetchall():
        d = dict(r)
        if d.get("reviewed_date") is not None:
            d["reviewed_date"] = str(d["reviewed_date"])[:10]
        history.append(d)

    c.execute("SELECT id, name, color, sort_order FROM subjects ORDER BY sort_order ASC, id ASC")
    subjects = [dict(r) for r in c.fetchall()]

    c.execute("SELECT key, value FROM settings")
    settings = {str(r[0]): ("" if r[1] is None else str(r[1])) for r in c.fetchall()}
    conn.close()

    return {
        "tasks": tasks,
        "history": history,
        "subjects": subjects,
        "settings": settings,
    }

@st.cache_data(ttl=30, show_spinner=False)
def _load_pending_ronsho_cached(db_path, is_pg):
    return rb.list_pending_entries(db_path)

@st.cache_data(ttl=60, show_spinner=False)
def _load_archived_ronsho_cached(db_path, is_pg):
    return rb.list_archived_entries(db_path, limit=10)

def get_db_snapshot():
    return _load_db_snapshot(DB_PATH, db.is_postgres())

def get_pending_ronsho_entries():
    return _load_pending_ronsho_cached(DB_PATH, db.is_postgres())

def get_archived_ronsho_entries():
    return _load_archived_ronsho_cached(DB_PATH, db.is_postgres())

def get_saved_ronsho_links():
    return rb.load_saved_parent_links(get_db_snapshot()["settings"])

def save_ronsho_links(links_dict):
    clean = {}
    for k, v in (links_dict or {}).items():
        ks = str(k or "").strip()
        if not ks:
            continue
        try:
            clean[ks] = int(v)
        except (TypeError, ValueError):
            continue
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute(
        "REPLACE INTO settings (key, value) VALUES ('ronsho_parent_links', ?)",
        (json.dumps(clean, ensure_ascii=False),),
    )
    conn.commit()
    conn.close()
    invalidate_app_cache()

def invalidate_app_cache():
    _load_db_snapshot.clear()
    _load_pending_ronsho_cached.clear()
    _load_archived_ronsho_cached.clear()

SUBJECT_COLOR_PALETTE = [
    "#3498db", "#1abc9c", "#e84393", "#00b894",
    "#6c5ce7", "#0984e3", "#d63031", "#00cec9",
]

def _default_color_for_subject(name, fallback_idx=0):
    s = str(name or "")
    if "財務" in s: return "#e74c3c"
    if "管理" in s: return "#2ecc71"
    if "監査" in s: return "#f1c40f"
    if "企業" in s: return "#9b59b6"
    if "租税" in s: return "#e67e22"
    if "経営" in s: return "#34495e"
    if s == "その他": return "#95a5a6"
    return SUBJECT_COLOR_PALETTE[fallback_idx % len(SUBJECT_COLOR_PALETTE)]

def get_subjects_records():
    return [dict(r) for r in get_db_snapshot()["subjects"]]

def get_subject_color_map():
    return {r["name"]: r["color"] for r in get_db_snapshot()["subjects"]}

def ensure_subjects_registered(subject_names):
    if not subject_names:
        return
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT COALESCE(MAX(sort_order), -1) FROM subjects")
    next_order = int(c.fetchone()[0]) + 1
    added_any = False
    for name in subject_names:
        clean = str(name or "").strip()
        if not clean:
            continue
        c.execute("SELECT id FROM subjects WHERE name = ?", (clean,))
        if c.fetchone() is None:
            c.execute(
                "INSERT INTO subjects (name, color, sort_order) VALUES (?, ?, ?)",
                (clean, _default_color_for_subject(clean, next_order), next_order)
            )
            next_order += 1
            added_any = True
    conn.commit()
    conn.close()
    if added_any:
        invalidate_app_cache()

def add_subject(name, color):
    clean = str(name or "").strip()
    if not clean:
        return False, "科目名を入力してください。"
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    try:
        c.execute("SELECT COALESCE(MAX(sort_order), -1) FROM subjects")
        next_order = int(c.fetchone()[0]) + 1
        c.execute(
            "INSERT INTO subjects (name, color, sort_order) VALUES (?, ?, ?)",
            (clean, str(color or "#3498db"), next_order)
        )
        conn.commit()
        invalidate_app_cache()
        return True, f"科目「{clean}」を追加しました。"
    except Exception:
        return False, f"科目「{clean}」はすでに登録されています。"
    finally:
        conn.close()

def update_subject(subject_id, new_name, new_color):
    clean = str(new_name or "").strip()
    if not clean:
        return False, "科目名を入力してください。"
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    try:
        c.execute("SELECT name FROM subjects WHERE id = ?", (int(subject_id),))
        row = c.fetchone()
        if not row:
            return False, "対象の科目が見つかりませんでした。"
        old_name = row[0]
        c.execute(
            "UPDATE subjects SET name = ?, color = ? WHERE id = ?",
            (clean, str(new_color or "#3498db"), int(subject_id))
        )
        if old_name != clean:
            c.execute("UPDATE tasks SET subject = ? WHERE subject = ?", (clean, old_name))
            c.execute("UPDATE history SET subject = ? WHERE subject = ?", (clean, old_name))
        conn.commit()
        invalidate_app_cache()
        return True, f"科目「{clean}」を更新しました。"
    except Exception:
        return False, f"科目「{clean}」はすでに存在します。"
    finally:
        conn.close()

def delete_subject(subject_id):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT name FROM subjects WHERE id = ?", (int(subject_id),))
    row = c.fetchone()
    if not row:
        conn.close()
        return False, "対象の科目が見つかりませんでした。"
    name = row[0]
    c.execute("DELETE FROM subjects WHERE id = ?", (int(subject_id),))
    conn.commit()
    conn.close()
    invalidate_app_cache()
    return True, f"科目「{name}」を一覧から削除しました（既存のタスク・履歴データはそのまま残ります）。"

# --- 日別上限（キャパシティ）＆自動負荷平準化 ---
def get_daily_cap_settings():
    rows = get_db_snapshot()["settings"]
    enabled = rows.get('daily_cap_enabled', '0') == '1'
    try:
        cap = max(1, int(rows.get('daily_cap', '10')))
    except (ValueError, TypeError):
        cap = 10
    return enabled, cap

def save_daily_cap_settings(enabled, cap):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute("REPLACE INTO settings (key, value) VALUES ('daily_cap_enabled', ?)", ('1' if enabled else '0',))
    c.execute("REPLACE INTO settings (key, value) VALUES ('daily_cap', ?)", (str(max(1, int(cap))),))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def _find_balanced_date(conn, ideal_date, min_date, daily_cap, exclude_task_id=None):
    """Find the closest date to ideal_date (>= min_date) that has fewer than daily_cap tasks."""
    c = conn.cursor()
    if daily_cap <= 0:
        return ideal_date

    candidate_offsets = [0, 1]
    if (ideal_date - timedelta(days=1)) >= min_date:
        candidate_offsets.append(-1)
    candidate_offsets.extend(range(2, 15))

    best_date = ideal_date
    best_count = None
    for off in candidate_offsets:
        cand = ideal_date + timedelta(days=off)
        if cand < min_date:
            continue
        cand_str = cand.strftime('%Y-%m-%d')
        if exclude_task_id is not None:
            c.execute("SELECT COUNT(*) FROM tasks WHERE next_review = ? AND id != ?", (cand_str, int(exclude_task_id)))
        else:
            c.execute("SELECT COUNT(*) FROM tasks WHERE next_review = ?", (cand_str,))
        cnt = int(c.fetchone()[0])
        if cnt < daily_cap:
            return cand
        if best_count is None or cnt < best_count:
            best_count = cnt
            best_date = cand
    return best_date

def get_overloaded_days(daily_cap, lookahead_days=14):
    if daily_cap <= 0:
        return []
    today = datetime.now().date()
    start_s = today.strftime('%Y-%m-%d')
    end_s = (today + timedelta(days=lookahead_days)).strftime('%Y-%m-%d')
    counts = {}
    for t in get_db_snapshot()["tasks"]:
        d_str = str(t.get("next_review") or "")[:10]
        if start_s <= d_str <= end_s:
            counts[d_str] = counts.get(d_str, 0) + 1
    return sorted(((d, cnt) for d, cnt in counts.items() if cnt > int(daily_cap)), key=lambda x: x[0])

def level_overloaded_days(daily_cap, lookahead_days=30):
    """Smooth out days exceeding daily_cap by shifting lower-priority overflow tasks to later days with spare capacity."""
    if daily_cap <= 0:
        return 0
    today = datetime.now().date()
    end_d = today + timedelta(days=lookahead_days)
    conn = db.get_connection(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    c.execute(
        "SELECT id, next_review, is_review, interval, ease_factor FROM tasks WHERE next_review >= ? ORDER BY next_review ASC",
        (today.strftime('%Y-%m-%d'),)
    )
    rows = [dict(r) for r in c.fetchall()]

    day_counts = {}
    day_tasks = {}
    for r in rows:
        d_str = str(r['next_review'])[:10]
        day_counts[d_str] = day_counts.get(d_str, 0) + 1
        day_tasks.setdefault(d_str, []).append(r)

    moved = 0
    cur = today
    while cur <= end_d:
        cur_str = cur.strftime('%Y-%m-%d')
        tasks_on_day = day_tasks.get(cur_str, [])
        if len(tasks_on_day) > daily_cap:
            tasks_on_day.sort(
                key=lambda t: (
                    0 if int(t.get('is_review') or 0) == 1 else 1,
                    int(t.get('interval') or 1),
                    float(t.get('ease_factor') or 2.5),
                )
            )
            overflow = tasks_on_day[daily_cap:]
            day_tasks[cur_str] = tasks_on_day[:daily_cap]
            day_counts[cur_str] = daily_cap

            for task in overflow:
                target = cur + timedelta(days=1)
                for _ in range(60):
                    t_str = target.strftime('%Y-%m-%d')
                    if day_counts.get(t_str, 0) < daily_cap:
                        c.execute("UPDATE tasks SET next_review = ? WHERE id = ?", (t_str, int(task['id'])))
                        day_counts[t_str] = day_counts.get(t_str, 0) + 1
                        day_tasks.setdefault(t_str, []).append(task)
                        moved += 1
                        break
                    target += timedelta(days=1)
        cur += timedelta(days=1)

    conn.commit()
    conn.close()
    if moved > 0:
        invalidate_app_cache()
    return moved

# --- 自動バックアップ＆復元ヘルパー ---
def create_auto_backup(force=False, prefix="study_plan"):
    if db.is_postgres():
        return None
    db_file = Path(DB_PATH)
    if not db_file.exists() or db_file.stat().st_size == 0:
        return None
    try:
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        if force:
            stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
            target = BACKUP_DIR / f"{prefix}_{stamp}.db"
        else:
            stamp = datetime.now().strftime('%Y%m%d')
            target = BACKUP_DIR / f"{prefix}_{stamp}.db"
            if target.exists():
                return target

        src_conn = db.get_connection(DB_PATH)
        dst_conn = sqlite3.connect(str(target))
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.close()
        src_conn.close()

        max_keep = 5 if prefix == "pre_restore" else 10
        backups = sorted(BACKUP_DIR.glob(f"{prefix}_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in backups[max_keep:]:
            try:
                old.unlink()
            except OSError:
                pass
        return target
    except Exception:
        return None

def list_auto_backups():
    if not BACKUP_DIR.exists():
        return []
    return sorted(BACKUP_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime, reverse=True)

def restore_from_auto_backup(backup_path):
    if db.is_postgres():
        return False, "クラウドDB（Supabase）利用時はExcelバックアップ復元をお使いください。"
    bp = Path(backup_path)
    if not bp.exists():
        return False, "選択したバックアップファイルが見つかりませんでした。"
    try:
        create_auto_backup(force=True, prefix="pre_restore")
        src_conn = sqlite3.connect(str(bp))
        dst_conn = db.get_connection(DB_PATH)
        with dst_conn:
            src_conn.backup(dst_conn)
        dst_conn.close()
        src_conn.close()
        init_db()
        invalidate_app_cache()
        return True, f"「{bp.name}」からデータベースを復元しました。"
    except Exception as e:
        return False, f"自動バックアップからの復元に失敗しました: {e}"

def compute_study_streaks(history_dates, today=None):
    """Return (current_streak, longest_streak) from a collection of reviewed dates."""
    if not history_dates:
        return 0, 0
    today = today or datetime.now().date()
    unique_dates = sorted(set(history_dates))

    longest = 1
    run = 1
    for i in range(1, len(unique_dates)):
        if (unique_dates[i] - unique_dates[i - 1]).days == 1:
            run += 1
            if run > longest:
                longest = run
        else:
            run = 1

    date_set = set(unique_dates)
    anchor = today if today in date_set else (today - timedelta(days=1) if (today - timedelta(days=1)) in date_set else None)
    current = 0
    if anchor is not None:
        d = anchor
        while d in date_set:
            current += 1
            d -= timedelta(days=1)
    return current, longest

# --- 試験日逆算キャップ・重要度・沼タスク検知・弱点ノート出力 ---
def get_exam_date():
    val = get_db_snapshot()["settings"].get('exam_date', '')
    if val:
        try:
            return datetime.strptime(str(val)[:10], '%Y-%m-%d').date()
        except ValueError:
            return None
    return None

def save_exam_date(new_exam_date):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    if new_exam_date is None:
        c.execute("DELETE FROM settings WHERE key = 'exam_date'")
    else:
        c.execute("REPLACE INTO settings (key, value) VALUES ('exam_date', ?)", (new_exam_date.strftime('%Y-%m-%d'),))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def get_exam_cap_settings():
    rows = get_db_snapshot()["settings"]
    enabled = rows.get('exam_cap_enabled', '1') == '1'
    try:
        buffer_days = max(0, min(30, int(rows.get('exam_cap_buffer', '3'))))
    except (ValueError, TypeError):
        buffer_days = 3
    return enabled, buffer_days

def save_exam_cap_settings(enabled, buffer_days):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute("REPLACE INTO settings (key, value) VALUES ('exam_cap_enabled', ?)", ('1' if enabled else '0',))
    c.execute("REPLACE INTO settings (key, value) VALUES ('exam_cap_buffer', ?)", (str(max(0, min(30, int(buffer_days)))),))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def _apply_exam_interval_cap(reviewed_date, new_interval, importance="B"):
    """Cap next review interval so tasks always return before exam_date (tighter as exam approaches)."""
    cap_on, buffer_days = get_exam_cap_settings()
    ex_date = get_exam_date()
    if not cap_on or not ex_date:
        return new_interval, None

    days_left = (ex_date - reviewed_date).days
    if days_left <= 0:
        return new_interval, None

    cutoff_days = max(1, days_left - buffer_days) if days_left > buffer_days else days_left
    imp = str(importance or "B").upper()
    if imp not in IMPORTANCE_LEVELS:
        imp = "B"

    if days_left <= 14:
        tier_cap = {"A": 5, "B": 7, "C": 10}[imp]
    elif days_left <= 30:
        tier_cap = {"A": 10, "B": 14, "C": 21}[imp]
    elif days_left <= 60:
        tier_cap = {"A": 14, "B": 21, "C": 30}[imp]
    else:
        tier_cap = cutoff_days

    effective_max = max(1, min(tier_cap, cutoff_days))
    capped = min(new_interval, effective_max)
    max_date_limit = reviewed_date + timedelta(days=cutoff_days)
    return capped, max_date_limit

def detect_leech_tasks(tasks, history_rows=None):
    """Detect leech (沼) tasks: repeated Again/Hard or sharply dropped ease_factor."""
    if history_rows is None:
        history_rows = get_db_snapshot()["history"]

    fb_emoji = {"Again": "😣", "Hard": "😐", "Good": "😊", "Easy": "🤩", "Initial": "📝"}
    hist_by_task = {}
    for h in history_rows:
        tid = h.get("task_id")
        if tid is None:
            continue
        hist_by_task.setdefault(int(tid), []).append(str(h.get("feedback") or ""))

    leeches = {}
    for t in tasks:
        tid = int(t["id"])
        fbs = [f for f in hist_by_task.get(tid, []) if f in ("Again", "Hard", "Good", "Easy")]
        again_cnt = fbs.count("Again")
        hard_cnt = fbs.count("Hard")
        ease = float(t.get("ease_factor") or 2.5)
        recent = fbs[-4:]
        recent_bad = sum(1 for f in recent if f in ("Again", "Hard"))
        last_two_again = len(fbs) >= 2 and fbs[-1] == "Again" and fbs[-2] == "Again"

        reasons = []
        if ease <= 1.7:
            reasons.append(f"定着度(Ease)が {ease:.2f} まで低下")
        if last_two_again:
            reasons.append("直近2回連続でAgain")
        elif len(recent) >= 3 and recent_bad >= 3:
            reasons.append(f"直近{len(recent)}回中 {recent_bad}回がAgain/Hard")
        if again_cnt >= 3 and not last_two_again:
            reasons.append(f"累計Againが {again_cnt}回")

        if reasons:
            trail = "→".join(fb_emoji.get(f, "•") for f in fbs[-5:]) if fbs else "履歴なし"
            leeches[tid] = {
                "task": t,
                "again_count": again_cnt,
                "hard_count": hard_cnt,
                "review_count": len(fbs),
                "recent_trail": trail,
                "reason": " / ".join(reasons),
            }
    return leeches

def reset_task_ease(task_id, new_ease=2.3, new_memo=None):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    if new_memo is not None:
        c.execute("UPDATE tasks SET ease_factor = ?, memo = ? WHERE id = ?", (float(new_ease), str(new_memo).strip(), int(task_id)))
    else:
        c.execute("UPDATE tasks SET ease_factor = ? WHERE id = ?", (float(new_ease), int(task_id)))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def format_memo_markdown(memo_text, prefix="📝 前回のメモ"):
    """Format multi-line memo text so line breaks render cleanly inside st.info / st.markdown."""
    clean = str(memo_text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not clean:
        return ""
    escaped_lines = [line.rstrip() for line in clean.split("\n")]
    if len(escaped_lines) == 1:
        return f"{prefix}: {escaped_lines[0]}" if prefix else escaped_lines[0]
    body = "  \n".join(escaped_lines)
    return f"**{prefix}**  \n{body}" if prefix else body

def build_final_note_markdown(tasks_subset, leech_map, exam_date=None):
    today_str = datetime.now().strftime('%Y-%m-%d')
    lines = ["# 📓 弱点ファイナルノート", ""]
    meta = f"作成日: {today_str} / 対象: {len(tasks_subset)} 件"
    if exam_date:
        days_left = (exam_date - datetime.now().date()).days
        meta += f" / 試験日: {exam_date.strftime('%Y-%m-%d')}（残り {days_left}日）"
    lines.append(meta)
    lines.append("")

    grouped = {}
    for t in tasks_subset:
        grouped.setdefault(str(t.get("subject") or "その他"), []).append(t)

    for subj, items in grouped.items():
        lines.append(f"## {subj}（{len(items)}件）")
        items.sort(key=lambda x: (IMPORTANCE_RANK.get(str(x.get("importance") or "B"), 1), float(x.get("ease_factor") or 2.5)))
        for t in items:
            tid = int(t["id"])
            imp = str(t.get("importance") or "B")
            leech_tag = " [🩸沼]" if tid in leech_map else ""
            memo = str(t.get("memo") or "").strip()
            lines.append(f"- [ ] **[{imp}]{leech_tag} {t['topic']}**（Ease: {float(t['ease_factor']):.2f}）")
            if memo:
                memo_lines = [ln.rstrip() for ln in memo.replace("\r\n", "\n").split("\n") if ln.strip()]
                if len(memo_lines) == 1:
                    lines.append(f"  - 📝 {memo_lines[0]}")
                elif memo_lines:
                    lines.append(f"  - 📝 {memo_lines[0]}")
                    for extra_ln in memo_lines[1:]:
                        lines.append(f"    {extra_ln}")
        lines.append("")
    return "\n".join(lines)

def build_final_note_html(tasks_subset, leech_map, subject_colors, exam_date=None):
    today_str = datetime.now().strftime('%Y-%m-%d')
    exam_badge = ""
    if exam_date:
        days_left = (exam_date - datetime.now().date()).days
        exam_badge = f" ｜ 試験日: {exam_date.strftime('%Y/%m/%d')}（残り {days_left}日）"

    grouped = {}
    for t in tasks_subset:
        grouped.setdefault(str(t.get("subject") or "その他"), []).append(t)

    sections_html = []
    for idx, (subj, items) in enumerate(grouped.items()):
        color = subject_colors.get(subj) or _default_color_for_subject(subj, idx)
        items.sort(key=lambda x: (IMPORTANCE_RANK.get(str(x.get("importance") or "B"), 1), float(x.get("ease_factor") or 2.5)))
        cards = []
        for t in items:
            tid = int(t["id"])
            imp = str(t.get("importance") or "B")
            imp_cls = f"imp-{imp.lower()}"
            leech_info = leech_map.get(tid)
            leech_html = (
                f'<span class="tag leech">🩸 沼 ({html.escape(leech_info["recent_trail"])})</span>'
                if leech_info
                else ""
            )
            memo = str(t.get("memo") or "").strip()
            memo_escaped = html.escape(memo).replace("\r\n", "\n").replace("\n", "<br>")
            memo_html = f'<div class="memo">📝 {memo_escaped}</div>' if memo else '<div class="memo empty">（メモ未記入）</div>'
            cards.append(
                f"""<div class="item">
                  <div class="item-head">
                    <span class="chk">☐</span>
                    <span class="tag {imp_cls}">{html.escape(imp)}</span>
                    {leech_html}
                    <span class="topic">{html.escape(str(t['topic']))}</span>
                    <span class="meta">Ease {float(t['ease_factor']):.2f} / 間隔 {int(t['interval'])}日</span>
                  </div>
                  {memo_html}
                </div>"""
            )
        sections_html.append(
            f"""<section class="subject-block">
              <h2 style="border-left: 5px solid {html.escape(color)};">{html.escape(subj)} <span class="cnt">({len(items)}件)</span></h2>
              {''.join(cards)}
            </section>"""
        )

    body_html = "".join(sections_html) if sections_html else "<p>該当する項目がありません。</p>"
    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>弱点ファイナルノート ({today_str})</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Yu Gothic UI", "Meiryo", system-ui, sans-serif; color: #1e293b; background: #f8fafc; margin: 0; padding: 24px; line-height: 1.55; }}
  .wrap {{ max-width: 860px; margin: 0 auto; background: #fff; padding: 28px 32px; border-radius: 12px; box-shadow: 0 2px 12px rgba(15,23,42,0.06); }}
  header {{ border-bottom: 2px solid #e2e8f0; padding-bottom: 12px; margin-bottom: 20px; display: flex; justify-content: space-between; align-items: baseline; flex-wrap: wrap; gap: 8px; }}
  h1 {{ margin: 0; font-size: 22px; }}
  .sub {{ font-size: 12px; color: #64748b; }}
  .print-btn {{ padding: 6px 14px; border: 1px solid #cbd5e1; border-radius: 8px; background: #fff; font-weight: 700; cursor: pointer; font-size: 12px; }}
  .subject-block {{ margin-bottom: 20px; page-break-inside: avoid; }}
  h2 {{ font-size: 16px; margin: 0 0 10px 0; padding: 4px 10px; background: #f1f5f9; border-radius: 0 6px 6px 0; }}
  h2 .cnt {{ font-size: 12px; color: #64748b; font-weight: 500; }}
  .item {{ border: 1px solid #e2e8f0; border-radius: 8px; padding: 9px 12px; margin-bottom: 8px; page-break-inside: avoid; }}
  .item-head {{ display: flex; align-items: center; flex-wrap: wrap; gap: 6px; }}
  .chk {{ font-size: 15px; color: #64748b; }}
  .topic {{ font-weight: 700; font-size: 14px; }}
  .meta {{ margin-left: auto; font-size: 11px; color: #64748b; }}
  .tag {{ font-size: 11px; font-weight: 700; padding: 1px 6px; border-radius: 4px; }}
  .imp-a {{ background: #fee2e2; color: #b91c1c; }}
  .imp-b {{ background: #fef3c7; color: #92400e; }}
  .imp-c {{ background: #e2e8f0; color: #475569; }}
  .tag.leech {{ background: #ffe4e6; color: #be123c; }}
  .memo {{ margin-top: 5px; padding-left: 22px; font-size: 13px; color: #0f172a; }}
  .memo.empty {{ color: #94a3b8; font-style: italic; }}
  @media print {{
    body {{ background: #fff; padding: 0; }}
    .wrap {{ box-shadow: none; padding: 0; max-width: 100%; }}
    .print-btn {{ display: none; }}
  }}
</style>
</head>
<body>
  <div class="wrap">
    <header>
      <div>
        <h1>📓 弱点ファイナルノート</h1>
        <div class="sub">作成日: {today_str} ｜ 対象: {len(tasks_subset)} 件{exam_badge}</div>
      </div>
      <button class="print-btn" onclick="window.print()">🖨️ 印刷 / PDF保存</button>
    </header>
    {body_html}
  </div>
</body>
</html>"""

# --- データ操作関数 ---
def update_task(task_id, feedback, current_interval, ease_factor, reviewed_date=None, memo=None):
    if feedback == 'Again':
        new_interval = 1
        new_ease = max(1.3, ease_factor - 0.2)
    elif feedback == 'Hard':
        new_interval = max(1, int(current_interval * 1.2))
        new_ease = max(1.3, ease_factor - 0.15)
    elif feedback == 'Good':
        new_interval = max(1, int(current_interval * ease_factor))
        new_ease = ease_factor
    elif feedback == 'Easy':
        new_interval = max(1, int(current_interval * ease_factor * 1.3))
        new_ease = ease_factor + 0.15

    if reviewed_date is None:
        reviewed_date = datetime.now().date()

    reviewed_date_str = reviewed_date.strftime('%Y-%m-%d')

    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT subject, COALESCE(NULLIF(importance, ''), 'B') FROM tasks WHERE id = ?", (int(task_id),))
    task_row = c.fetchone()
    task_importance = task_row[1] if task_row else "B"

    # 試験日逆算キャップを適用
    new_interval, max_date_limit = _apply_exam_interval_cap(reviewed_date, new_interval, task_importance)
    ideal_next = reviewed_date + timedelta(days=new_interval)

    cap_enabled, daily_cap = get_daily_cap_settings()
    if cap_enabled and daily_cap > 0:
        min_next = reviewed_date + timedelta(days=1)
        balanced_next = _find_balanced_date(conn, ideal_next, min_next, daily_cap, exclude_task_id=task_id)
        if max_date_limit is not None and balanced_next > max_date_limit:
            balanced_next = max_date_limit
        next_review = balanced_next.strftime('%Y-%m-%d')
    else:
        next_review = ideal_next.strftime('%Y-%m-%d')

    if memo is not None:
        c.execute('''
            UPDATE tasks 
            SET next_review = ?, interval = ?, ease_factor = ?, is_review = 1, memo = ?
            WHERE id = ?
        ''', (next_review, new_interval, new_ease, str(memo).strip(), int(task_id)))
    else:
        c.execute('''
            UPDATE tasks 
            SET next_review = ?, interval = ?, ease_factor = ?, is_review = 1
            WHERE id = ?
        ''', (next_review, new_interval, new_ease, int(task_id)))
    
    if task_row:
        subject = task_row[0]
        c.execute(
            "INSERT INTO history (task_id, subject, reviewed_date, feedback) VALUES (?, ?, ?, ?)",
            (int(task_id), subject, reviewed_date_str, feedback)
        )
                  
    conn.commit()
    conn.close()
    invalidate_app_cache()
    return next_review

def get_all_tasks_records():
    return [dict(t) for t in get_db_snapshot()["tasks"]]

def get_subject_options(tasks=None):
    registered = [r["name"] for r in get_subjects_records()]
    task_subjects = []
    if tasks is not None:
        task_subjects = [str(t['subject']) for t in tasks if t.get('subject')]
    merged = list(dict.fromkeys(registered + task_subjects))
    return merged if merged else ["その他"]

def add_single_task(subject, topic, next_review_str, is_review=0, memo="", importance="B"):
    imp = str(importance or "B").upper()
    if imp not in IMPORTANCE_LEVELS:
        imp = "B"
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute(
        'INSERT INTO tasks (subject, topic, next_review, interval, ease_factor, is_review, memo, importance) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
        (str(subject), str(topic).strip(), str(next_review_str), 1, 2.5, int(is_review), str(memo or "").strip(), imp)
    )
    new_id = c.lastrowid
    conn.commit()
    conn.close()
    invalidate_app_cache()
    return new_id

def add_and_review_task(subject, topic, feedback, reviewed_date=None, memo="", importance="B"):
    if reviewed_date is None:
        reviewed_date = datetime.now().date()
    new_id = add_single_task(subject, topic, reviewed_date.strftime('%Y-%m-%d'), is_review=1, memo=memo, importance=importance)
    next_review = update_task(new_id, feedback, 1, 2.5, reviewed_date, memo=memo if memo else None)
    return new_id, next_review

def update_history_date(history_id, new_date_str):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute('UPDATE history SET reviewed_date = ? WHERE id = ?', (str(new_date_str), int(history_id)))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def delete_history(history_id):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute('DELETE FROM history WHERE id = ?', (int(history_id),))
    conn.commit()
    conn.close()
    invalidate_app_cache()

# --- 完全バックアップ・復元関数 ---
def export_all_to_excel():
    snap = get_db_snapshot()
    df_tasks = pd.DataFrame(snap["tasks"])
    df_history = pd.DataFrame(snap["history"])
    df_settings = pd.DataFrame(
        [{"key": k, "value": v} for k, v in snap["settings"].items() if k != "ronsho_sync_secret"]
    )
    df_subjects = pd.DataFrame(snap["subjects"])

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df_tasks.to_excel(writer, sheet_name='tasks', index=False)
        df_history.to_excel(writer, sheet_name='history', index=False)
        df_settings.to_excel(writer, sheet_name='settings', index=False)
        df_subjects.to_excel(writer, sheet_name='subjects', index=False)
    
    return output.getvalue()

def _prepare_df_for_sqlite(df, valid_cols):
    cols = [col for col in df.columns if col in valid_cols]
    if not cols or df.empty:
        return cols, []
    sub = df[cols].copy()
    records = []
    for row in sub.itertuples(index=False, name=None):
        cleaned_row = []
        for val in row:
            if pd.isna(val):
                cleaned_row.append(None)
            elif isinstance(val, (pd.Timestamp, datetime)):
                cleaned_row.append(val.strftime('%Y-%m-%d'))
            else:
                cleaned_row.append(val)
        records.append(tuple(cleaned_row))
    return cols, records

def import_full_backup(uploaded_file):
    try:
        xl = pd.ExcelFile(uploaded_file)
        df_tasks = xl.parse('tasks')
        df_history = xl.parse('history')
        df_settings = xl.parse('settings')
        df_subjects = xl.parse('subjects') if 'subjects' in xl.sheet_names else None
    except Exception as e:
        return False, f"ファイルの読み込みに失敗しました。正しいバックアップファイルか確認してください: {e}"

    create_auto_backup(force=True, prefix="pre_restore")

    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    try:
        c.execute("DELETE FROM tasks")
        c.execute("DELETE FROM history")
        c.execute("DELETE FROM settings WHERE key != 'ronsho_sync_secret'")
        if df_subjects is not None:
            c.execute("DELETE FROM subjects")

        def _insert_table(table_name, df_table):
            if df_table is None or df_table.empty:
                return
            c.execute(f"PRAGMA table_info({table_name})")
            valid_cols = {info[1] for info in c.fetchall()}
            cols, rows = _prepare_df_for_sqlite(df_table, valid_cols)
            if not cols or not rows:
                return
            cols_sql = ",".join(cols)
            placeholders = ",".join(["?"] * len(cols))
            c.executemany(f"INSERT INTO {table_name} ({cols_sql}) VALUES ({placeholders})", rows)

        _insert_table("tasks", df_tasks)
        _insert_table("history", df_history)
        _insert_table("settings", df_settings)
        if df_subjects is not None:
            _insert_table("subjects", df_subjects)

        db.sync_sequences(conn, ("tasks", "history", "subjects"))

        conn.commit()
        conn.close()
        init_db()
        invalidate_app_cache()
        return True, "完全バックアップの復元が完了しました（直前の状態は自動バックアップに退避されています）。"
    except Exception as e:
        conn.rollback()
        conn.close()
        return False, f"復元中にエラーが発生しました: {e}"

def smart_reschedule(target_date, day_weights):
    """B案：復習タスク優先 ＋ 新規タスクは目標日＆曜日ウェイトで完全再計算"""
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    today = datetime.now().date()
    today_str = today.strftime('%Y-%m-%d')

    # 万が一すべてのウェイトが0になった場合のフェイルセーフ
    if sum(day_weights) == 0:
        day_weights = [1] * 7

    # 目標日と曜日ウェイトをsettingsテーブルに記憶させる
    c.execute("REPLACE INTO settings (key, value) VALUES ('target_date', ?)", (target_date.strftime('%Y-%m-%d'),))
    days_keys = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
    for k, w in zip(days_keys, day_weights):
        c.execute("REPLACE INTO settings (key, value) VALUES (?, ?)", (f'weight_{k}', str(w)))

    # 1. 遅延している「復習タスク」の処理（最優先で今日〜明後日に均等に散らす）
    c.execute(f"SELECT id FROM tasks WHERE is_review = 1 AND next_review < '{today_str}'")
    delayed_reviews = c.fetchall()
    for i, row in enumerate(delayed_reviews):
        offset = i % 3 
        new_date = (today + timedelta(days=offset)).strftime('%Y-%m-%d')
        c.execute("UPDATE tasks SET next_review = ? WHERE id = ?", (new_date, row[0]))

    # 2. まだ手をつけていない「新規タスク」の処理（曜日ウェイトを加味して再計算）
    c.execute("SELECT id FROM tasks WHERE is_review = 0 ORDER BY next_review ASC")
    new_tasks = c.fetchall()

    if new_tasks:
        if (target_date - today).days <= 0:
            target_date = today + timedelta(days=14)

        # 曜日ウェイトに基づく「スロット（割り当て枠）」を作成
        slots = []
        current_date = today
        while current_date <= target_date:
            weekday = current_date.weekday()
            weight = day_weights[weekday]
            slots.extend([current_date] * weight)
            current_date += timedelta(days=1)
            
        if not slots:
            slots = [today]

        # 新規タスクをスロットに均等にマッピング
        for i, row in enumerate(new_tasks):
            if len(new_tasks) > 1:
                slot_index = int((i / (len(new_tasks) - 1)) * (len(slots) - 1))
            else:
                slot_index = 0
            
            assigned_date = slots[slot_index]
            new_date = assigned_date.strftime('%Y-%m-%d')
            c.execute("UPDATE tasks SET next_review = ? WHERE id = ?", (new_date, row[0]))

    conn.commit()
    conn.close()
    invalidate_app_cache()

def get_default_target_date():
    """キャッシュ済みスナップショットから1周目の目標日を取得するヘルパー関数"""
    snap = get_db_snapshot()
    default_date = None
    target_val = snap["settings"].get("target_date", "")
    if target_val:
        try:
            default_date = datetime.strptime(str(target_val)[:10], '%Y-%m-%d').date()
        except Exception:
            pass
    if not default_date:
        new_dates = [
            str(t.get("next_review") or "")[:10]
            for t in snap["tasks"]
            if int(t.get("is_review") or 0) == 0 and t.get("next_review")
        ]
        if new_dates:
            try:
                default_date = datetime.strptime(max(new_dates), '%Y-%m-%d').date()
            except Exception:
                pass

    today = datetime.now().date()
    if not default_date or default_date <= today:
        default_date = today + timedelta(days=30)
    return default_date

def get_default_weights():
    """キャッシュ済みスナップショットから前回の曜日ウェイトを取得するヘルパー関数"""
    settings = get_db_snapshot()["settings"]
    weights = [1, 1, 1, 1, 1, 3, 3]
    days_keys = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']
    for i, k in enumerate(days_keys):
        val = settings.get(f'weight_{k}')
        if val is not None and str(val).strip() != "":
            try:
                weights[i] = int(val)
            except Exception:
                pass
    return weights

WEEKDAY_WEIGHT_PRESETS = [
    ("平日1・土日3（週末重視・おすすめ）", [1, 1, 1, 1, 1, 3, 3]),
    ("毎日均等（すべて1）", [1, 1, 1, 1, 1, 1, 1]),
    ("平日1・土日2（やや週末重視）", [1, 1, 1, 1, 1, 2, 2]),
    ("平日1・土日4（週末に集中）", [1, 1, 1, 1, 1, 4, 4]),
    ("平日2・土日1（平日重視）", [2, 2, 2, 2, 2, 1, 1]),
    ("平日のみ（土日休み）", [1, 1, 1, 1, 1, 0, 0]),
    ("⚙️ カスタム（曜日別に指定）", None),
]

def compact_columns(spec, *, gap="small", vertical_alignment="top"):
    """Keep compact column rows side-by-side even on narrow mobile viewports when supported."""
    try:
        return st.columns(spec, gap=gap, vertical_alignment=vertical_alignment, wrap=False)
    except TypeError:
        return st.columns(spec, gap=gap, vertical_alignment=vertical_alignment)

def render_weekday_weights(default_weights, key_prefix, *, inside_form=False):
    """Render ultra-compact 1-line preset selector with optional single-row 7-day table."""
    dw = [max(0, int(x)) for x in default_weights] if len(default_weights) == 7 else [1, 1, 1, 1, 1, 3, 3]
    labels = [p[0] for p in WEEKDAY_WEIGHT_PRESETS]
    preset_map = {p[0]: p[1] for p in WEEKDAY_WEIGHT_PRESETS}
    custom_label = labels[-1]

    default_idx = len(labels) - 1
    for i, (_, vals) in enumerate(WEEKDAY_WEIGHT_PRESETS):
        if vals == dw:
            default_idx = i
            break

    chosen_label = st.selectbox(
        "曜日ごとの配分ウェイト",
        labels,
        index=default_idx,
        key=f"{key_prefix}_preset",
    )

    def _render_custom_table():
        day_cols = ["月", "火", "水", "木", "金", "土", "日"]
        df_w = pd.DataFrame([dict(zip(day_cols, dw))])
        edited_w = st.data_editor(
            df_w,
            hide_index=True,
            num_rows="fixed",
            height=76,
            width="stretch",
            column_config={
                d: st.column_config.NumberColumn(d, min_value=0, max_value=20, step=1, width="small")
                for d in day_cols
            },
            key=f"{key_prefix}_custom_tbl",
        )
        return [max(0, int(edited_w.iloc[0][d])) for d in day_cols]

    if inside_form:
        with st.expander("⚙️ 曜日別に細かく指定する（「カスタム」選択時）", expanded=(default_idx == len(labels) - 1)):
            custom_weights = _render_custom_table()
        return custom_weights if chosen_label == custom_label else list(preset_map[chosen_label])

    if chosen_label == custom_label:
        st.caption("左右にスワイプして各曜日の比重を変更できます")
        return _render_custom_table()
    return list(preset_map[chosen_label])

def inject_mobile_responsive_css():
    """Apply mobile-first responsive tweaks for smartphone screens (<= 768px)."""
    st.html(
        """
        <style>
        /* Reduce accidental pull-to-refresh full reloads on mobile browsers */
        html, body, [data-testid="stAppViewContainer"] {
            overscroll-behavior-y: contain;
        }
        /* Hide app-internal footer if present */
        footer {
            visibility: hidden;
            height: 0;
        }
        /* Horizontal scrollable tab bar with clean tap targets */
        [data-baseweb="tab-list"] {
            gap: 0.25rem;
            overflow-x: auto;
            overflow-y: hidden;
            -webkit-overflow-scrolling: touch;
            scrollbar-width: none;
        }
        [data-baseweb="tab-list"]::-webkit-scrollbar {
            display: none;
        }
        [data-baseweb="tab-list"] button[role="tab"] {
            white-space: nowrap;
            flex-shrink: 0;
        }

        @media (max-width: 768px) {
            .main .block-container,
            [data-testid="stMainBlockContainer"] {
                padding-top: 2.6rem !important;
                padding-left: 0.75rem !important;
                padding-right: 0.75rem !important;
                /* Extra bottom space so bottom buttons never collide with Streamlit Cloud badge */
                padding-bottom: 5.5rem !important;
            }
            h1 {
                font-size: 1.45rem !important;
                line-height: 1.25 !important;
                margin-bottom: 0.25rem !important;
            }
            h2 {
                font-size: 1.2rem !important;
                line-height: 1.3 !important;
            }
            h3 {
                font-size: 1.02rem !important;
                line-height: 1.35 !important;
            }
            [data-baseweb="tab-list"] button[role="tab"] {
                padding: 0.45rem 0.65rem !important;
                font-size: 0.85rem !important;
                min-height: 40px !important;
            }
            [data-testid="stButton"] button,
            [data-testid="stFormSubmitButton"] button,
            [data-testid="stDownloadButton"] button {
                min-height: 42px !important;
                padding: 0.35rem 0.6rem !important;
                font-size: 0.9rem !important;
            }
            /* Prevent iOS Safari auto-zoom on form inputs */
            input, textarea, select {
                font-size: 16px !important;
            }
            [data-testid="stMetric"] {
                padding: 0.2rem 0.15rem !important;
            }
            [data-testid="stMetricLabel"] p {
                font-size: 0.75rem !important;
            }
            [data-testid="stMetricValue"] {
                font-size: 1.35rem !important;
                line-height: 1.2 !important;
            }
            [data-testid="stMetricDelta"] {
                font-size: 0.72rem !important;
            }
            [data-testid="stVerticalBlockBorderWrapper"] {
                padding: 0.6rem !important;
            }
            [data-testid="stDialog"] [role="dialog"] {
                width: calc(100vw - 1rem) !important;
                max-width: calc(100vw - 1rem) !important;
                margin: 0.5rem auto !important;
            }
        }
        </style>
        """
    )

def render_reschedule_alert(key_prefix):
    """遅延状況に応じたアラートと、目標日＆ウェイト選択可能なリスケジュールUI"""
    if 'reschedule_success' in st.session_state and st.session_state.reschedule_success:
        st.success("✅ リスケジュールが完了し、指定した曜日ウェイトで全タスクが再配分されました！")
        st.session_state.reschedule_success = False

    today = datetime.now().date()
    today_str = today.strftime('%Y-%m-%d')

    tasks_snap = get_db_snapshot()["tasks"]
    delayed_dates = []
    new_tasks_count = 0
    for t in tasks_snap:
        if int(t.get("is_review") or 0) == 0:
            new_tasks_count += 1
        d_s = str(t.get("next_review") or "")[:10]
        if d_s and d_s < today_str:
            try:
                delayed_dates.append(datetime.strptime(d_s, "%Y-%m-%d").date())
            except ValueError:
                pass

    default_target = get_default_target_date()
    dw = get_default_weights()

    if delayed_dates:
        max_delay_days = (today - min(delayed_dates)).days
        delayed_count = len(delayed_dates)

        with st.container(border=True):
            if max_delay_days <= 2:
                st.info(f"💡 {delayed_count}件のタスクが1〜2日遅れています。")
                btn_label = "🔄 スケジュールを自動微調整する"
                btn_key = f"resch_mild_{key_prefix}"
                btn_type = "secondary"
            elif 3 <= max_delay_days <= 6:
                st.warning(f"⚠️ {max_delay_days}日の遅れが発生しています（計 {delayed_count}件）。計画を再計算して無理のないペースに戻すのがおすすめです。")
                btn_label = "🔄 計画をスマートに再計算する"
                btn_key = f"resch_mod_{key_prefix}"
                btn_type = "secondary"
            else:
                st.error(f"🚨 {max_delay_days}日以上の大幅な遅れがあります（計 {delayed_count}件）。残り {new_tasks_count}件の新規タスクを再配分して立て直しましょう。")
                btn_label = "🔥 ペースを再設定して計画を立て直す"
                btn_key = f"resch_sev_{key_prefix}"
                btn_type = "primary"

            with st.expander(f"⚙️ 再配分の設定（目標日: {default_target.strftime('%Y/%m/%d')}・曜日配分）", expanded=False):
                new_target = st.date_input("次の目標日", value=default_target, key=f"resch_date_{key_prefix}")
                new_weights = render_weekday_weights(dw, f"rw_{key_prefix}")

            if st.button(btn_label, type=btn_type, key=btn_key, width="stretch"):
                smart_reschedule(new_target, new_weights)
                st.session_state.reschedule_success = True
                st.rerun()
    else:
        if new_tasks_count > 0:
            with st.expander("🔄 計画の再配分 (リスケジュール)"):
                st.write(f"残りの未学習タスク ({new_tasks_count}件) を、指定した目標日と曜日配分で再配置します。")
                new_target = st.date_input("完了目標日", value=default_target, key=f"resch_ok_date_{key_prefix}")
                new_weights = render_weekday_weights(dw, f"rw_ok_{key_prefix}")

                if st.button("計画を再計算する", key=f"resch_ok_{key_prefix}", width="stretch"):
                    smart_reschedule(new_target, new_weights)
                    st.session_state.reschedule_success = True
                    st.rerun()

def import_excel_schedule(df, start_date, target_date, day_weights):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    
    valid_tasks = []
    for col in df.columns:
        if col in ['時期', 'フェーズ', 'Column1', 'Column2']: 
            continue
        subject = str(col)
        for item in df[col].dropna():
            task_desc = str(item)
            if task_desc.strip() != '-' and task_desc.strip() != '' and task_desc != 'nan':
                valid_tasks.append((subject, task_desc))
                
    total_tasks = len(valid_tasks)
    if total_tasks == 0:
        return 0, 0
        
    slots = []
    current_date = start_date
    while current_date <= target_date:
        weekday = current_date.weekday()
        weight = day_weights[weekday]
        slots.extend([current_date] * weight)
        current_date += timedelta(days=1)
        
    if not slots:
        slots = [start_date]

    subject_tasks = {}
    for subj, desc in valid_tasks:
        if subj not in subject_tasks:
            subject_tasks[subj] = []
        subject_tasks[subj].append(desc)
        
    mixed_tasks = []
    max_len = max(len(lst) for lst in subject_tasks.values())
    for i in range(max_len):
        for subj in subject_tasks.keys():
            if i < len(subject_tasks[subj]):
                mixed_tasks.append((subj, subject_tasks[subj][i]))

    db_tasks = []
    for i, (subj, desc) in enumerate(mixed_tasks):
        if total_tasks > 1:
            slot_index = int((i / (total_tasks - 1)) * (len(slots) - 1))
        else:
            slot_index = 0
            
        assigned_date = slots[slot_index]
        
        db_tasks.append((
            subj, 
            desc, 
            assigned_date.strftime('%Y-%m-%d'), 
            1, 
            2.5,
            0
        ))
        
    c.executemany('INSERT INTO tasks (subject, topic, next_review, interval, ease_factor, is_review) VALUES (?, ?, ?, ?, ?, ?)', db_tasks)
    conn.commit()
    conn.close()
    ensure_subjects_registered(list(subject_tasks.keys()))
    invalidate_app_cache()
    
    days_used = (target_date - start_date).days
    return total_tasks, days_used

def update_task_date(task_id, new_date):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute('UPDATE tasks SET next_review = ? WHERE id = ?', (new_date, task_id))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def update_task_info(task_id, new_subject, new_topic, new_date, new_memo=None, new_importance=None):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    fields = ["subject = ?", "topic = ?", "next_review = ?"]
    params = [str(new_subject), str(new_topic), str(new_date)]
    if new_memo is not None:
        fields.append("memo = ?")
        params.append(str(new_memo).strip())
    if new_importance is not None and str(new_importance).upper() in IMPORTANCE_LEVELS:
        fields.append("importance = ?")
        params.append(str(new_importance).upper())
    params.append(int(task_id))
    c.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?", params)
    conn.commit()
    conn.close()
    invalidate_app_cache()

def update_task_memo(task_id, new_memo):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute('UPDATE tasks SET memo = ? WHERE id = ?', (str(new_memo or '').strip(), int(task_id)))
    conn.commit()
    conn.close()
    invalidate_app_cache()

def delete_task(task_id):
    conn = db.get_connection(DB_PATH)
    c = conn.cursor()
    c.execute('DELETE FROM tasks WHERE id = ?', (task_id,))
    c.execute('DELETE FROM history WHERE task_id = ?', (task_id,))
    conn.commit()
    conn.close()
    invalidate_app_cache()

@st.dialog("📝 タスク詳細・編集")
def task_detail_dialog(props):
    task_id = props["task_id"]
    status_text = "🔄 復習 (維持フェーズ)" if props.get('is_review', 0) == 1 else "🆕 新規着手 (初回学習)"
    existing_memo = str(props.get("memo") or "").strip()

    st.write(f"**ステータス:** {status_text}")
    st.write(f"**現在の定着度(Ease Factor):** {props['ease_factor']}")
    if existing_memo:
        st.info(format_memo_markdown(existing_memo, "📝 前回の間違い・注意点メモ"))

    st.divider()

    st.write("▼ 復習を実行する（実施日と理解度を選択）")
    reviewed_date = st.date_input("実施日（つけ忘れ・日付変更時はこちらを変更）", value=datetime.now().date(), key=f"dlg_rev_date_{task_id}")
    rev_memo = st.text_area(
        "📝 間違い・注意点メモ（改行OK・次回復習時に表示されます）",
        value=existing_memo,
        placeholder="例:\n・減損の兆候判定で2ステップ目を忘れた\n・割引前将来CFの見積期間に注意",
        height=96,
        key=f"dlg_rev_memo_{task_id}",
    )
    r1_c1, r1_c2 = compact_columns(2, gap="small")
    if r1_c1.button("😣 Again", key=f"dlg_again_{task_id}", width="stretch"):
        update_task(task_id, 'Again', props['interval'], props['ease_factor'], reviewed_date, memo=rev_memo)
        st.rerun()
    if r1_c2.button("😐 Hard", key=f"dlg_hard_{task_id}", width="stretch"):
        update_task(task_id, 'Hard', props['interval'], props['ease_factor'], reviewed_date, memo=rev_memo)
        st.rerun()
    r2_c1, r2_c2 = compact_columns(2, gap="small")
    if r2_c1.button("😊 Good", type="primary", key=f"dlg_good_{task_id}", width="stretch"):
        update_task(task_id, 'Good', props['interval'], props['ease_factor'], reviewed_date, memo=rev_memo)
        st.rerun()
    if r2_c2.button("🤩 Easy", key=f"dlg_easy_{task_id}", width="stretch"):
        update_task(task_id, 'Easy', props['interval'], props['ease_factor'], reviewed_date, memo=rev_memo)
        st.rerun()

    st.divider()

    st.write("▼ タスクの編集・削除")
    subjects_list = get_subject_options()
    if props['subject'] and props['subject'] not in subjects_list:
        subjects_list = [props['subject']] + subjects_list
    current_subj_idx = subjects_list.index(props['subject']) if props['subject'] in subjects_list else len(subjects_list) - 1

    new_subject = st.selectbox("科目", subjects_list, index=current_subj_idx, key=f"dlg_subj_{task_id}")
    new_topic = st.text_input("タスク名（内容）", value=props['topic'], key=f"dlg_topic_{task_id}")
    cur_imp = str(props.get("importance") or "B").upper()
    if cur_imp not in IMPORTANCE_LEVELS:
        cur_imp = "B"
    new_imp = st.segmented_control(
        "重要度",
        IMPORTANCE_LEVELS,
        default=cur_imp,
        format_func=lambda x: IMPORTANCE_BADGES[x],
        key=f"dlg_imp_{task_id}",
    ) or cur_imp
    new_memo = st.text_area("📝 間違い・注意点メモ（改行OK）", value=existing_memo, height=96, key=f"dlg_memo_{task_id}")

    current_date_obj = datetime.strptime(props["start_date"], '%Y-%m-%d').date()
    new_date = st.date_input("予定日の変更", value=current_date_obj, key=f"dlg_date_{task_id}")

    c5, c6 = compact_columns([2, 1], gap="small")
    with c5:
        if st.button("変更を保存", type="primary", key=f"dlg_update_{task_id}", width="stretch"):
            if new_topic.strip():
                update_task_info(task_id, new_subject, new_topic.strip(), new_date.strftime('%Y-%m-%d'), new_memo=new_memo, new_importance=new_imp)
                st.rerun()
            else:
                st.error("タスク名を入力してください。")
    with c6:
        if st.button("削除", key=f"dlg_delete_{task_id}", width="stretch"):
            delete_task(task_id)
            st.rerun()

@st.dialog("📅 実績の日付変更・削除")
def history_detail_dialog(props):
    history_id = props["history_id"]
    st.write(f"**科目:** {props['subject']}")
    st.write(f"**項目:** {props['topic']}")
    st.write(f"**評価:** {props['feedback']}")
    
    st.divider()
    
    current_date_obj = datetime.strptime(props["reviewed_date"], '%Y-%m-%d').date()
    new_rev_date = st.date_input("実績日の変更", value=current_date_obj, key=f"hist_date_{history_id}")
    
    c1, c2 = compact_columns([2, 1], gap="small")
    with c1:
        if st.button("日付を更新", type="primary", key=f"hist_upd_{history_id}", width="stretch"):
            update_history_date(history_id, new_rev_date.strftime('%Y-%m-%d'))
            st.rerun()
    with c2:
        if st.button("削除", key=f"hist_del_{history_id}", width="stretch"):
            delete_history(history_id)
            st.rerun()

# --- UI構築 (Streamlit) ---
st.set_page_config(
    page_title="復習管理システム",
    page_icon="📚",
    layout="wide",
    initial_sidebar_state="collapsed",
)
inject_mobile_responsive_css()

_AUTH_STORAGE_JS = """
const handledOpMap = new WeakMap();
const STORAGE_KEY = "study_plan_auth_v1";

export default function (component) {
  const { data, parentElement, setTriggerValue } = component;
  if (!data || !data.op_id) return;

  const opId = String(data.op_id);
  if (handledOpMap.get(parentElement) === opId) return;
  handledOpMap.set(parentElement, opId);

  const action = data.action || "read";

  if (action === "save") {
    try {
      if (data.token) {
        window.localStorage.setItem(STORAGE_KEY, String(data.token));
      }
    } catch (_) {}
    setTriggerValue("result", { mode: "saved", op_id: opId });
    return;
  }

  if (action === "clear") {
    try {
      window.localStorage.removeItem(STORAGE_KEY);
    } catch (_) {}
    setTriggerValue("result", { mode: "cleared", op_id: opId });
    return;
  }

  if (action === "read") {
    let saved = "";
    try {
      saved = window.localStorage.getItem(STORAGE_KEY) || "";
    } catch (_) {}
    if (saved) {
      setTriggerValue("result", { mode: "loaded", token: saved, op_id: opId });
    }
  }
}
"""

def _register_auth_storage_component():
    return st.components.v2.component(
        "study_auth_storage_bridge",
        html='<div style="display:none"></div>',
        css=":host { display: none !important; }",
        js=_AUTH_STORAGE_JS,
    )

_AUTH_STORAGE_COMPONENT = _register_auth_storage_component()

def _render_auth_storage_bridge(*, action: str, token: str = "", op_id: str = ""):
    global _AUTH_STORAGE_COMPONENT
    payload = {"action": action, "token": token, "op_id": op_id}
    try:
        res = _AUTH_STORAGE_COMPONENT(
            key="study_auth_storage_widget",
            data=payload,
            on_result_change=lambda: None,
        )
    except Exception:
        _AUTH_STORAGE_COMPONENT = _register_auth_storage_component()
        res = _AUTH_STORAGE_COMPONENT(
            key="study_auth_storage_widget",
            data=payload,
            on_result_change=lambda: None,
        )
    return getattr(res, "result", None)

def _derive_auth_remember_token(expected_passcode: str) -> str:
    return hmac.new(
        expected_passcode.encode("utf-8"),
        b"study_plan_remember_token_v1",
        hashlib.sha256,
    ).hexdigest()

def enforce_passcode_gate():
    expected = db.get_secret("APP_PASSCODE", "")
    if not expected:
        return
    expected_token = _derive_auth_remember_token(expected)

    if st.session_state.get("app_passcode_ok"):
        if st.session_state.get("auth_storage_pending_op") == "save":
            op_id = st.session_state.get("auth_storage_op_id", "save_1")
            res = _render_auth_storage_bridge(action="save", token=expected_token, op_id=op_id)
            if isinstance(res, dict) and res.get("mode") == "saved" and res.get("op_id") == op_id:
                st.session_state["auth_storage_pending_op"] = None
        return

    pending_op = st.session_state.get("auth_storage_pending_op")
    if pending_op == "clear":
        op_id = st.session_state.get("auth_storage_op_id", "clear_1")
        res = _render_auth_storage_bridge(action="clear", token="", op_id=op_id)
        if isinstance(res, dict) and res.get("mode") == "cleared" and res.get("op_id") == op_id:
            st.session_state["auth_storage_pending_op"] = "idle"
    elif pending_op is None:
        op_id = st.session_state.setdefault("auth_storage_read_id", "read_1")
        res = _render_auth_storage_bridge(action="read", token="", op_id=op_id)
        if isinstance(res, dict) and res.get("mode") == "loaded" and res.get("op_id") == op_id:
            saved_tok = str(res.get("token") or "")
            if saved_tok and hmac.compare_digest(saved_tok, expected_token):
                st.session_state["app_passcode_ok"] = True
                st.session_state["auth_storage_pending_op"] = None
                st.rerun()
            else:
                st.session_state["auth_storage_pending_op"] = "clear"
                st.session_state["auth_storage_op_id"] = f"clear_invalid_{op_id}"
                st.rerun()

    st.markdown("## 🔒 復習管理システム ログイン")
    st.caption("クラウド公開モードです。設定したパスコード（合言葉）を入力してください。")
    with st.form("app_passcode_form", clear_on_submit=False):
        entered = st.text_input("パスコード", type="password", placeholder="合言葉を入力...")
        remember_me = st.checkbox(
            "このブラウザにログイン状態を記憶する（次回から入力不要）",
            value=True,
            key="auth_remember_me",
        )
        if st.form_submit_button("ログイン", type="primary", width="stretch"):
            if hmac.compare_digest(entered.strip(), expected):
                st.session_state["app_passcode_ok"] = True
                if remember_me:
                    st.session_state["auth_storage_pending_op"] = "save"
                    st.session_state["auth_storage_op_id"] = f"save_{int(datetime.now().timestamp() * 1000)}"
                else:
                    st.session_state["auth_storage_pending_op"] = None
                st.rerun()
            else:
                st.error("パスコードが正しくありません。")
    st.stop()

enforce_passcode_gate()
ensure_db_initialized(DB_PATH, db.is_postgres())
create_auto_backup()

def render_overload_alert(key_prefix):
    cap_enabled, daily_cap = get_daily_cap_settings()
    threshold = daily_cap if cap_enabled else max(daily_cap, 12)
    overloaded = get_overloaded_days(threshold, lookahead_days=14)
    if not overloaded:
        return
    preview = "、".join(f"{d[5:].replace('-', '/')}({cnt}件)" for d, cnt in overloaded[:4])
    extra = f" ほか{len(overloaded) - 4}日" if len(overloaded) > 4 else ""
    with st.container(border=True):
        ov_l, ov_r = st.columns([3, 1], vertical_alignment="center")
        with ov_l:
            st.warning(f"🌊 復習雪崩アラート：今後14日間に {threshold}件を超える過密日があります（{preview}{extra}）")
        with ov_r:
            if st.button(f"🌊 上限{daily_cap}件でならす", key=f"level_btn_{key_prefix}", width="stretch"):
                moved = level_overloaded_days(daily_cap, lookahead_days=30)
                if moved > 0:
                    st.session_state.overload_leveled_msg = f"✅ 過密日の {moved} 件を余裕のある日へ自動分散しました（上限 {daily_cap}件/日）！"
                else:
                    st.session_state.overload_leveled_msg = "移動が必要なタスクはありませんでした。"
                st.rerun()

exam_date = get_exam_date()
exam_cap_enabled_cur, exam_cap_buffer_cur = get_exam_cap_settings()
voice_cfg = va.load_voice_config()

# 音声入力用セッション状態の初期化
st.session_state.setdefault("voice_transcript", "")
st.session_state.setdefault("voice_actions", [])
st.session_state.setdefault("voice_engine_label", "")
st.session_state.setdefault("voice_last_nonce", None)
st.session_state.setdefault("voice_last_audio_sig", None)
st.session_state.setdefault("voice_mic_reset_token", 0)
st.session_state.setdefault("voice_draft_version", 0)
st.session_state.setdefault("voice_commit_results", [])
st.session_state.setdefault("voice_error_msg", None)
st.session_state.setdefault("today_feedback_banner", None)
st.session_state.setdefault("overload_leveled_msg", None)
st.session_state.setdefault("ronsho_commit_results", [])

with st.sidebar:
    st.caption(f"保存先: {db.get_db_mode_label()}")
    with st.container(horizontal=True):
        if st.button("🔄 再読込", key="sb_refresh_cache_btn", help="クラウドDBから最新データを再取得"):
            invalidate_app_cache()
            st.rerun()
        if db.get_secret("APP_PASSCODE", ""):
            if st.button("🔓 ログアウト", key="sb_logout_btn"):
                st.session_state["app_passcode_ok"] = False
                st.session_state["auth_storage_pending_op"] = "clear"
                st.session_state["auth_storage_op_id"] = f"clear_{int(datetime.now().timestamp() * 1000)}"
                st.rerun()
    st.header("🎯 本番までのカウントダウン")
    if exam_date:
        today_date = datetime.now().date()
        days_to_exam = (exam_date - today_date).days
        if days_to_exam > 0:
            st.metric(label="試験日まで残り", value=f"{days_to_exam} 日", delta=f"目標日: {exam_date.strftime('%Y年%m月%d日')}", delta_color="off")
            if exam_cap_enabled_cur:
                st.caption(f"🛡️ 試験日キャップ ON（{exam_cap_buffer_cur}日前までに必ず戻す）")
            else:
                st.caption("⏸️ 試験日キャップ OFF")
        elif days_to_exam == 0:
            st.error("🔥 本日はいよいよ試験本番です！健闘を祈ります！")
        else:
            st.write("試験日は終了しました。")
    else:
        st.info("試験日が設定されていません。下の設定から登録できます。")

    with st.expander("⚙️ 試験日＆直前期キャップ設定", expanded=False):
        default_ex_input = exam_date if exam_date else (datetime.now().date() + timedelta(days=120))
        new_ex_date = st.date_input("🏆 試験日（本番）", value=default_ex_input, key="sb_exam_date_input")
        new_ex_cap_on = st.toggle(
            "試験日を超えないよう復習間隔を自動キャップする",
            value=exam_cap_enabled_cur,
            key="sb_exam_cap_on",
            help="残日数60日/30日/14日を切ると、重要度(A/B/C)に応じて最大復習間隔も自動で引き締めます。",
        )
        new_ex_buf = st.number_input(
            "本番の何日前までに必ず戻すか（日）",
            min_value=0,
            max_value=30,
            value=exam_cap_buffer_cur,
            key="sb_exam_cap_buf",
        )
        if st.button("試験日・キャップを保存", type="primary", key="sb_save_exam_cap"):
            save_exam_date(new_ex_date)
            save_exam_cap_settings(new_ex_cap_on, int(new_ex_buf))
            st.success("試験日とキャップ設定を保存しました。")
            st.rerun()

    st.divider()
    st.subheader("🎙️ 音声・AI設定")
    if va.is_ai_configured(voice_cfg):
        active_provider_label = "Gemini API" if voice_cfg["provider"] == "gemini" else "OpenAI API"
        active_model = voice_cfg["gemini_model"] if voice_cfg["provider"] == "gemini" else voice_cfg["openai_model"]
        st.caption(f"✅ {active_provider_label} 連携中 (`{active_model}`)")
    else:
        st.caption("⚡ ローカル解析モード（APIキー不要）")

    with st.expander("⚙️ AI連携を設定する（ronshoのAPIキーが使えます）", expanded=False):
        provider_options = ["gemini", "openai", "local"]
        provider_labels = {
            "gemini": "Google Gemini API（推奨）",
            "openai": "OpenAI API",
            "local": "ローカル解析のみ（APIキー不要）",
        }
        cur_prov = voice_cfg.get("provider", "gemini")
        if cur_prov not in provider_options:
            cur_prov = "gemini"

        sel_provider = st.selectbox(
            "解析エンジン",
            provider_options,
            index=provider_options.index(cur_prov),
            format_func=lambda x: provider_labels[x],
            key="cfg_provider",
        )

        new_gemini_key = voice_cfg.get("gemini_api_key", "")
        new_openai_key = voice_cfg.get("openai_api_key", "")
        new_gemini_model = voice_cfg.get("gemini_model", "gemini-2.5-flash")
        new_openai_model = voice_cfg.get("openai_model", "gpt-4o-mini")

        if sel_provider == "gemini":
            new_gemini_key = st.text_input(
                "Gemini API Key",
                value=new_gemini_key,
                type="password",
                placeholder="AIza...",
                key="cfg_gemini_key",
                help="ローカルの .voice_config.json にのみ保存されます（Excelバックアップには含まれません）。",
            )
            new_gemini_model = st.text_input(
                "Gemini モデル",
                value=new_gemini_model,
                key="cfg_gemini_model",
                help=f"例: {', '.join(va.DEFAULT_GEMINI_MODELS)}",
            )
        elif sel_provider == "openai":
            new_openai_key = st.text_input(
                "OpenAI API Key",
                value=new_openai_key,
                type="password",
                placeholder="sk-...",
                key="cfg_openai_key",
                help="ローカルの .voice_config.json にのみ保存されます（Excelバックアップには含まれません）。",
            )
            new_openai_model = st.text_input(
                "OpenAI モデル",
                value=new_openai_model,
                key="cfg_openai_model",
                help=f"例: {', '.join(va.DEFAULT_OPENAI_MODELS)}",
            )
        else:
            st.info("APIキーなしで「リアルタイム音声」「テキスト入力」から自動解析・照合できます。")

        draft_cfg = {
            "provider": sel_provider,
            "gemini_api_key": new_gemini_key,
            "openai_api_key": new_openai_key,
            "gemini_model": new_gemini_model,
            "openai_model": new_openai_model,
        }

        with st.container(horizontal=True):
            if st.button("設定を保存", type="primary", key="cfg_save_btn"):
                va.save_voice_config(draft_cfg)
                st.success("設定を保存しました。")
                st.rerun()
            if st.button("接続テスト", key="cfg_test_btn"):
                try:
                    with st.spinner("接続を確認中..."):
                        msg = va.test_ai_connection(draft_cfg)
                    st.success(msg)
                except Exception as e:
                    st.error(str(e))

    st.divider()
    st.subheader("🏷️ 科目管理")
    registered_subjects = get_subjects_records()
    st.caption(f"登録中: {len(registered_subjects)} 科目（自分の学習テーマに合わせて自由に追加・変更できます）")

    with st.expander("➕ 科目の追加・色変更・削除", expanded=False):
        st.write("**新しい科目を追加**")
        with st.form("add_subject_form", clear_on_submit=True):
            add_s_col1, add_s_col2 = st.columns([3, 1])
            with add_s_col1:
                new_subj_name = st.text_input("科目名", placeholder="例: 英語 / 民法 / 統計", key="new_subj_name_input")
            with add_s_col2:
                default_next_color = SUBJECT_COLOR_PALETTE[len(registered_subjects) % len(SUBJECT_COLOR_PALETTE)]
                new_subj_color = st.color_picker("色", value=default_next_color, key="new_subj_color_input")
            if st.form_submit_button("科目を追加", type="primary"):
                ok, msg = add_subject(new_subj_name, new_subj_color)
                if ok:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)

        if registered_subjects:
            st.divider()
            st.write("**登録済み科目の編集・削除**")
            subj_id_list = [int(r["id"]) for r in registered_subjects]
            subj_map = {int(r["id"]): r for r in registered_subjects}
            sel_sid = st.selectbox(
                "編集する科目",
                subj_id_list,
                format_func=lambda sid: subj_map[sid]["name"],
                key="edit_subj_select",
            )
            cur_s = subj_map[sel_sid]
            ed_col1, ed_col2 = st.columns([3, 1])
            with ed_col1:
                edited_s_name = st.text_input("科目名を変更", value=cur_s["name"], key=f"edit_s_name_{sel_sid}")
            with ed_col2:
                edited_s_color = st.color_picker("表示色", value=cur_s["color"] or "#3498db", key=f"edit_s_color_{sel_sid}")
            with st.container(horizontal=True):
                if st.button("変更を保存", type="primary", key=f"save_s_btn_{sel_sid}"):
                    ok, msg = update_subject(sel_sid, edited_s_name, edited_s_color)
                    if ok:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)
                if st.button("削除", key=f"del_s_btn_{sel_sid}", disabled=len(registered_subjects) <= 1):
                    ok, msg = delete_subject(sel_sid)
                    if ok:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)

    st.divider()
    st.subheader("🌊 復習雪崩の防止（上限）")
    cap_enabled_cur, daily_cap_cur = get_daily_cap_settings()
    if cap_enabled_cur:
        st.caption(f"✅ 自動分散 ON（上限: {daily_cap_cur} 件/日）")
    else:
        st.caption(f"⏸️ 自動分散 OFF（目安上限: {daily_cap_cur} 件/日）")

    with st.expander("⚙️ 1日の上限件数・自動分散を設定", expanded=False):
        new_cap_enabled = st.toggle(
            "復習記録時に上限を超えたら自動で別日へずらす",
            value=cap_enabled_cur,
            key="sb_cap_enabled",
        )
        new_daily_cap = st.number_input(
            "1日の上限タスク数（件）",
            min_value=1,
            max_value=50,
            value=daily_cap_cur,
            key="sb_daily_cap",
        )
        with st.container(horizontal=True):
            if st.button("上限を保存", type="primary", key="sb_save_cap"):
                save_daily_cap_settings(new_cap_enabled, int(new_daily_cap))
                st.success("上限設定を保存しました。")
                st.rerun()
            if st.button("今すぐ過密日をならす", key="sb_level_now"):
                moved = level_overloaded_days(int(new_daily_cap), lookahead_days=30)
                st.session_state.overload_leveled_msg = f"✅ 過密日の {moved} 件を余裕のある日へ分散しました（上限 {int(new_daily_cap)}件/日）！"
                st.rerun()

st.title("📚 忘却曲線 学習マネージャー")

# サイドバーを閉じていてもスマホから試験日と設定場所が一目で分かるミニバー
_mini_parts = []
if exam_date:
    _d_left = (exam_date - datetime.now().date()).days
    if _d_left > 0:
        _mini_parts.append(f"🎯 試験まで残り **{_d_left}日**（{exam_date.strftime('%m/%d')}）")
    elif _d_left == 0:
        _mini_parts.append("🔥 **本日は試験本番！**")
if exam_cap_enabled_cur:
    _mini_parts.append("🛡️ キャップON")
_mini_parts.append("⚙️ 設定・科目管理は左上の `>` から")
st.caption(" ｜ ".join(_mini_parts))

if st.session_state.overload_leveled_msg:
    st.success(st.session_state.overload_leveled_msg)
    st.session_state.overload_leveled_msg = None

pending_ronsho_entries = get_pending_ronsho_entries()
if pending_ronsho_entries:
    st.info(f"🔗 `ronsho-app` から未処理の演習結果が {len(pending_ronsho_entries)} 件届いています。「🔗 ronsho連携」タブから親タスクへ反映できます。")

tab_today, tab_voice, tab1, tab2, tab_ronsho, tab3, tab4, tab_notes, tab5 = st.tabs(
    [
        "✅ 今日の復習",
        "🎙️ 音声記録",
        "📅 カレンダー",
        "📝 タスク追加",
        "🔗 ronsho連携",
        "📂 Excel取込",
        "📊 ダッシュボード",
        "📓 弱点ノート",
        "🗄️ 履歴・管理",
    ],
    on_change="rerun",
    key="main_tabs",
)

all_tasks_records = get_all_tasks_records()
tasks_by_id = {int(t["id"]): t for t in all_tasks_records}
subject_options = get_subject_options(all_tasks_records)
leech_map = detect_leech_tasks(all_tasks_records)

# --- タブ0: ✅ 今日の復習（連続消化ビュー） ---
with tab_today:
    if tab_today.open:
        st.header("✅ 今日やるだけ・連続消化ビュー")
        today_focus_d = datetime.now().date()
        today_focus_iso = today_focus_d.strftime('%Y-%m-%d')

        if st.session_state.today_feedback_banner:
            st.success(st.session_state.today_feedback_banner)
            st.session_state.today_feedback_banner = None

        render_overload_alert("today")

        done_today_count = sum(
            1 for h in get_db_snapshot()["history"]
            if str(h.get("reviewed_date") or "")[:10] == today_focus_iso
        )

        due_all = [t for t in all_tasks_records if str(t["next_review"])[:10] <= today_focus_iso]
        delayed_cnt = sum(1 for t in due_all if str(t["next_review"])[:10] < today_focus_iso)
        today_only_cnt = len(due_all) - delayed_cnt

        pm1, pm2, pm3 = compact_columns(3, gap="small")
        with pm1:
            st.metric("🎉 消化済", f"{done_today_count} 件")
        with pm2:
            st.metric("📌 残り", f"{len(due_all)} 件", f"遅延 {delayed_cnt}件" if delayed_cnt else "遅延なし", delta_color="inverse" if delayed_cnt else "off")
        with pm3:
            total_today_scope = done_today_count + len(due_all)
            pct = (done_today_count / total_today_scope * 100) if total_today_scope > 0 else 100.0
            st.metric("🔥 達成率", f"{pct:.0f}%")

        if total_today_scope > 0:
            st.progress(min(1.0, done_today_count / total_today_scope))

        if not due_all:
            st.success("🎉 今日までに予定されているタスクはすべて完了しました！素晴らしいペースです！")
        else:
            due_subjects = list(dict.fromkeys(str(t["subject"]) for t in due_all))
            _cur_subj = st.session_state.get("today_subj_filter", "すべての科目")
            _cur_stat = st.session_state.get("today_status_filter", "すべて") or "すべて"
            _cur_imp = st.session_state.get("today_imp_filter", "すべて") or "すべて"
            _active_filters = [x for x in [_cur_subj if _cur_subj != "すべての科目" else "", _cur_stat if _cur_stat != "すべて" else "", _cur_imp if _cur_imp != "すべて" else ""] if x]
            _filter_label = f"🔍 絞り込み・並び替え（適用中: {' / '.join(_active_filters)}）" if _active_filters else "🔍 絞り込み・並び替え（すべて表示中）"

            with st.expander(_filter_label, expanded=False):
                f_col1, f_col2 = st.columns(2)
                with f_col1:
                    sel_subj_filter = st.selectbox(
                        "科目で絞り込み",
                        ["すべての科目"] + due_subjects,
                        key="today_subj_filter",
                    )
                with f_col2:
                    sort_mode = st.selectbox(
                        "並び順",
                        ["優先順（重要度・遅延・苦手）", "遅延・苦手順", "科目順", "予定日順"],
                        key="today_sort_mode",
                    )
                status_filter = st.segmented_control(
                    "表示対象",
                    ["すべて", "🔴 遅延のみ", "🟢 今日のみ", "🔄 復習", "🆕 新規"],
                    default="すべて",
                    key="today_status_filter",
                )
                imp_filter = st.segmented_control(
                    "重要度で絞り込み（直前期はAのみ集中もOK）",
                    ["すべて", "🔴 Aのみ", "🟡 A・B", "⚪ Cのみ", "🩸 沼タスクのみ"],
                    default="すべて",
                    key="today_imp_filter",
                )

            filtered_due = []
            for t in due_all:
                if sel_subj_filter != "すべての科目" and str(t["subject"]) != sel_subj_filter:
                    continue
                t_d_str = str(t["next_review"])[:10]
                if status_filter == "🔴 遅延のみ" and not (t_d_str < today_focus_iso):
                    continue
                if status_filter == "🟢 今日のみ" and not (t_d_str == today_focus_iso):
                    continue
                if status_filter == "🔄 復習" and int(t.get("is_review") or 0) != 1:
                    continue
                if status_filter == "🆕 新規" and int(t.get("is_review") or 0) != 0:
                    continue
                t_imp = str(t.get("importance") or "B")
                if imp_filter == "🔴 Aのみ" and t_imp != "A":
                    continue
                if imp_filter == "🟡 A・B" and t_imp not in ("A", "B"):
                    continue
                if imp_filter == "⚪ Cのみ" and t_imp != "C":
                    continue
                if imp_filter == "🩸 沼タスクのみ" and int(t["id"]) not in leech_map:
                    continue
                filtered_due.append(t)

            if sort_mode == "優先順（重要度・遅延・苦手）":
                filtered_due.sort(key=lambda x: (IMPORTANCE_RANK.get(str(x.get("importance") or "B"), 1), str(x["next_review"])[:10], float(x["ease_factor"]), int(x["id"])))
            elif sort_mode == "遅延・苦手順":
                filtered_due.sort(key=lambda x: (str(x["next_review"])[:10], float(x["ease_factor"]), int(x["id"])))
            elif sort_mode == "科目順":
                filtered_due.sort(key=lambda x: (str(x["subject"]), IMPORTANCE_RANK.get(str(x.get("importance") or "B"), 1), str(x["next_review"])[:10], int(x["id"])))
            else:
                filtered_due.sort(key=lambda x: (str(x["next_review"])[:10], int(x["id"])))

            st.caption(f"表示中: {len(filtered_due)} 件（上から4択ボタンでそのまま連続記録できます）")

            if not filtered_due:
                st.info("現在の絞り込み条件に一致するタスクはありません。")
            else:
                for t in filtered_due:
                    tid = int(t["id"])
                    t_d_str = str(t["next_review"])[:10]
                    try:
                        delay_days = (today_focus_d - datetime.strptime(t_d_str, "%Y-%m-%d").date()).days
                    except ValueError:
                        delay_days = 0

                    phase_icon = "🔄 復習" if int(t.get("is_review") or 0) == 1 else "🆕 新規"
                    delay_badge = f"🔴 {delay_days}日遅れ ({t_d_str})" if delay_days > 0 else "🟢 今日予定"
                    t_imp = str(t.get("importance") or "B")
                    imp_badge = IMPORTANCE_BADGES.get(t_imp, "🟡 B")
                    cur_memo = str(t.get("memo") or "").strip()
                    leech_info = leech_map.get(tid)

                    with st.container(border=True):
                        st.markdown(f"{imp_badge} **[{t['subject']}] {t['topic']}**")
                        st.caption(f"{delay_badge} ・ {phase_icon} ・ 間隔 {t['interval']}日 / 定着度 {t['ease_factor']:.2f}")

                        if leech_info:
                            st.warning(f"🩸 沼タスク注意（{leech_info['reason']} ／ 直近: {leech_info['recent_trail']}）— テキスト確認やメモ見直しがおすすめです")

                        if cur_memo:
                            st.info(format_memo_markdown(cur_memo, "📝 前回のメモ"))

                        inline_memo = st.text_area(
                            "📝 間違い・注意点メモ（改行OK・次回表示）",
                            value=cur_memo,
                            placeholder="ミスした箇所・次回の注意点をメモ（Enterで改行できます）...",
                            height=88,
                            key=f"td_memo_{tid}",
                            label_visibility="collapsed",
                        )

                        b1, b2 = compact_columns(2, gap="small")
                        if b1.button("😣 Again", key=f"td_again_{tid}", width="stretch"):
                            nxt = update_task(tid, "Again", int(t["interval"]), float(t["ease_factor"]), today_focus_d, memo=inline_memo)
                            st.session_state.today_feedback_banner = f"😣 Again: [{t['subject']}] {t['topic']} → 次回 {nxt}"
                            st.rerun()
                        if b2.button("😐 Hard", key=f"td_hard_{tid}", width="stretch"):
                            nxt = update_task(tid, "Hard", int(t["interval"]), float(t["ease_factor"]), today_focus_d, memo=inline_memo)
                            st.session_state.today_feedback_banner = f"😐 Hard: [{t['subject']}] {t['topic']} → 次回 {nxt}"
                            st.rerun()

                        b3, b4 = compact_columns(2, gap="small")
                        if b3.button("😊 Good", type="primary", key=f"td_good_{tid}", width="stretch"):
                            nxt = update_task(tid, "Good", int(t["interval"]), float(t["ease_factor"]), today_focus_d, memo=inline_memo)
                            st.session_state.today_feedback_banner = f"😊 Good: [{t['subject']}] {t['topic']} → 次回 {nxt}"
                            st.rerun()
                        if b4.button("🤩 Easy", key=f"td_easy_{tid}", width="stretch"):
                            nxt = update_task(tid, "Easy", int(t["interval"]), float(t["ease_factor"]), today_focus_d, memo=inline_memo)
                            st.session_state.today_feedback_banner = f"🤩 Easy: [{t['subject']}] {t['topic']} → 次回 {nxt}"
                            st.rerun()

                        if st.button("📅 明日へ先送り", key=f"td_tmr_{tid}", width="stretch", help="予定日を明日に先送り"):
                            tmr_str = (today_focus_d + timedelta(days=1)).strftime('%Y-%m-%d')
                            update_task_date(tid, tmr_str)
                            if inline_memo != cur_memo:
                                update_task_info(tid, t["subject"], t["topic"], tmr_str, new_memo=inline_memo)
                            st.session_state.today_feedback_banner = f"📅 先送り: [{t['subject']}] {t['topic']} → 明日 ({tmr_str})"
                            st.rerun()

# --- タブ1: 🎙️ 音声で記録 ---
with tab_voice:
    if tab_voice.open:
        st.header("🎙️ 音声でかんたん学習記録")
        st.caption("「今日これやった」「〇〇はちょっと難しかった」「明日の予定に〇〇を追加して」のように話すだけで、既存タスクとの照合や新規登録案をまとめて作成します。")

        if st.session_state.voice_commit_results:
            with st.container(border=True):
                st.success(f"✅ {len(st.session_state.voice_commit_results)} 件をデータベースに反映しました！")
                for line in st.session_state.voice_commit_results:
                    st.write(f"- {line}")
            st.session_state.voice_commit_results = []

        if st.session_state.voice_error_msg:
            st.error(st.session_state.voice_error_msg)
            st.session_state.voice_error_msg = None

        def _run_voice_parse(*, text_input=None, audio_bytes=None):
            try:
                with st.spinner("発話内容を解析してタスクと照合中..."):
                    transcript, actions, engine_label = va.parse_with_ai(
                        cfg=voice_cfg,
                        tasks=all_tasks_records,
                        subjects=subject_options,
                        text=text_input,
                        audio_bytes=audio_bytes,
                    )
                st.session_state.voice_transcript = transcript
                st.session_state.voice_actions = actions
                st.session_state.voice_engine_label = engine_label
                st.session_state.voice_draft_version += 1
                if not actions:
                    st.session_state.voice_error_msg = "学習記録やタスク操作として認識できる内容が見つかりませんでした。下のテキストを少し編集して再解析してみてください。"
            except Exception as e:
                st.session_state.voice_error_msg = f"解析中にエラーが発生しました: {e}"

        col_voice_main, col_voice_side = st.columns([2, 1], gap="large")

        with col_voice_main:
            input_mode = st.segmented_control(
                "入力方法",
                ["🎙️ 音声", "🎧 AI録音", "⌨️ テキスト"],
                default="🎙️ 音声",
                key="voice_input_mode",
                label_visibility="collapsed",
            ) or "🎙️ 音声"

            if input_mode == "🎙️ 音声":
                submitted_payload = va.render_web_speech_mic(
                    key="study_web_speech_mic",
                    reset_token=st.session_state.voice_mic_reset_token,
                )
                if isinstance(submitted_payload, dict):
                    nonce = submitted_payload.get("nonce")
                    spoken_text = str(submitted_payload.get("text", "")).strip()
                    if nonce and nonce != st.session_state.voice_last_nonce and spoken_text:
                        st.session_state.voice_last_nonce = nonce
                        _run_voice_parse(text_input=spoken_text)
                        st.rerun()

            elif input_mode == "🎧 AI録音":
                if not va.is_ai_configured(voice_cfg):
                    st.info("💡 高精度AI録音（専門用語・複数タスクの自然な発話に強いモード）を使うには、左サイドバーの「⚙️ AI連携を設定する」から Gemini または OpenAI のAPIキーを設定してください。")
                audio_val = st.audio_input(
                    "マイクボタンを押して話してください（録音停止すると自動で解析します）",
                    sample_rate=16000,
                    key=f"voice_ai_audio_{st.session_state.voice_mic_reset_token}",
                )
                if audio_val is not None:
                    audio_bytes = audio_val.getvalue()
                    audio_sig = (len(audio_bytes), hash(audio_bytes[:2048]))
                    if audio_sig != st.session_state.voice_last_audio_sig and len(audio_bytes) > 500:
                        st.session_state.voice_last_audio_sig = audio_sig
                        _run_voice_parse(audio_bytes=audio_bytes)
                        st.rerun()

            else:
                with st.form("voice_text_fallback_form", clear_on_submit=False):
                    typed_utterance = st.text_area(
                        "やったこと・追加したいことを自由に書いてください",
                        placeholder="例:\n今日、財務計算のテキスト3回目をやってできた。\n監査論の論証は難しかった。\n明日の予定で租税法の法人税答練2回を追加して。",
                        height=100,
                        key="voice_typed_input",
                    )
                    if st.form_submit_button("✨ この内容で解析する", type="primary"):
                        if typed_utterance.strip():
                            _run_voice_parse(text_input=typed_utterance.strip())
                            st.rerun()
                        else:
                            st.warning("テキストを入力してください。")

            st.caption("💡 話し方の例：「今日、財務計算の3回目やった、まあまあだった。あと監査論は余裕」「明日の予定に企業法の組織再編を追加して」")

            # --- 解析結果の確認＆編集カード ---
            if st.session_state.voice_transcript or st.session_state.voice_actions:
                st.divider()
                header_col, badge_col = st.columns([3, 2])
                with header_col:
                    st.subheader("📝 認識結果の確認・まとめて登録")
                with badge_col:
                    if st.session_state.voice_engine_label:
                        st.caption(f"解析エンジン: `{st.session_state.voice_engine_label}`")

                ver = st.session_state.voice_draft_version
                edited_transcript = st.text_area(
                    "認識テキスト（誤変換があれば直して「再解析」できます）",
                    value=st.session_state.voice_transcript,
                    height=72,
                    key=f"voice_edit_transcript_{ver}",
                )
                with st.container(horizontal=True):
                    if st.button("🔄 テキストを修正して再解析", key=f"voice_reparse_{ver}"):
                        if edited_transcript.strip():
                            _run_voice_parse(text_input=edited_transcript.strip())
                            st.rerun()
                    if st.button("下書きをクリア", key=f"voice_clear_draft_{ver}"):
                        st.session_state.voice_transcript = ""
                        st.session_state.voice_actions = []
                        st.session_state.voice_mic_reset_token += 1
                        st.rerun()

                action_labels = {
                    "review": "🔄 既存タスクの復習を記録",
                    "add_and_review": "✨ 新規追加＋実施を記録",
                    "add": "📌 新規予定として追加",
                    "reschedule": "📅 既存タスクの予定日を変更",
                }
                action_keys = list(action_labels.keys())

                task_ids_list = [int(t["id"]) for t in all_tasks_records]
                task_label_map = {
                    int(t["id"]): f"[{t['subject']}] {t['topic']}（予定: {str(t['next_review'])[:10]}）"
                    for t in all_tasks_records
                }

                edited_entries = []
                for idx, act in enumerate(st.session_state.voice_actions):
                    with st.container(border=True):
                        top_l, top_r = st.columns([1, 2])
                        with top_l:
                            enabled = st.checkbox(
                                f"候補 {idx + 1} を登録する",
                                value=True,
                                key=f"v_en_{ver}_{idx}",
                            )
                        with top_r:
                            if act.get("note"):
                                st.caption(f"💡 {act['note']}")

                        default_act = act.get("action", "review")
                        if default_act in ("review", "reschedule") and not task_ids_list:
                            default_act = "add_and_review" if default_act == "review" else "add"

                        chosen_action = st.selectbox(
                            "操作タイプ",
                            action_keys,
                            index=action_keys.index(default_act) if default_act in action_keys else 0,
                            format_func=lambda k: action_labels[k],
                            key=f"v_act_{ver}_{idx}",
                        )

                        selected_task_id = None
                        chosen_subject = act.get("subject") or subject_options[0]
                        chosen_topic = act.get("topic") or ""

                        if chosen_action in ("review", "reschedule"):
                            if task_ids_list:
                                default_tid = act.get("task_id")
                                tid_idx = task_ids_list.index(default_tid) if default_tid in task_ids_list else 0
                                selected_task_id = st.selectbox(
                                    "対象タスク",
                                    task_ids_list,
                                    index=tid_idx,
                                    format_func=lambda tid: task_label_map[tid],
                                    key=f"v_tid_{ver}_{idx}",
                                )
                            else:
                                st.warning("既存タスクがないため「新規追加」に切り替えてください。")
                        else:
                            sc1, sc2 = st.columns([1, 2])
                            with sc1:
                                subj_idx = subject_options.index(chosen_subject) if chosen_subject in subject_options else len(subject_options) - 1
                                chosen_subject = st.selectbox(
                                    "科目",
                                    subject_options,
                                    index=subj_idx,
                                    key=f"v_subj_{ver}_{idx}",
                                )
                            with sc2:
                                chosen_topic = st.text_input(
                                    "学習項目",
                                    value=chosen_topic,
                                    key=f"v_topic_{ver}_{idx}",
                                )

                        d_col, fb_col = st.columns([1, 2])
                        try:
                            default_dt = datetime.strptime(str(act.get("date", ""))[:10], "%Y-%m-%d").date()
                        except ValueError:
                            default_dt = datetime.now().date()

                        date_label = "実施日" if chosen_action in ("review", "add_and_review") else "予定日"
                        with d_col:
                            chosen_date = st.date_input(
                                date_label,
                                value=default_dt,
                                key=f"v_date_{ver}_{idx}",
                            )

                        chosen_feedback = act.get("feedback", "Good")
                        chosen_is_review = int(act.get("is_review", 0))
                        with fb_col:
                            if chosen_action in ("review", "add_and_review"):
                                fb_val = st.segmented_control(
                                    "理解度（次回間隔を自動計算）",
                                    va.FEEDBACK_VALUES,
                                    default=chosen_feedback if chosen_feedback in va.FEEDBACK_VALUES else "Good",
                                    key=f"v_fb_{ver}_{idx}",
                                )
                                chosen_feedback = fb_val or "Good"
                            elif chosen_action == "add":
                                st_mode = st.segmented_control(
                                    "ステータス",
                                    ["🆕 新規着手", "🔄 復習として追加"],
                                    default="🔄 復習として追加" if chosen_is_review == 1 else "🆕 新規着手",
                                    key=f"v_st_{ver}_{idx}",
                                )
                                chosen_is_review = 1 if st_mode == "🔄 復習として追加" else 0

                        default_memo = str(act.get("memo") or "").strip()
                        if not default_memo and selected_task_id in tasks_by_id:
                            default_memo = str(tasks_by_id[selected_task_id].get("memo") or "").strip()

                        default_imp = str(act.get("importance") or "B").upper()
                        if default_imp not in IMPORTANCE_LEVELS:
                            default_imp = "B"
                        chosen_importance = default_imp

                        if chosen_action in ("add", "add_and_review"):
                            m_col, imp_col = st.columns([3, 1])
                            with m_col:
                                chosen_memo = st.text_area(
                                    "📝 間違い・注意点メモ（改行OK・次回復習時に表示）",
                                    value=default_memo,
                                    placeholder="例:\n・計算手順の2つ目でミスしやすい",
                                    height=84,
                                    key=f"v_memo_{ver}_{idx}",
                                )
                            with imp_col:
                                chosen_importance = st.selectbox(
                                    "重要度",
                                    IMPORTANCE_LEVELS,
                                    index=IMPORTANCE_LEVELS.index(default_imp),
                                    format_func=lambda x: IMPORTANCE_BADGES[x],
                                    key=f"v_imp_{ver}_{idx}",
                                )
                        else:
                            chosen_memo = st.text_area(
                                "📝 間違い・注意点メモ（改行OK・次回復習時に表示）",
                                value=default_memo,
                                placeholder="例:\n・計算手順の2つ目でミスしやすい",
                                height=84,
                                key=f"v_memo_{ver}_{idx}",
                            )

                        edited_entries.append({
                            "enabled": enabled,
                            "action": chosen_action,
                            "task_id": selected_task_id,
                            "subject": chosen_subject,
                            "topic": chosen_topic.strip(),
                            "date": chosen_date,
                            "feedback": chosen_feedback,
                            "is_review": chosen_is_review,
                            "importance": chosen_importance,
                            "memo": chosen_memo.strip(),
                        })

                enabled_entries = [e for e in edited_entries if e["enabled"]]
                if st.button(
                    f"✅ 選択した {len(enabled_entries)} 件をまとめて登録する",
                    type="primary",
                    disabled=len(enabled_entries) == 0,
                    width="stretch",
                    key=f"voice_commit_btn_{ver}",
                ):
                    results_summary = []
                    for e in enabled_entries:
                        act_type = e["action"]
                        memo_suffix = f" [メモ: {e['memo']}]" if e["memo"] else ""
                        if act_type == "review" and e["task_id"] is not None:
                            t_info = tasks_by_id.get(e["task_id"])
                            if t_info:
                                next_rev = update_task(
                                    e["task_id"],
                                    e["feedback"],
                                    int(t_info["interval"]),
                                    float(t_info["ease_factor"]),
                                    e["date"],
                                    memo=e["memo"],
                                )
                                results_summary.append(
                                    f"🔄 復習記録: [{t_info['subject']}] {t_info['topic']}（{e['date'].strftime('%Y-%m-%d')} / {e['feedback']} → 次回 {next_rev}）{memo_suffix}"
                                )
                        elif act_type == "add_and_review" and e["topic"]:
                            _, next_rev = add_and_review_task(
                                e["subject"],
                                e["topic"],
                                e["feedback"],
                                e["date"],
                                memo=e["memo"],
                                importance=e["importance"],
                            )
                            results_summary.append(
                                f"✨ 新規＋記録: [{e['subject']}] {e['topic']}（重要度 {e['importance']} / {e['date'].strftime('%Y-%m-%d')} / {e['feedback']} → 次回 {next_rev}）{memo_suffix}"
                            )
                        elif act_type == "add" and e["topic"]:
                            add_single_task(
                                e["subject"],
                                e["topic"],
                                e["date"].strftime('%Y-%m-%d'),
                                is_review=e["is_review"],
                                memo=e["memo"],
                                importance=e["importance"],
                            )
                            results_summary.append(
                                f"📌 新規予定: [{e['subject']}] {e['topic']}（重要度 {e['importance']} / 予定日 {e['date'].strftime('%Y-%m-%d')}）{memo_suffix}"
                            )
                        elif act_type == "reschedule" and e["task_id"] is not None:
                            t_info = tasks_by_id.get(e["task_id"])
                            if t_info:
                                update_task_date(e["task_id"], e["date"].strftime('%Y-%m-%d'))
                                if e["memo"]:
                                    update_task_info(e["task_id"], t_info["subject"], t_info["topic"], e["date"].strftime('%Y-%m-%d'), new_memo=e["memo"])
                                results_summary.append(
                                    f"📅 予定変更: [{t_info['subject']}] {t_info['topic']} → {e['date'].strftime('%Y-%m-%d')}{memo_suffix}"
                                )

                    st.session_state.voice_commit_results = results_summary
                    st.session_state.voice_transcript = ""
                    st.session_state.voice_actions = []
                    st.session_state.voice_mic_reset_token += 1
                    st.rerun()

        with col_voice_side:
            today_d = datetime.now().date()
            today_iso = today_d.strftime('%Y-%m-%d')
            due_tasks = [t for t in all_tasks_records if str(t["next_review"])[:10] <= today_iso]
            with st.expander(f"📋 今日・遅れているタスク（{len(due_tasks)}件）", expanded=True):
                if not due_tasks:
                    st.success("🎉 今日までに予定されているタスクはすべて完了しています！")
                else:
                    st.caption("読み上げの参考にどうぞ。右のボタンで1タップGood記録もできます。")
                    for t in due_tasks[:12]:
                        t_date_str = str(t["next_review"])[:10]
                        try:
                            delay = (today_d - datetime.strptime(t_date_str, "%Y-%m-%d").date()).days
                        except ValueError:
                            delay = 0
                        tag = f"🔴 {delay}日遅れ" if delay > 0 else "🟢 今日"
                        row_l, row_r = compact_columns([3, 1], vertical_alignment="center")
                        with row_l:
                            st.markdown(f"**[{t['subject']}]** {t['topic']}")
                            st.caption(tag)
                        with row_r:
                            if st.button("Good", key=f"quick_good_{t['id']}", width="stretch", help="今日の日付でGoodとして即記録"):
                                next_rev = update_task(
                                    int(t["id"]),
                                    "Good",
                                    int(t["interval"]),
                                    float(t["ease_factor"]),
                                    today_d,
                                )
                                st.session_state.voice_commit_results = [
                                    f"⚡ 1タップ記録: [{t['subject']}] {t['topic']}（Good → 次回 {next_rev}）"
                                ]
                                st.rerun()
                    if len(due_tasks) > 12:
                        st.caption(f"ほか {len(due_tasks) - 12} 件（カレンダーで全件確認できます）")

# --- タブ1: 📅 カレンダー ---
with tab1:
    if tab1.open:
        st.header("📅 学習カレンダー")

        cal_ctl_l, cal_ctl_r = st.columns([1, 1], vertical_alignment="center")
        with cal_ctl_l:
            cal_mode = st.segmented_control(
                "種類",
                ["📅 予定", "✅ 実績"],
                default="📅 予定",
                key="cal_mode_seg",
                label_visibility="collapsed",
            ) or "📅 予定"
        with cal_ctl_r:
            cal_view_choice = st.segmented_control(
                "表示形式",
                ["📱 リスト（スマホ推奨）", "🗓️ 月カレンダー"],
                default="📱 リスト（スマホ推奨）",
                key="cal_view_seg",
                label_visibility="collapsed",
            ) or "📱 リスト（スマホ推奨）"

        is_list_view = cal_view_choice == "📱 リスト（スマホ推奨）"
        cal_initial_view = "listWeek" if is_list_view else "dayGridMonth"
        cal_view_key = "list" if is_list_view else "month"

        mobile_fc_css = """
            .fc-event-title {
                font-weight: normal;
                font-size: 0.85em;
                overflow: hidden;
                text-overflow: ellipsis;
                white-space: nowrap;
            }
            .fc-list-event-title {
                white-space: normal !important;
                word-break: break-word;
                font-size: 0.92em;
            }
            @media (max-width: 640px) {
                .fc .fc-toolbar {
                    flex-wrap: wrap;
                    gap: 6px;
                    margin-bottom: 0.6em !important;
                }
                .fc .fc-toolbar-title {
                    font-size: 1.05em !important;
                }
                .fc .fc-button {
                    padding: 0.3em 0.55em !important;
                    font-size: 0.8em !important;
                }
                .fc .fc-daygrid-day-number {
                    font-size: 0.78em !important;
                    padding: 2px 4px !important;
                }
                .fc-event-title {
                    font-size: 0.72em !important;
                }
            }
        """

        if cal_mode == "📅 予定":
            render_reschedule_alert("cal")
            render_overload_alert("cal")

            df = pd.DataFrame(get_db_snapshot()["tasks"])

            subject_color_map = get_subject_color_map()
            events = []
            if not df.empty:
                title_limit = 42 if is_list_view else 18
                for index, row in df.iterrows():
                    color = subject_color_map.get(row['subject']) or _default_color_for_subject(row['subject'], index)

                    icon = "🔄" if row.get('is_review', 0) == 1 else "🆕"
                    memo_val = str(row['memo']).strip() if 'memo' in row and pd.notna(row['memo']) else ""
                    memo_mark = "📝" if memo_val else ""
                    topic_str = str(row['topic'])
                    display_topic = topic_str[:title_limit] + "..." if len(topic_str) > title_limit else topic_str
                    start_str = row['next_review'].strftime('%Y-%m-%d') if not isinstance(row['next_review'], str) else row['next_review']

                    events.append({
                        "title": f"{icon}{memo_mark} {row['subject']}: {display_topic}",
                        "start": start_str,
                        "backgroundColor": color,
                        "borderColor": color,
                        "extendedProps": {
                            "task_id": row['id'],
                            "subject": row['subject'],
                            "topic": row['topic'],
                            "interval": row['interval'],
                            "ease_factor": row['ease_factor'],
                            "is_review": row.get('is_review', 0),
                            "start_date": start_str,
                            "memo": memo_val,
                            "importance": str(row['importance']).strip() if 'importance' in row and pd.notna(row['importance']) and str(row['importance']).strip() else "B",
                        }
                    })

            calendar_options = {
                "headerToolbar": {
                    "left": "prev,next today",
                    "center": "title",
                    "right": "listWeek,dayGridMonth",
                },
                "initialView": cal_initial_view,
                "locale": "ja",
                "selectable": True,
                "height": 560 if is_list_view else 760,
                "dayMaxEvents": 3,
            }

            if tab1.open:
                state = calendar(
                    events=events,
                    options=calendar_options,
                    custom_css=mobile_fc_css,
                    key=f"study_calendar_{cal_view_key}",
                )

                if state and state.get("eventClick"):
                    clicked_event = state["eventClick"]["event"]
                    props = clicked_event["extendedProps"]
                    task_detail_dialog(props)

        else:
            st.caption("🟢Easy / 🔵Good / 🟠Hard / 🔴Again（タップで詳細表示）")

            _hist_rows_cal = list(reversed(get_db_snapshot()["history"]))
            df_history = pd.DataFrame(_hist_rows_cal)
            all_data = pd.DataFrame(get_db_snapshot()["tasks"])
            if not all_data.empty:
                all_data = all_data[['id', 'topic']]

            if df_history.empty:
                st.info("まだ学習履歴がありません。")
            else:
                if not all_data.empty:
                    df_merged = pd.merge(
                        df_history,
                        all_data.rename(columns={'id': 't_id'}),
                        left_on='task_id',
                        right_on='t_id',
                        how='left'
                    )
                    df_merged['topic'] = df_merged['topic'].fillna("（削除済みまたは不明）")
                else:
                    df_merged = df_history.copy()
                    df_merged['topic'] = "（詳細なし）"

                feedback_styles = {
                    'Easy':    ('#2ecc71', '🤩'),
                    'Good':    ('#3498db', '😊'),
                    'Hard':    ('#f39c12', '😐'),
                    'Again':   ('#e74c3c', '😣'),
                    'Initial': ('#95a5a6', '📝')
                }

                history_events = []
                hist_title_limit = 38 if is_list_view else 12
                for _, row in df_merged.iterrows():
                    fb = row['feedback']
                    bg_color, icon = feedback_styles.get(fb, ('#95a5a6', '✅'))

                    rev_date = row['reviewed_date']
                    start_str = rev_date.strftime('%Y-%m-%d') if not isinstance(rev_date, str) else rev_date[:10]

                    topic_str = str(row['topic'])
                    display_topic = topic_str[:hist_title_limit] + "..." if len(topic_str) > hist_title_limit else topic_str

                    history_events.append({
                        "title": f"{icon} {row['subject']}: {display_topic}",
                        "start": start_str,
                        "backgroundColor": bg_color,
                        "borderColor": bg_color,
                        "extendedProps": {
                            "history_id": int(row['id']),
                            "subject": row['subject'],
                            "topic": topic_str,
                            "feedback": fb,
                            "reviewed_date": start_str
                        }
                    })

                hist_cal_options = {
                    "headerToolbar": {
                        "left": "prev,next today",
                        "center": "title",
                        "right": "listWeek,dayGridMonth",
                    },
                    "initialView": cal_initial_view,
                    "locale": "ja",
                    "height": 540 if is_list_view else 640,
                    "dayMaxEvents": 3,
                }

                if tab1.open:
                    hist_state = calendar(
                        events=history_events,
                        options=hist_cal_options,
                        custom_css=mobile_fc_css,
                        key=f"history_calendar_{cal_view_key}",
                    )

                    if hist_state and hist_state.get("eventClick"):
                        p = hist_state["eventClick"]["event"]["extendedProps"]
                        history_detail_dialog(p)
                
# --- タブ2: 📝 タスク追加・逆算 ---
with tab2:
    if tab2.open:
        st.header("📝 新規タスクの追加・逆算スケジュール生成")
        st.write("単発のタスクを登録するか、問題数などを目標日から逆算して自動配分します。")
    
        task_type = st.radio("登録タイプを選択", ["🎯 複数タスクを目標日から逆算して自動配分", "📌 単発タスクを個別登録"], horizontal=True)
    
        st.divider()

        if task_type == "🎯 複数タスクを目標日から逆算して自動配分":
            st.subheader("目標逆算スケジュールの生成")
        
            with st.form("bulk_task_form", clear_on_submit=True):
                col1, col2 = st.columns(2)
                with col1:
                    bulk_subject = st.selectbox("科目", get_subject_options())
                    bulk_base_name = st.text_input("タスクの基本名 (例: テキスト, 短答問題集)", "テキスト")
                    bulk_importance = st.selectbox("重要度", IMPORTANCE_LEVELS, index=1, format_func=lambda x: IMPORTANCE_BADGES[x], key="bulk_imp_sel")
                
                    c1, c2 = st.columns(2)
                    with c1:
                        bulk_total = st.number_input("全体の量(章・回数)", min_value=1, value=1)
                    with c2:
                        completed_count_raw = st.number_input("うち学習済みの数", min_value=0, value=0)
                
                with col2:
                    start_date_bulk = st.date_input("開始日（未学習分を着手する日）", value=datetime.now().date())
                    default_target_bulk = datetime.now().date() + timedelta(days=90)
                    target_date_bulk = st.date_input("完了目標日", value=default_target_bulk)
                
                bulk_weights = render_weekday_weights([1, 1, 1, 1, 1, 3, 3], "bulk_w", inside_form=True)
            
                bulk_submitted = st.form_submit_button("逆算スケジュールを生成する", type="primary", width="stretch")
            
                if bulk_submitted:
                    completed_count = min(completed_count_raw, bulk_total)
                
                    if target_date_bulk <= start_date_bulk:
                        st.error("エラー：完了目標日は開始日より後にしてください。")
                    elif sum(bulk_weights) == 0 and (bulk_total - completed_count) > 0:
                        st.error("エラー：すべてのウェイトを0にすることはできません。")
                    else:
                        conn = db.get_connection(DB_PATH)
                        c = conn.cursor()
                        db_tasks = []
                        today_str = datetime.now().strftime('%Y-%m-%d')
                    
                        for i in range(completed_count):
                            topic_name = f"{bulk_base_name} - 第{i+1}回"
                            db_tasks.append((bulk_subject, topic_name, today_str, 1, 2.5, 1, bulk_importance))
                    
                        remaining_count = bulk_total - completed_count
                        if remaining_count > 0:
                            slots = []
                            current_date = start_date_bulk
                            while current_date <= target_date_bulk:
                                weight = bulk_weights[current_date.weekday()]
                                slots.extend([current_date] * weight)
                                current_date += timedelta(days=1)
                            if not slots: slots = [start_date_bulk]
                        
                            for j in range(remaining_count):
                                topic_index = completed_count + j
                                if remaining_count > 1:
                                    slot_index = int((j / (remaining_count - 1)) * (len(slots) - 1))
                                else:
                                    slot_index = 0
                                
                                assigned_date = slots[slot_index]
                                topic_name = f"{bulk_base_name} - 第{topic_index+1}回"
                                db_tasks.append((bulk_subject, topic_name, assigned_date.strftime('%Y-%m-%d'), 1, 2.5, 0, bulk_importance))
                            
                        c.executemany('INSERT INTO tasks (subject, topic, next_review, interval, ease_factor, is_review, importance) VALUES (?, ?, ?, ?, ?, ?, ?)', db_tasks)
                        conn.commit()
                        conn.close()
                        invalidate_app_cache()
                    
                        if completed_count_raw > bulk_total:
                            st.warning(f"※学習済みの数が全体の量を超えていたため、自動的に「{bulk_total}」件として処理しました。")
                    
                        st.success(f"【登録完了】学習済み {completed_count} 件を復習に回し、未学習 {remaining_count} 件を目標日まで割り振りました！")

        else:
            st.subheader("単発タスクの個別登録")
            with st.form("single_task_form", clear_on_submit=True):
                s_c1, s_c2 = st.columns([2, 1])
                with s_c1:
                    single_subject = st.selectbox("科目", get_subject_options())
                with s_c2:
                    single_importance = st.selectbox("重要度", IMPORTANCE_LEVELS, index=1, format_func=lambda x: IMPORTANCE_BADGES[x], key="single_imp_sel")
                single_topic = st.text_input("学習項目 (例: 第3回 模試の復習)")
                single_date = st.date_input("実行予定日", value=datetime.now().date())
                single_status = st.radio("現在の状態", ["🆕 新規着手", "🔄 すでに学習済み（復習として追加）"], horizontal=True)
                single_memo = st.text_area(
                    "📝 間違い・注意点メモ（任意・改行OK）",
                    placeholder="例:\n・計算過程の符号ミスに注意\n・税効果の繰延税金資産を忘れない",
                    height=96,
                )
            
                submitted = st.form_submit_button("登録する", type="primary", width="stretch")
                if submitted and single_topic:
                    is_rev = 1 if single_status == "🔄 すでに学習済み（復習として追加）" else 0
                    add_single_task(single_subject, single_topic, single_date.strftime('%Y-%m-%d'), is_review=is_rev, memo=single_memo, importance=single_importance)
                    st.success(f"【登録完了】「{single_subject} - {single_topic}」（重要度 {single_importance}）を {single_date.strftime('%Y-%m-%d')} の予定として登録しました！")

# --- タブ: 🔗 ronsho連携（親タスク集約インポート） ---
with tab_ronsho:
    if tab_ronsho.open:
        st.header("🔗 ronsho-app 連携（親タスクへ集約）")
        st.caption(
            "論証1問ごとに細かいタスクを増やさず、既存の親タスク（科目×論点）の「📝 ひとこと間違いメモ」へ要注意問題を集約して反映します。"
        )

        if st.session_state.ronsho_commit_results:
            with st.container(border=True):
                st.success(f"✅ {len(st.session_state.ronsho_commit_results)} 論点を親タスクへ反映しました！")
                for line in st.session_state.ronsho_commit_results:
                    st.write(f"- {line}")
            st.session_state.ronsho_commit_results = []

        saved_ronsho_links = get_saved_ronsho_links()

        src_mode = st.segmented_control(
            "読み込み元",
            ["📥 受信ボックス", "📜 処理済み履歴", "📂 JSONアップロード"],
            default="📥 受信ボックス",
            key="ronsho_src_mode",
            label_visibility="collapsed",
        ) or "📥 受信ボックス"

        loaded_payload = None
        active_inbox_entry = None
        session_key_suffix = "none"

        def _fmt_session_entry(ent):
            d = ent.get("payload") or {}
            src_icon = "☁️" if str(ent.get("source", "")).startswith("db") else "💻"
            return f"{src_icon} {d.get('sessionDate', '')} ｜ 全{d.get('totalCount', '?')}問（要復習 {d.get('failedCount', '?')}問） — {ent.get('name', '')}"

        if src_mode == "📥 受信ボックス":
            if not pending_ronsho_entries:
                st.info(
                    "未処理の演習結果はありません。`ronsho-app` の演習結果画面（サマリー）で **「復習アプリへ送る（親タスクに集約）」** を押すと、ここに自動で届きます。（過去に反映したデータを見直したい場合は上の「📜 処理済み履歴」から開けます）"
                )
            else:
                sel_col, act_col = st.columns([3, 1], vertical_alignment="bottom")
                with sel_col:
                    active_inbox_entry = st.selectbox(
                        f"未処理の演習セッション（{len(pending_ronsho_entries)}件）",
                        pending_ronsho_entries,
                        format_func=_fmt_session_entry,
                        key="ronsho_inbox_select",
                    )
                with act_col:
                    if active_inbox_entry and st.button("スキップ（既読にする）", key="ronsho_skip_btn", width="stretch"):
                        rb.archive_entry(active_inbox_entry, DB_PATH)
                        invalidate_app_cache()
                        st.rerun()

                if active_inbox_entry:
                    loaded_payload = active_inbox_entry.get("payload")
                    session_key_suffix = str(active_inbox_entry.get("key", "entry"))
        elif src_mode == "📜 処理済み履歴":
            archived_entries = get_archived_ronsho_entries()
            if not archived_entries:
                st.info("処理済みの受信履歴はまだありません。")
            else:
                sel_arch = st.selectbox(
                    f"過去の処理済みセッション（直近 {len(archived_entries)}件・再確認や再反映ができます）",
                    archived_entries,
                    format_func=_fmt_session_entry,
                    key="ronsho_arch_select",
                )
                if sel_arch:
                    loaded_payload = sel_arch.get("payload")
                    session_key_suffix = str(sel_arch.get("key", "arch"))
        else:
            up_json = st.file_uploader(
                "ronsho-app から保存した JSON ファイルを選択",
                type=["json"],
                key="ronsho_json_uploader",
            )
            if up_json is not None:
                try:
                    raw_b = up_json.getvalue()
                    loaded_payload = rb.load_session_bytes(raw_b)
                    session_key_suffix = f"up_{len(raw_b)}_{hash(raw_b[:256])}"
                except Exception as e:
                    st.error(f"JSONファイルの読み込みに失敗しました: {e}")

        if loaded_payload is not None:
            groups = rb.aggregate_session_by_topic(
                loaded_payload,
                all_tasks_records,
                subject_options,
                saved_links=saved_ronsho_links,
            )
            if not groups:
                st.warning("取り込める演習レコードが含まれていませんでした。")
            else:
                rm1, rm2 = compact_columns(2, gap="small")
                with rm1:
                    st.metric("演習問題数", f"{loaded_payload.get('totalCount', 0)} 問")
                with rm2:
                    st.metric("合格", f"{loaded_payload.get('passedCount', 0)} 問")
                rm3, rm4 = compact_columns(2, gap="small")
                with rm3:
                    st.metric("要復習", f"{loaded_payload.get('failedCount', 0)} 問")
                with rm4:
                    st.metric("集約後の親論点", f"{len(groups)} 論点")

                st.divider()
                st.subheader("🎯 親タスクへの集約プレビュー")
                st.caption("デフォルトでは「要復習あり」の論点のみチェック済みです。紐づける親タスクと反映方法を確認して一括反映してください。")

                parent_task_ids = [int(t["id"]) for t in all_tasks_records]
                parent_label_map = {
                    int(t["id"]): f"[{t['subject']}] {t['topic']}（予定: {str(t['next_review'])[:10]}）"
                    for t in all_tasks_records
                }

                ronsho_plan = []
                for gi, grp in enumerate(groups):
                    gkey = f"{session_key_suffix}_{gi}"
                    has_fail = grp["failed_count"] > 0

                    with st.container(border=True):
                        h1, h2 = st.columns([2, 3])
                        with h1:
                            do_apply = st.checkbox(
                                f"反映する：[{grp['mapped_subject']}] {grp['topic']}",
                                value=has_fail,
                                key=f"rn_en_{gkey}",
                            )
                        with h2:
                            badge = f"🔴 要復習 {grp['failed_count']}/{grp['total_count']}問" if has_fail else f"🟢 全{grp['total_count']}問合格"
                            st.caption(f"{badge} ・ 平均 {grp['avg_score']}点 ・ {grp['match_note']}")

                        with st.expander(f"詳細内訳（{grp['total_count']}問）を見る", expanded=False):
                            for rec in grp["records"]:
                                qno = f"No.{rec['questionNo']} " if rec.get("questionNo") else ""
                                mark = "✅" if rec.get("passed") else "❌"
                                miss = " / 抜け: " + "・".join(rec.get("missingKeywords", [])) if rec.get("missingKeywords") else ""
                                st.write(f"- {mark} **{qno}{rec.get('score', 0)}点** ({rec.get('examRank', '-')}) {str(rec.get('question', ''))[:50]}{miss}")

                        mode_opts = [
                            "📝 既存親タスクにメモ追記のみ",
                            "🔄 既存親タスクにメモ追記＋復習記録",
                            "📌 親タスクを新規作成",
                        ]
                        # 5問以上まとめて回した親タスクはデフォルトで「＋復習記録（1件だけ）」、4問以下のスキマ演習は「メモ追記のみ」
                        if not parent_task_ids:
                            default_mode_idx = 2
                        elif grp["total_count"] >= 5:
                            default_mode_idx = 1
                        else:
                            default_mode_idx = 0

                        chosen_mode = st.segmented_control(
                            "反映方法（5問以上は＋復習記録・4問以下はメモのみが既定）",
                            mode_opts,
                            default=mode_opts[default_mode_idx],
                            key=f"rn_mode_{gkey}",
                        ) or mode_opts[default_mode_idx]

                        target_tid = None
                        new_subj = grp["mapped_subject"]
                        new_topic = grp["topic"]

                        if chosen_mode != "📌 親タスクを新規作成":
                            if parent_task_ids:
                                matched_tid = grp["matched_task_id"]
                                t_idx = parent_task_ids.index(matched_tid) if matched_tid in parent_task_ids else 0
                                target_tid = st.selectbox(
                                    "紐づける親タスク（既存）",
                                    parent_task_ids,
                                    index=t_idx,
                                    format_func=lambda tid: parent_label_map[tid],
                                    key=f"rn_tid_{gkey}",
                                )
                                existing_parent_memo = str(tasks_by_id[target_tid].get("memo") or "").strip()
                                if existing_parent_memo:
                                    st.info(format_memo_markdown(existing_parent_memo, "現在の親タスクメモ（既存メモを残しつつ ronsho 箇所のみ最新化）"))
                            else:
                                st.warning("既存タスクがないため「📌 親タスクを新規作成」を選んでください。")
                        else:
                            nc1, nc2 = st.columns([1, 2])
                            with nc1:
                                s_idx = subject_options.index(new_subj) if new_subj in subject_options else len(subject_options) - 1
                                new_subj = st.selectbox("科目", subject_options, index=s_idx, key=f"rn_ns_{gkey}")
                            with nc2:
                                new_topic = st.text_input("親タスク名（論点）", value=new_topic, key=f"rn_nt_{gkey}")

                        chosen_fb = grp["suggested_feedback"]
                        if chosen_mode == "🔄 既存親タスクにメモ追記＋復習記録":
                            chosen_fb = st.segmented_control(
                                "親タスクの理解度評価（次回間隔を更新）",
                                va.FEEDBACK_VALUES,
                                default=chosen_fb if chosen_fb in va.FEEDBACK_VALUES else "Hard",
                                key=f"rn_fb_{gkey}",
                            ) or "Hard"

                        memo_line = st.text_area(
                            "📝 親タスクへ追記するメモ（編集・改行可）",
                            value=grp["suggested_memo"],
                            height=84,
                            key=f"rn_memo_{gkey}",
                        )

                        ronsho_plan.append({
                            "enabled": do_apply,
                            "mode": chosen_mode,
                            "task_id": target_tid,
                            "new_subject": new_subj,
                            "new_topic": new_topic.strip(),
                            "feedback": chosen_fb,
                            "memo_line": memo_line.strip(),
                            "session_date": grp["session_date"],
                            "link_keys": grp.get("link_keys") or [],
                        })

                remember_links = st.checkbox(
                    "📌 今回選んだ「ronshoの章 → 親タスク」の紐づけを自動記憶する（次回から100%自動振り分け）",
                    value=True,
                    key=f"rn_remember_links_{session_key_suffix}",
                )

                selected_plan = [p for p in ronsho_plan if p["enabled"]]
                if st.button(
                    f"✅ 選択した {len(selected_plan)} 親タスクへまとめて反映する",
                    type="primary",
                    disabled=len(selected_plan) == 0,
                    width="stretch",
                    key=f"rn_commit_{session_key_suffix}",
                ):
                    summary_lines = []
                    updated_links = dict(saved_ronsho_links)
                    links_changed = False
                    # Deduplicate by target task_id so the same parent task is NEVER recorded multiple times in one import!
                    existing_by_tid = {}
                    new_items = []
                    fb_severity = {"Again": 0, "Hard": 1, "Good": 2, "Easy": 3}

                    for item in selected_plan:
                        if item["mode"] == "📌 親タスクを新規作成":
                            new_items.append(item)
                        elif item["task_id"] is not None:
                            tid = int(item["task_id"])
                            if remember_links:
                                for lk in item.get("link_keys") or []:
                                    if updated_links.get(lk) != tid:
                                        updated_links[lk] = tid
                                        links_changed = True
                            if tid not in existing_by_tid:
                                existing_by_tid[tid] = {
                                    "task_id": tid,
                                    "do_review": item["mode"] == "🔄 既存親タスクにメモ追記＋復習記録",
                                    "feedback": item["feedback"],
                                    "memo_lines": [item["memo_line"]] if item["memo_line"] else [],
                                    "session_date": item["session_date"],
                                }
                            else:
                                agg = existing_by_tid[tid]
                                if item["mode"] == "🔄 既存親タスクにメモ追記＋復習記録":
                                    if not agg["do_review"] or fb_severity.get(item["feedback"], 2) < fb_severity.get(agg["feedback"], 2):
                                        agg["feedback"] = item["feedback"]
                                    agg["do_review"] = True
                                if item["memo_line"]:
                                    agg["memo_lines"].append(item["memo_line"])

                    for tid, agg in existing_by_tid.items():
                        try:
                            rev_dt = datetime.strptime(agg["session_date"], "%Y-%m-%d").date()
                        except ValueError:
                            rev_dt = datetime.now().date()
                        t_info = tasks_by_id.get(tid)
                        if not t_info:
                            continue
                        combined_ronsho_memo = "\n".join(agg["memo_lines"]).strip()
                        merged = rb.merge_ronsho_memo(t_info.get("memo", ""), combined_ronsho_memo)
                        if agg["do_review"]:
                            nxt = update_task(
                                tid,
                                agg["feedback"],
                                int(t_info["interval"]),
                                float(t_info["ease_factor"]),
                                reviewed_date=rev_dt,
                                memo=merged,
                            )
                            summary_lines.append(
                                f"🔄 メモ＋復習（1件に集約）: [{t_info['subject']}] {t_info['topic']}（{agg['feedback']} → 次回 {nxt}）"
                            )
                        else:
                            update_task_memo(tid, merged)
                            summary_lines.append(
                                f"📝 メモ更新のみ: [{t_info['subject']}] {t_info['topic']}"
                            )

                    for item in new_items:
                        if not item["new_topic"]:
                            continue
                        try:
                            rev_dt = datetime.strptime(item["session_date"], "%Y-%m-%d").date()
                        except ValueError:
                            rev_dt = datetime.now().date()
                        new_tid, nxt = add_and_review_task(
                            item["new_subject"],
                            item["new_topic"],
                            item["feedback"],
                            reviewed_date=rev_dt,
                            memo=item["memo_line"],
                        )
                        if remember_links and new_tid is not None:
                            for lk in item.get("link_keys") or []:
                                updated_links[lk] = int(new_tid)
                                links_changed = True
                        summary_lines.append(
                            f"📌 新規親タスク: [{item['new_subject']}] {item['new_topic']}（{item['feedback']} → 次回 {nxt}）"
                        )

                    if links_changed:
                        save_ronsho_links(updated_links)

                    if active_inbox_entry is not None:
                        rb.archive_entry(active_inbox_entry, DB_PATH)
                        invalidate_app_cache()

                    st.session_state.ronsho_commit_results = summary_lines
                    st.rerun()

        st.divider()
        with st.expander(f"📌 記憶済みの紐づけルール（{len(saved_ronsho_links)}件）", expanded=False):
            if not saved_ronsho_links:
                st.caption("まだ記憶された紐づけはありません。上で親タスクを選んで反映すると自動で記憶されます。")
            else:
                st.caption("次回から ronsho-app の該当章・論点はここで記憶された親タスクへ確実に自動振り分けされます。")
                for lkey, ltid in list(saved_ronsho_links.items()):
                    t_meta = tasks_by_id.get(int(ltid))
                    target_disp = f"[{t_meta['subject']}] {t_meta['topic']}" if t_meta else f"（削除済みタスク ID:{ltid}）"
                    lc1, lc2 = compact_columns([4, 1], vertical_alignment="center")
                    with lc1:
                        st.markdown(f"`{lkey}` → **{target_disp}**")
                    with lc2:
                        if st.button("解除", key=f"del_rlink_{hash(lkey)}", width="stretch"):
                            new_links = {k: v for k, v in saved_ronsho_links.items() if k != lkey}
                            save_ronsho_links(new_links)
                            st.rerun()
                
# --- タブ3: 📂 Excel取り込み ---
with tab3:
    if tab3.open:
        st.header("📂 教材リスト(Excel)の一括スケジュール化")
        st.write("科目のタスクリストを読み込み、曜日ごとの学習ウェイトを考慮して期間内に自動配分します。")
    
        if 'uploader_key' not in st.session_state:
            st.session_state.uploader_key = 0
        if 'success_msg' not in st.session_state:
            st.session_state.success_msg = None

        if st.session_state.success_msg:
            st.success(st.session_state.success_msg)
            st.session_state.success_msg = None 

        uploaded_file = st.file_uploader("タスクリストのExcelファイルをアップロード", type=["xlsx", "xls"], key=f"uploader_{st.session_state.uploader_key}")
    
        st.subheader("1. スケジュールの期間設定")
        col1, col2, col3 = st.columns(3)
        with col1:
            start_date_excel = st.date_input("開始日（着手開始）", value=datetime.now().date())
        with col2:
            default_target = datetime.now().date() + timedelta(days=90)
            target_date_excel = st.date_input("1周完了の目標日", value=default_target)
        with col3:
            default_exam = exam_date if exam_date else (datetime.now().date() + timedelta(days=200))
            exam_date_input = st.date_input("🏆 最終試験日 (本番)", value=default_exam)
        
        st.subheader("2. 曜日ごとの学習ウェイト（比重）設定")
        day_weights = render_weekday_weights([1, 1, 1, 1, 1, 3, 3], "excel_w")

        if uploaded_file is not None:
            try:
                df_import = pd.read_excel(uploaded_file)
                st.dataframe(df_import.head(3), width="stretch")
            
                if st.button("この設定でスケジュールを生成する", type="primary", width="stretch"):
                    if target_date_excel <= start_date_excel:
                        st.error("エラー：1周完了の目標日は開始日より後にしてください。")
                    elif sum(day_weights) == 0:
                        st.error("エラー：すべてのウェイトを0にすることはできません。")
                    else:
                        conn = db.get_connection(DB_PATH)
                        c = conn.cursor()
                        c.execute("REPLACE INTO settings (key, value) VALUES ('exam_date', ?)", (exam_date_input.strftime('%Y-%m-%d'),))
                        conn.commit()
                        conn.close()
                        invalidate_app_cache()

                        added_count, days_used = import_excel_schedule(df_import, start_date_excel, target_date_excel, day_weights)
                    
                        if added_count > 0:
                            st.session_state.success_msg = f"✅ 合計 {added_count} 個のタスクを割り振りました！"
                            st.session_state.uploader_key += 1 
                            st.rerun()
                        else:
                            st.warning("有効なタスクが見つかりませんでした。")
            except Exception as e:
                st.error(f"エラーが発生しました: {e}")

# --- タブ4: ダッシュボード（グラフ化） ---
with tab4:
    if tab4.open:
        st.header("📊 学習ダッシュボード")
    
        # スマート・リスケジュールアラート & 過密日アラート
        render_reschedule_alert("dash")
        render_overload_alert("dash")
    
        _snap_dash = get_db_snapshot()
        df = pd.DataFrame(_snap_dash["tasks"])
        df_hist_dash = pd.DataFrame(_snap_dash["history"])

        # --- 習慣ストリーク・ヒートマップ・週次ふりかえり ---
        today_date = datetime.now().date()
        today_str = today_date.strftime('%Y-%m-%d')

        hist_dates_parsed = []
        if not df_hist_dash.empty:
            df_hist_dash['rev_dt'] = pd.to_datetime(df_hist_dash['reviewed_date'], errors='coerce')
            df_hist_valid = df_hist_dash.dropna(subset=['rev_dt']).copy()
            df_hist_valid['rev_date'] = df_hist_valid['rev_dt'].dt.date
            hist_dates_parsed = df_hist_valid['rev_date'].tolist()
        else:
            df_hist_valid = pd.DataFrame(columns=['reviewed_date', 'subject', 'feedback', 'rev_date'])

        cur_streak, max_streak = compute_study_streaks(hist_dates_parsed, today=today_date)
        week_start = today_date - timedelta(days=6)
        prev_week_start = today_date - timedelta(days=13)
        prev_week_end = today_date - timedelta(days=7)

        this_week_df = df_hist_valid[(df_hist_valid['rev_date'] >= week_start) & (df_hist_valid['rev_date'] <= today_date)] if not df_hist_valid.empty else df_hist_valid
        prev_week_df = df_hist_valid[(df_hist_valid['rev_date'] >= prev_week_start) & (df_hist_valid['rev_date'] <= prev_week_end)] if not df_hist_valid.empty else df_hist_valid
        this_week_cnt = len(this_week_df)
        prev_week_cnt = len(prev_week_df)
        week_delta = this_week_cnt - prev_week_cnt

        st.subheader("🗓️ 学習習慣・ストリーク＆週次ふりかえり")
        hm_m1, hm_m2, hm_m3 = compact_columns(3, gap="small")
        with hm_m1:
            st.metric("🔥 連続学習", f"{cur_streak} 日", f"最長 {max_streak}日", delta_color="off")
        with hm_m2:
            st.metric("📅 7日間", f"{this_week_cnt} 件", f"前週比 {week_delta:+d}")
        with hm_m3:
            active_days_7 = this_week_df['rev_date'].nunique() if not this_week_df.empty else 0
            st.metric("✅ 今週日数", f"{active_days_7}/7 日")

        # GitHub風 学習ヒートマップ（直近16週間）
        start_heat = today_date - timedelta(days=today_date.weekday() + 15 * 7)
        counts_by_day = df_hist_valid.groupby('rev_date').size().to_dict() if not df_hist_valid.empty else {}
        weekday_labels = ["月", "火", "水", "木", "金", "土", "日"]
        heat_rows = []
        cur_d = start_heat
        while cur_d <= today_date:
            week_idx = (cur_d - start_heat).days // 7
            week_monday = start_heat + timedelta(days=week_idx * 7)
            cnt = int(counts_by_day.get(cur_d, 0))
            heat_rows.append({
                "週": week_monday.strftime("%m/%d"),
                "week_idx": week_idx,
                "曜日": weekday_labels[cur_d.weekday()],
                "日付": cur_d.strftime("%Y-%m-%d"),
                "件数": cnt,
            })
            cur_d += timedelta(days=1)

        heat_df = pd.DataFrame(heat_rows)
        if not heat_df.empty:
            week_order = heat_df.sort_values("week_idx")["週"].unique().tolist()
            heat_chart = (
                alt.Chart(heat_df)
                .mark_rect(cornerRadius=3, stroke="#ffffff", strokeWidth=1.5)
                .encode(
                    x=alt.X("週:O", sort=week_order, title=None, axis=alt.Axis(labelAngle=-45, labelOverlap=True)),
                    y=alt.Y("曜日:O", sort=weekday_labels, title=None),
                    color=alt.Color(
                        "件数:Q",
                        scale=alt.Scale(
                            domain=[0, 1, 3, 6, 10],
                            range=["#ebedf0", "#9be9a8", "#40c463", "#30a14e", "#216e39"],
                            clamp=True,
                        ),
                        legend=alt.Legend(title="件数", orient="bottom"),
                    ),
                    tooltip=[
                        alt.Tooltip("日付:N", title="日付"),
                        alt.Tooltip("曜日:N", title="曜日"),
                        alt.Tooltip("件数:Q", title="学習件数"),
                    ],
                )
                .properties(height=180)
            )
            st.altair_chart(heat_chart, width="stretch")

        # 週次ふりかえりカード
        wk_c1, wk_c2 = st.columns(2)
        with wk_c1:
            with st.container(border=True):
                st.write("**🏆 今週よく進んだ科目（直近7日間）**")
                if this_week_df.empty:
                    st.caption("直近7日間の学習履歴がまだありません。")
                else:
                    subj_counts_7 = this_week_df.groupby('subject').size().sort_values(ascending=False)
                    for subj_name, cnt in subj_counts_7.head(4).items():
                        good_easy = len(this_week_df[(this_week_df['subject'] == subj_name) & (this_week_df['feedback'].isin(['Good', 'Easy']))])
                        rate = (good_easy / cnt * 100) if cnt > 0 else 0
                        st.write(f"- **{subj_name}**: {cnt} 件（Good/Easy率 {rate:.0f}%）")

        with wk_c2:
            with st.container(border=True):
                st.write("**👀 そろそろ触れたい科目（直近7日間 未実施）**")
                active_task_subjects = sorted(df['subject'].dropna().unique().tolist()) if not df.empty else []
                touched_7 = set(this_week_df['subject'].dropna().unique().tolist()) if not this_week_df.empty else set()
                neglected = [s for s in active_task_subjects if s not in touched_7]
                if not active_task_subjects:
                    st.caption("タスクが登録されると自動で分析します。")
                elif not neglected:
                    st.success("🎉 すべての登録科目に今週しっかり触れられています！")
                else:
                    last_touched_map = (
                        df_hist_valid.groupby('subject')['rev_date'].max().to_dict()
                        if not df_hist_valid.empty
                        else {}
                    )
                    for subj_name in neglected[:5]:
                        last_dt = last_touched_map.get(subj_name)
                        if last_dt:
                            gap = (today_date - last_dt).days
                            st.write(f"- **{subj_name}**（最終学習: {gap}日前 / {last_dt.strftime('%m/%d')}）")
                        else:
                            st.write(f"- **{subj_name}**（まだ復習履歴なし）")

        st.divider()

        if df.empty:
            st.info("データがありません。まずは「タスク追加」から学習計画を登録してください。")
        else:
        
            total_tasks = len(df)
            reviewed_tasks = len(df[df['is_review'] == 1])
            learning_rate = (reviewed_tasks / total_tasks * 100) if total_tasks > 0 else 0
        
            retention_tasks = len(df[(df['is_review'] == 1) & (df['interval'] >= 15)])
            retention_rate = (retention_tasks / reviewed_tasks * 100) if reviewed_tasks > 0 else 0
        
            debt_df = df[df['next_review'].astype(str).str[:10] < today_str].copy()
        
            total_debt_tasks = len(debt_df)
            total_debt_days = 0
            if not debt_df.empty:
                today_pd = pd.to_datetime(today_str)
                debt_df['next_review_dt'] = pd.to_datetime(debt_df['next_review'])
                debt_df['delay_days'] = (today_pd - debt_df['next_review_dt']).dt.days
                total_debt_days = int(debt_df['delay_days'].sum())
            
                def categorize_debt(row):
                    if row['is_review'] == 0:
                        return "🆕 新規未着手 (遅延)"
                    else:
                        days = row['delay_days']
                        if days >= 7: return "🔴 重度 (7日以上)"
                        elif days >= 3: return "🟠 中度 (3〜6日)"
                        else: return "🟡 軽度 (1〜2日)"
                    
                debt_df['debt_level'] = debt_df.apply(categorize_debt, axis=1)

            st.subheader("🔥 総合学習スコア")
            m1, m2 = compact_columns(2, gap="small")
            with m1:
                st.metric("📊 学習率", f"{learning_rate:.1f}%", f"{reviewed_tasks}/{total_tasks} 件")
            with m2:
                st.metric("🧠 定着率", f"{retention_rate:.1f}%", f"{retention_tasks} 件マスター")
            m3, m4 = compact_columns(2, gap="small")
            with m3:
                st.metric("💸 復習負債", f"{total_debt_days} 日分", f"対象 {total_debt_tasks} 件", delta_color="inverse")
            with m4:
                st.metric("🩸 沼タスク", f"{len(leech_map)} 件", "要注意" if leech_map else "なし", delta_color="inverse" if leech_map else "off")

            st.divider()

            st.subheader("🩸 沼タスク（リーチ）検知リスト")
            st.caption("Again / Hard の連続や Ease Factor 低下（≤ 1.70）で定着が伸び悩んでいる論点です。回数を重ねる前に、テキスト確認や「ひとこと間違いメモ」の書き直しで突破するのが効果的です。")
            if not leech_map:
                st.success("🎉 現在、沼にハマっているタスクはありません！")
            else:
                leech_list = sorted(
                    leech_map.values(),
                    key=lambda x: (IMPORTANCE_RANK.get(str(x["task"].get("importance") or "B"), 1), float(x["task"].get("ease_factor") or 2.5), -x["again_count"]),
                )
                for item in leech_list[:15]:
                    lt = item["task"]
                    ltid = int(lt["id"])
                    l_imp = IMPORTANCE_BADGES.get(str(lt.get("importance") or "B"), "🟡 B")
                    with st.container(border=True):
                        lc1, lc2 = st.columns([3, 2])
                        with lc1:
                            st.markdown(f"{l_imp} **[{lt['subject']}] {lt['topic']}**")
                        with lc2:
                            st.caption(f"{item['reason']} ・ 推移: {item['recent_trail']}")

                        lm1, lm2 = st.columns([3, 1], vertical_alignment="bottom")
                        with lm1:
                            updated_lm = st.text_area(
                                "突破ポイント・間違いメモ（改行OK）",
                                value=str(lt.get("memo") or ""),
                                placeholder="なぜ間違えるか・次回の突破ヒントを箇条書きなどで残しておくと定着します",
                                height=88,
                                key=f"leech_memo_{ltid}",
                            )
                        with lm2:
                            if st.button("🔄 メモ保存＆仕切り直し", key=f"leech_reset_{ltid}", width="stretch", help="メモを保存し Ease Factor を 2.3 に戻してリスタート"):
                                reset_task_ease(ltid, new_ease=2.3, new_memo=updated_lm)
                                st.success(f"「{lt['topic']}」のメモを更新し、定着度を仕切り直しました！")
                                st.rerun()

            st.divider()

            st.subheader("💸 復習負債 (Review Backlog) ダッシュボード")
            st.write("予定より遅れているタスクです。焦る必要はありませんが、重度のものや新規の遅延から順に消化していくと効率的です。")

            if debt_df.empty:
                st.success("🎉 現在、復習負債はゼロです！完璧なペースで学習できています。")
            else:
                d_col1, d_col2 = st.columns(2)
            
                with d_col1:
                    st.write("▼ 負債の重症度別 内訳")
                    level_counts = debt_df['debt_level'].value_counts().reset_index()
                    level_counts.columns = ['重症度', '件数']
                
                    level_order = ["🔴 重度 (7日以上)", "🟠 中度 (3〜6日)", "🟡 軽度 (1〜2日)", "🆕 新規未着手 (遅延)"]
                    color_map_debt = {
                        "🔴 重度 (7日以上)": "#e74c3c", 
                        "🟠 中度 (3〜6日)": "#f39c12", 
                        "🟡 軽度 (1〜2日)": "#f1c40f",
                        "🆕 新規未着手 (遅延)": "#3498db"
                    }
                
                    fig_debt_pie = px.pie(level_counts, values='件数', names='重症度', hole=0.5,
                                          color='重症度', color_discrete_map=color_map_debt,
                                          category_orders={"重症度": level_order})
                    fig_debt_pie.update_layout(
                        margin=dict(l=8, r=8, t=16, b=56),
                        legend=dict(orientation="h", yanchor="top", y=-0.08, xanchor="center", x=0.5),
                        height=320,
                    )
                    st.plotly_chart(fig_debt_pie, width="stretch", key="debt_pie_chart_app")

                with d_col2:
                    st.write("▼ 科目別の負債状況 (遅延日数合計)")
                    subj_debt = debt_df.groupby('subject')['delay_days'].sum().reset_index()
                    subj_debt = subj_debt.sort_values('delay_days', ascending=True)
                
                    fig_debt_bar = px.bar(subj_debt, x='delay_days', y='subject', orientation='h',
                                          labels={'delay_days': '遅延日数合計', 'subject': ''})
                    fig_debt_bar.update_layout(margin=dict(l=8, r=12, t=16, b=36), height=320)
                    st.plotly_chart(fig_debt_bar, width="stretch", key="debt_bar_chart_app")

                st.write("▼ 返済優先順位リスト（遅延が長く、苦手なもの順）")
                priority_debt = debt_df.sort_values(by=['delay_days', 'ease_factor'], ascending=[False, True]).head(10)
            
                display_debt = priority_debt[['subject', 'topic', 'delay_days', 'debt_level', 'ease_factor']].copy()
                display_debt.columns = ['科目', 'タスク内容', '遅延日数', 'レベル', '現在の定着度(Ease)']
            
                st.dataframe(display_debt, width="stretch", hide_index=True)

            st.divider()

            st.subheader("📈 科目別の習熟度ポートフォリオ")
        
            def categorize_phase(row):
                if row.get('is_review', 0) == 0: return "1_未着手 (インプット待ち)"
                elif row['interval'] <= 3: return "2_短期記憶 (1〜3日間隔)"
                elif row['interval'] <= 14: return "3_中期記憶 (4〜14日間隔)"
                else: return "4_長期記憶 (15日以上間隔)"
        
            df['フェーズ'] = df.apply(categorize_phase, axis=1)
            phase_df = df.groupby(['subject', 'フェーズ']).size().reset_index(name='タスク数')
        
            phase_color_map = {
                "1_未着手 (インプット待ち)": "#e0e0e0",
                "2_短期記憶 (1〜3日間隔)": "#e74c3c",
                "3_中期記憶 (4〜14日間隔)": "#f39c12",
                "4_長期記憶 (15日以上間隔)": "#3498db"
            }
        
            fig_portfolio = px.bar(
                phase_df, x='タスク数', y='subject', color='フェーズ',
                orientation='h', color_discrete_map=phase_color_map,
                category_orders={"フェーズ": list(phase_color_map.keys())},
                labels={'subject': ''}
            )
            fig_portfolio.update_layout(
                barmode='stack',
                yaxis={'categoryorder': 'total ascending'},
                margin=dict(l=8, r=12, t=16, b=72),
                legend=dict(orientation="h", yanchor="top", y=-0.16, xanchor="center", x=0.5, title=None),
                height=380,
            )
            st.plotly_chart(fig_portfolio, width="stretch", key="portfolio_chart_app")

# --- タブ: 📓 弱点ファイナルノート ---
with tab_notes:
    st.header("📓 自分専用の弱点ファイナルノート")
    st.caption("蓄積した「ひとこと間違いメモ」や ronsho 要注意・沼タスクを科目別に総まとめ。模試前や試験当日の朝に見返す自分専用チェックリストを HTML（印刷/PDF用）や Markdown で書き出せます。")

    if tab_notes.open:
        nf1, nf2 = st.columns([3, 2])
        with nf1:
            note_preset = st.segmented_control(
                "収録対象",
                ["📝 メモ付きすべて", "🩸 沼タスク＆苦手 (Ease≤2.0)", "🔴 重要度Aの弱点・メモ", "🔗 ronsho要注意付き"],
                default="📝 メモ付きすべて",
                key="final_note_preset",
            ) or "📝 メモ付きすべて"
        with nf2:
            note_query = st.text_input(
                "キーワード検索",
                placeholder="論点名やメモ内容で絞り込み...",
                type="search",
                key="final_note_search",
            )

        note_subj_sel = st.multiselect(
            "科目フィルタ（空欄ですべての科目）",
            subject_options,
            default=[],
            key="final_note_subjects",
        )

        note_tasks = []
        q_low = note_query.strip().lower()
        for t in all_tasks_records:
            tid = int(t["id"])
            memo_s = str(t.get("memo") or "").strip()
            imp_s = str(t.get("importance") or "B")
            ease_v = float(t.get("ease_factor") or 2.5)

            if note_preset == "📝 メモ付きすべて" and not memo_s:
                continue
            if note_preset == "🩸 沼タスク＆苦手 (Ease≤2.0)" and not (tid in leech_map or ease_v <= 2.0):
                continue
            if note_preset == "🔴 重要度Aの弱点・メモ" and not (imp_s == "A" and (memo_s or tid in leech_map or ease_v <= 2.2)):
                continue
            if note_preset == "🔗 ronsho要注意付き" and "【ronsho" not in memo_s:
                continue

            if note_subj_sel and str(t["subject"]) not in note_subj_sel:
                continue
            if q_low and (q_low not in str(t["topic"]).lower() and q_low not in memo_s.lower() and q_low not in str(t["subject"]).lower()):
                continue
            note_tasks.append(t)

        note_tasks.sort(key=lambda x: (str(x["subject"]), IMPORTANCE_RANK.get(str(x.get("importance") or "B"), 1), float(x.get("ease_factor") or 2.5)))

        if not note_tasks:
            st.info("現在の条件に該当するメモ・弱点タスクはまだありません。「今日の復習」や「音声で記録」「ronsho連携」でひとことメモを残すとここに自動集約されます。")
        else:
            subject_color_map_notes = get_subject_color_map()
            today_fn_str = datetime.now().strftime('%Y%m%d')
            html_note = build_final_note_html(note_tasks, leech_map, subject_color_map_notes, exam_date=exam_date)
            md_note = build_final_note_markdown(note_tasks, leech_map, exam_date=exam_date)

            dl1, dl2, dl3 = st.columns([2, 2, 1], vertical_alignment="center")
            with dl1:
                st.download_button(
                    label=f"🖨️ 印刷・PDF用ファイナルノート（HTML / {len(note_tasks)}件）",
                    data=html_note.encode("utf-8"),
                    file_name=f"final_weakness_note_{today_fn_str}.html",
                    mime="text/html",
                    type="primary",
                    width="stretch",
                )
            with dl2:
                st.download_button(
                    label=f"📄 Markdownチェックリスト（.md / {len(note_tasks)}件）",
                    data=md_note.encode("utf-8"),
                    file_name=f"final_weakness_note_{today_fn_str}.md",
                    mime="text/markdown",
                    width="stretch",
                )
            with dl3:
                st.metric("収録件数", f"{len(note_tasks)} 件")

            st.divider()

            grouped_notes = {}
            for t in note_tasks:
                grouped_notes.setdefault(str(t["subject"]), []).append(t)

            for subj_name, items in grouped_notes.items():
                st.subheader(f"{subj_name}（{len(items)} 件）")
                for t in items:
                    tid = int(t["id"])
                    imp_badge = IMPORTANCE_BADGES.get(str(t.get("importance") or "B"), "🟡 B")
                    leech_tag = f" ・ 🩸 沼 ({leech_map[tid]['recent_trail']})" if tid in leech_map else ""
                    cur_memo = str(t.get("memo") or "").strip()
                    with st.container(border=True):
                        nc1, nc2 = st.columns([3, 2])
                        with nc1:
                            st.markdown(f"{imp_badge} **{t['topic']}**")
                        with nc2:
                            st.caption(f"定着度 {float(t['ease_factor']):.2f} ・ 間隔 {int(t['interval'])}日{leech_tag}")
                        if cur_memo:
                            st.info(format_memo_markdown(cur_memo, "📝 メモ"))
                        else:
                            st.caption("（メモ未記入 — 苦手論点として収録中）")

                        with st.expander("メモ・重要度を編集", expanded=False):
                            ed_m = st.text_area("メモ（改行OK）", value=cur_memo, height=110, key=f"fn_m_{tid}")
                            ec2, ec3 = compact_columns([1, 1], vertical_alignment="bottom")
                            with ec2:
                                ed_i = st.selectbox("重要度", IMPORTANCE_LEVELS, index=IMPORTANCE_LEVELS.index(str(t.get("importance") or "B")), key=f"fn_i_{tid}")
                            with ec3:
                                if st.button("保存", type="primary", key=f"fn_save_{tid}", width="stretch"):
                                    update_task_info(tid, t["subject"], t["topic"], str(t["next_review"])[:10], new_memo=ed_m, new_importance=ed_i)
                                    st.rerun()

# --- タブ5: 🗄️ 履歴とデータ管理 ---
with tab5:
    if tab5.open:
        st.header("🗄️ 学習履歴とデータ管理")
    
        _snap_mgmt = get_db_snapshot()
        df_history = pd.DataFrame(list(reversed(_snap_mgmt["history"])))
        all_data = pd.DataFrame(_snap_mgmt["tasks"])

        with st.expander("📝 学習履歴の一覧表を見る", expanded=True):
            if not df_history.empty:
                if not all_data.empty:
                    df_merged = pd.merge(df_history, all_data[['id', 'topic']], left_on='task_id', right_on='id', how='left')
                    df_merged['topic'] = df_merged['topic'].fillna("（削除済みまたは不明）")
                else:
                    df_merged = df_history.copy()
                    df_merged['topic'] = "（詳細なし）"

                display_hist = df_merged[['reviewed_date', 'subject', 'topic', 'feedback']].copy()
                display_hist['reviewed_date'] = pd.to_datetime(display_hist['reviewed_date']).dt.strftime('%Y-%m-%d')
                display_hist.columns = ['学習日', '科目', '学習項目', '理解度評価']
                st.dataframe(display_hist, width="stretch", hide_index=True)
            else:
                st.info("まだ学習履歴がありません。")

        st.divider()

        st.subheader("📦 完全バックアップ (エクスポート & インポート)")
        # （※これ以降のバックアップ関連のコードはそのまま残してください）
        st.write("アプリの全データ（タスクの定着度、学習履歴、設定）を1つのExcelファイルとして保存・復元できます。環境移行やバックアップに使用してください。")

        c_exp, c_imp = st.columns(2)
        with c_exp:
            st.write("▼ データのダウンロード (エクスポート)")
            excel_data = export_all_to_excel()
            today_str = datetime.now().strftime('%Y%m%d')
            st.download_button(
                label="⬇️ 全データをExcelでバックアップ",
                data=excel_data,
                file_name=f"study_os_backup_{today_str}.xlsx",
                mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                type="primary"
            )
        
        with c_imp:
            st.write("▼ データのアップロード (完全移行・復元)")
            backup_file = st.file_uploader("バックアップ用Excelファイルを選択", type=["xlsx"], key="backup_uploader")
            if backup_file:
                st.warning("⚠️ 復元を実行すると、現在のデータはすべて上書きされます（直前の状態は自動バックアップに退避されます）。")
                if st.button("🚨 全データを上書きして復元する", type="primary"):
                    success, msg = import_full_backup(backup_file)
                    if success:
                        st.success(msg)
                        st.rerun()
                    else:
                        st.error(msg)

        st.divider()

        st.subheader("🛡️ 自動バックアップ（直近10日分・ローカル保存）")
        st.caption(f"起動時に1日1回、自動で `backups/` フォルダにバックアップを作成します（保存先: `{BACKUP_DIR}`）。")
        auto_backups = list_auto_backups()

        ab_col1, ab_col2 = st.columns([2, 1], vertical_alignment="bottom")
        with ab_col1:
            if auto_backups:
                sel_backup = st.selectbox(
                    "復元する自動バックアップを選択",
                    auto_backups,
                    format_func=lambda p: f"{p.name}（更新: {datetime.fromtimestamp(p.stat().st_mtime).strftime('%Y-%m-%d %H:%M')} / {p.stat().st_size // 1024} KB）",
                    key="auto_backup_select",
                )
            else:
                sel_backup = None
                st.info("まだ自動バックアップファイルがありません。")
        with ab_col2:
            if st.button("💾 今すぐバックアップ作成", key="manual_auto_backup_btn", width="stretch"):
                created = create_auto_backup(force=True, prefix="study_plan")
                if created:
                    st.success(f"バックアップを作成しました: {created.name}")
                    st.rerun()
                else:
                    st.error("バックアップの作成に失敗しました。")

        if sel_backup is not None:
            if st.button("♻️ 選択した自動バックアップから復元する", key="restore_auto_backup_btn"):
                ok, msg = restore_from_auto_backup(sel_backup)
                if ok:
                    st.success(msg)
                    st.rerun()
                else:
                    st.error(msg)

        st.divider()

        with st.expander("🏷️ 既存タスクの重要度（A/B/C）・メモを一括編集する", expanded=False):
            if not all_data.empty:
                st.caption("表の中で重要度やメモをまとめて書き換えて「一括保存」を押せます。")
                edit_df = all_data[['id', 'subject', 'topic', 'importance', 'memo', 'next_review']].copy()
                edit_df['importance'] = edit_df['importance'].fillna('B').replace('', 'B')
                edit_df['memo'] = edit_df['memo'].fillna('')
                edit_df['next_review'] = edit_df['next_review'].astype(str).str[:10]
                edited_bulk = st.data_editor(
                    edit_df,
                    hide_index=True,
                    width="stretch",
                    disabled=['id', 'subject', 'topic', 'next_review'],
                    column_config={
                        "id": st.column_config.NumberColumn("ID", width="small"),
                        "subject": st.column_config.TextColumn("科目"),
                        "topic": st.column_config.TextColumn("学習項目"),
                        "importance": st.column_config.SelectboxColumn("重要度", options=IMPORTANCE_LEVELS, required=True, width="small"),
                        "memo": st.column_config.TextColumn("📝 ひとことメモ"),
                        "next_review": st.column_config.TextColumn("次回予定日", width="small"),
                    },
                    key="bulk_imp_memo_editor",
                )
                if st.button("💾 重要度・メモの変更を一括保存する", type="primary", key="save_bulk_imp_memo"):
                    conn_b = db.get_connection(DB_PATH)
                    cb = conn_b.cursor()
                    updated_rows = 0
                    orig_map = {int(r.id): (str(r.importance), str(r.memo)) for r in edit_df.itertuples(index=False)}
                    for r in edited_bulk.itertuples(index=False):
                        rid = int(r.id)
                        new_i = str(r.importance or "B").upper()
                        if new_i not in IMPORTANCE_LEVELS:
                            new_i = "B"
                        new_m = str(r.memo or "").strip()
                        if orig_map.get(rid) != (new_i, new_m):
                            cb.execute("UPDATE tasks SET importance = ?, memo = ? WHERE id = ?", (new_i, new_m, rid))
                            updated_rows += 1
                    conn_b.commit()
                    conn_b.close()
                    if updated_rows > 0:
                        invalidate_app_cache()
                        st.success(f"✅ {updated_rows} 件の重要度・メモを更新しました！")
                        st.rerun()
                    else:
                        st.info("変更された項目はありませんでした。")
            else:
                st.info("現在登録されているデータはありません。")

        with st.expander("🔍 現在の全タスクデータ一覧"):
            if not all_data.empty:
                st.dataframe(all_data.drop(columns=['id']) if 'id' in all_data.columns else all_data, width="stretch")
            else:
                st.info("現在登録されているデータはありません。")
    
        with st.expander("⚠️ データベースの初期化（全データ削除）"):
            st.warning("この操作は取り消せません。すべての学習記録と予定が削除されます（念のため直前に自動バックアップを退避します）。")
            if st.button("全データを削除する", type="primary", key="del_all_data"):
                create_auto_backup(force=True, prefix="pre_restore")
                conn = db.get_connection(DB_PATH)
                c = conn.cursor()
                c.execute("DELETE FROM tasks")
                c.execute("DELETE FROM settings")
                c.execute("DELETE FROM history") 
                conn.commit()
                conn.close()
                invalidate_app_cache()
                st.success("データベースを空にしました。")
                st.rerun()