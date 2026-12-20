import base64
import difflib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import streamlit as st

CONFIG_PATH = Path(__file__).resolve().parent / ".voice_config.json"

DEFAULT_SUBJECTS = [
    "財務計算",
    "財務理論",
    "管理計算",
    "管理理論",
    "監査論",
    "企業法",
    "租税法",
    "経営学",
    "その他",
]

DEFAULT_GEMINI_MODELS = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-3-flash-preview",
]

DEFAULT_OPENAI_MODELS = [
    "gpt-4o-mini",
    "gpt-4o",
    "gpt-4.1-mini",
]

FEEDBACK_VALUES = ["Again", "Hard", "Good", "Easy"]

# =============================================================================
# 1. Settings persistence (stored outside study_plan.db so backups stay clean)
# =============================================================================

DEFAULT_CONFIG: dict[str, Any] = {
    "provider": "gemini",  # "gemini" | "openai" | "local"
    "gemini_api_key": "",
    "openai_api_key": "",
    "gemini_model": "gemini-2.5-flash",
    "openai_model": "gpt-4o-mini",
}


def load_voice_config() -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_PATH.exists():
        try:
            loaded = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception:
            pass
    # Streamlit secrets & environment variable fallback (persists across cloud restarts)
    def _secret_or_env(name: str) -> str:
        try:
            v = st.secrets.get(name)
            if v is not None and str(v).strip():
                return str(v).strip()
        except Exception:
            pass
        return os.environ.get(name, "").strip()

    if not cfg.get("gemini_api_key"):
        cfg["gemini_api_key"] = _secret_or_env("GEMINI_API_KEY")
    if not cfg.get("openai_api_key"):
        cfg["openai_api_key"] = _secret_or_env("OPENAI_API_KEY")
    return cfg


def save_voice_config(cfg: dict[str, Any]) -> None:
    clean = {
        "provider": cfg.get("provider", "gemini"),
        "gemini_api_key": str(cfg.get("gemini_api_key", "")).strip(),
        "openai_api_key": str(cfg.get("openai_api_key", "")).strip(),
        "gemini_model": str(cfg.get("gemini_model", "gemini-2.5-flash")).strip().removeprefix("models/")
        or "gemini-2.5-flash",
        "openai_model": str(cfg.get("openai_model", "gpt-4o-mini")).strip() or "gpt-4o-mini",
    }
    try:
        CONFIG_PATH.write_text(json.dumps(clean, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


def get_active_api_key(cfg: dict[str, Any]) -> str:
    provider = cfg.get("provider", "local")
    if provider == "gemini":
        return str(cfg.get("gemini_api_key", "")).strip()
    if provider == "openai":
        return str(cfg.get("openai_api_key", "")).strip()
    return ""


def is_ai_configured(cfg: dict[str, Any]) -> bool:
    return cfg.get("provider") in ("gemini", "openai") and bool(get_active_api_key(cfg))


# =============================================================================
# 2. Streamlit Custom Component v2: Real-time Japanese Web Speech API Mic
# =============================================================================

_VOICE_MIC_HTML = """
<div class="voice-card">
  <div class="voice-top">
    <button id="mic-btn" type="button" class="mic-btn">
      <span id="mic-dot" class="mic-dot"></span>
      <span id="mic-label">🎙️ マイクで話す</span>
    </button>
    <button id="send-btn" type="button" class="action-btn primary" disabled>
      ✨ この内容で解析
    </button>
    <button id="clear-btn" type="button" class="action-btn" disabled>
      クリア
    </button>
  </div>
  <div id="status-line" class="status-line">
    ボタンを押して「今日、財務計算の3回目をやってできた」のように話してください（iPhone/Safariで反応しない場合は「🎧 AI録音」推奨）
  </div>
  <div id="transcript-box" class="transcript-box empty">
    ここに話した内容がリアルタイム表示されます...
  </div>
  <div id="error-box" class="error-box" style="display:none;"></div>
</div>
"""

_VOICE_MIC_CSS = """
.voice-card {
  font-family: var(--st-font, system-ui, -apple-system, sans-serif);
  color: var(--st-text-color, #1f2937);
  background: var(--st-secondary-background-color, #f8fafc);
  border: 1px solid var(--st-border-color, rgba(49, 51, 63, 0.2));
  border-radius: 12px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}
.voice-top {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.mic-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  padding: 10px 18px;
  border-radius: 999px;
  border: none;
  background: var(--st-primary-color, #ff4b4b);
  color: #ffffff;
  font-weight: 700;
  font-size: 14px;
  cursor: pointer;
  transition: transform 0.1s ease, opacity 0.15s ease, box-shadow 0.2s ease;
}
.mic-btn:hover {
  opacity: 0.92;
}
.mic-btn.listening {
  background: #dc2626;
  box-shadow: 0 0 0 4px rgba(220, 38, 38, 0.22);
}
.mic-dot {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: rgba(255, 255, 255, 0.6);
  display: inline-block;
}
.mic-btn.listening .mic-dot {
  background: #ffffff;
  animation: pulseDot 1s infinite;
}
@keyframes pulseDot {
  0%, 100% { transform: scale(1); opacity: 1; }
  50% { transform: scale(1.45); opacity: 0.45; }
}
.action-btn {
  padding: 9px 14px;
  border-radius: 8px;
  border: 1px solid var(--st-border-color, rgba(49, 51, 63, 0.2));
  background: var(--st-background-color, #ffffff);
  color: var(--st-text-color, #1f2937);
  font-weight: 600;
  font-size: 13px;
  cursor: pointer;
}
.action-btn.primary {
  background: #2563eb;
  border-color: #2563eb;
  color: #ffffff;
}
.action-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.status-line {
  font-size: 12px;
  opacity: 0.8;
}
.transcript-box {
  min-height: 54px;
  padding: 10px 12px;
  border-radius: 8px;
  background: var(--st-background-color, #ffffff);
  border: 1px solid var(--st-border-color, rgba(49, 51, 63, 0.16));
  font-size: 14px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
}
.transcript-box.empty {
  opacity: 0.55;
  font-size: 13px;
}
.interim {
  opacity: 0.55;
  text-decoration: underline dotted;
}
.error-box {
  padding: 8px 10px;
  border-radius: 8px;
  background: rgba(220, 38, 38, 0.1);
  color: #b91c1c;
  font-size: 12px;
}
@media (max-width: 600px) {
  .voice-card {
    padding: 12px;
    gap: 8px;
  }
  .voice-top {
    gap: 8px;
  }
  .mic-btn {
    width: 100%;
    justify-content: center;
    min-height: 48px;
    font-size: 16px;
    padding: 12px 16px;
  }
  .action-btn {
    flex: 1 1 42%;
    min-height: 44px;
    font-size: 14px;
    text-align: center;
  }
  .transcript-box {
    font-size: 15px;
    min-height: 64px;
  }
}
"""

_VOICE_MIC_JS = """
const instanceMap = new WeakMap();

export default function (component) {
  const { data, parentElement, setTriggerValue } = component;

  const micBtn = parentElement.querySelector("#mic-btn");
  const micLabel = parentElement.querySelector("#mic-label");
  const sendBtn = parentElement.querySelector("#send-btn");
  const clearBtn = parentElement.querySelector("#clear-btn");
  const statusLine = parentElement.querySelector("#status-line");
  const transcriptBox = parentElement.querySelector("#transcript-box");
  const errorBox = parentElement.querySelector("#error-box");

  if (!micBtn || !sendBtn || !clearBtn || !transcriptBox) return;

  let state = instanceMap.get(parentElement);
  if (!state) {
    state = {
      recognition: null,
      shouldKeepListening: false,
      isListening: false,
      finalText: "",
      interimText: "",
      lastResetToken: data?.reset_token ?? 0,
      restartTimer: null,
    };
    instanceMap.set(parentElement, state);
  }

  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;

  const showError = (msg) => {
    if (!errorBox) return;
    if (msg) {
      errorBox.textContent = msg;
      errorBox.style.display = "block";
    } else {
      errorBox.textContent = "";
      errorBox.style.display = "none";
    }
  };

  const getCombinedText = () => {
    return (state.finalText + state.interimText).trim();
  };

  const renderUI = () => {
    const combined = getCombinedText();
    if (state.isListening) {
      micBtn.classList.add("listening");
      micLabel.textContent = "⏹ 話し終わり（停止して解析）";
      statusLine.textContent = "聞き取り中... 話し終えたら上の赤いボタンを押してください";
    } else {
      micBtn.classList.remove("listening");
      micLabel.textContent = "🎙️ マイクで話す";
      statusLine.textContent = combined
        ? "確認して「✨ この内容で解析」を押すか、続けて話し足せます"
        : "ボタンを押して「今日、財務計算の3回目をやってできた」のように話してください（iPhone/Safariで反応しない場合は「🎧 AI録音」推奨）";
    }

    if (!combined) {
      transcriptBox.classList.add("empty");
      transcriptBox.textContent = "ここに話した内容がリアルタイム表示されます...";
    } else {
      transcriptBox.classList.remove("empty");
      transcriptBox.textContent = "";
      if (state.finalText) {
        transcriptBox.appendChild(document.createTextNode(state.finalText));
      }
      if (state.interimText) {
        const span = document.createElement("span");
        span.className = "interim";
        span.textContent = state.interimText;
        transcriptBox.appendChild(span);
      }
    }

    sendBtn.disabled = !combined;
    clearBtn.disabled = !combined && !state.isListening;
  };

  const stopRecognition = (autoSubmit) => {
    state.shouldKeepListening = false;
    state.isListening = false;
    if (state.restartTimer) {
      clearTimeout(state.restartTimer);
      state.restartTimer = null;
    }
    const rec = state.recognition;
    state.recognition = null;
    if (rec) {
      try {
        rec.onend = null;
        rec.onerror = null;
        rec.onresult = null;
        rec.stop();
      } catch (_) {}
    }
    if (state.interimText.trim()) {
      state.finalText = (state.finalText + state.interimText).trim();
      state.interimText = "";
    }
    renderUI();
    const text = state.finalText.trim();
    if (autoSubmit && text) {
      setTriggerValue("submitted", { text, nonce: Date.now() });
    }
  };

  const startRecognition = () => {
    if (!SpeechRec) {
      showError(
        "このブラウザはWeb Speech APIに対応していません。Chrome/Edgeをご利用いただくか、「高精度AI録音」または「テキスト入力」をお使いください。"
      );
      return;
    }
    showError("");
    state.shouldKeepListening = true;

    const launch = () => {
      if (!state.shouldKeepListening) return;
      const rec = new SpeechRec();
      rec.lang = "ja-JP";
      rec.continuous = true;
      rec.interimResults = true;

      rec.onstart = () => {
        state.isListening = true;
        renderUI();
      };

      rec.onresult = (event) => {
        let interim = "";
        let addedFinal = "";
        for (let i = event.resultIndex; i < event.results.length; i++) {
          const res = event.results[i];
          const txt = res[0]?.transcript ?? "";
          if (res.isFinal) {
            addedFinal += txt;
          } else {
            interim += txt;
          }
        }
        if (addedFinal.trim()) {
          state.finalText = state.finalText
            ? state.finalText + "。" + addedFinal.trim()
            : addedFinal.trim();
        }
        state.interimText = interim;
        renderUI();
      };

      rec.onerror = (ev) => {
        if (ev.error === "not-allowed" || ev.error === "service-not-allowed") {
          stopRecognition(false);
          showError("マイクの使用が許可されていません。ブラウザのアドレスバーからマイクを許可してください。");
        } else if (ev.error === "audio-capture") {
          stopRecognition(false);
          showError("マイクが検出できませんでした。接続を確認してください。");
        } else if (ev.error !== "no-speech" && ev.error !== "aborted") {
          showError("音声認識エラー (" + ev.error + ")：テキスト入力もそのまま使えます。");
        }
      };

      rec.onend = () => {
        if (state.interimText.trim()) {
          state.finalText = (state.finalText + state.interimText).trim();
          state.interimText = "";
        }
        if (state.shouldKeepListening) {
          state.restartTimer = setTimeout(() => {
            if (state.shouldKeepListening) launch();
          }, 150);
        } else {
          state.isListening = false;
          renderUI();
        }
      };

      state.recognition = rec;
      try {
        rec.start();
      } catch (_) {}
    };

    launch();
  };

  if (data && data.reset_token !== state.lastResetToken) {
    state.lastResetToken = data.reset_token;
    stopRecognition(false);
    state.finalText = "";
    state.interimText = "";
    showError("");
  }

  micBtn.onclick = () => {
    if (state.isListening || state.shouldKeepListening) {
      stopRecognition(true);
    } else {
      startRecognition();
    }
  };

  sendBtn.onclick = () => {
    stopRecognition(false);
    const text = state.finalText.trim();
    if (text) {
      setTriggerValue("submitted", { text, nonce: Date.now() });
    }
  };

  clearBtn.onclick = () => {
    stopRecognition(false);
    state.finalText = "";
    state.interimText = "";
    showError("");
    renderUI();
  };

  renderUI();

  return () => {
    if (state.restartTimer) {
      clearTimeout(state.restartTimer);
      state.restartTimer = null;
    }
    state.shouldKeepListening = false;
    if (state.recognition) {
      try {
        state.recognition.onend = null;
        state.recognition.stop();
      } catch (_) {}
      state.recognition = null;
    }
  };
}
"""

def _register_voice_mic_component():
    return st.components.v2.component(
        "study_voice_mic_input",
        html=_VOICE_MIC_HTML,
        css=_VOICE_MIC_CSS,
        js=_VOICE_MIC_JS,
    )


_VOICE_MIC_COMPONENT = _register_voice_mic_component()


def render_web_speech_mic(*, key: str, reset_token: int = 0) -> dict[str, Any] | None:
    """Render the Web Speech API microphone widget and return submitted payload if triggered."""
    global _VOICE_MIC_COMPONENT
    try:
        res = _VOICE_MIC_COMPONENT(
            key=key,
            data={"reset_token": reset_token},
            on_submitted_change=lambda: None,
        )
    except Exception:
        _VOICE_MIC_COMPONENT = _register_voice_mic_component()
        res = _VOICE_MIC_COMPONENT(
            key=key,
            data={"reset_token": reset_token},
            on_submitted_change=lambda: None,
        )
    return getattr(res, "submitted", None)


# =============================================================================
# 3. AI API Clients (Gemini & OpenAI using stdlib urllib — zero extra deps)
# =============================================================================


def _http_post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int = 45) -> dict[str, Any]:
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_text = e.read().decode("utf-8", errors="ignore")[:300]
        raise RuntimeError(f"APIエラー ({e.code}): {err_text}") from e
    except urllib.error.URLError as e:
        raise RuntimeError(f"ネットワーク接続エラー: {e.reason}") from e


def _extract_json(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    candidate = fence.group(1).strip() if fence else text
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            return json.loads(candidate[start : end + 1])
        raise RuntimeError("AIの応答をJSONとして解析できませんでした。")


def test_ai_connection(cfg: dict[str, Any]) -> str:
    provider = cfg.get("provider", "local")
    key = get_active_api_key(cfg)
    if provider == "local":
        return "ローカル解析モードが選択されています（APIキー不要で利用できます）。"
    if not key:
        raise RuntimeError("APIキーを入力してください。")

    if provider == "gemini":
        model = str(cfg.get("gemini_model", "gemini-2.5-flash")).strip().removeprefix("models/") or "gemini-2.5-flash"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(key)}"
        )
        payload = {
            "contents": [{"role": "user", "parts": [{"text": "Reply with OK only."}]}],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 16},
        }
        _http_post_json(url, payload, {"Content-Type": "application/json"}, timeout=20)
        return f"Gemini API ({model}) への接続に成功しました！"

    if provider == "openai":
        model = str(cfg.get("openai_model", "gpt-4o-mini")).strip() or "gpt-4o-mini"
        url = "https://api.openai.com/v1/chat/completions"
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "Reply OK."}],
            "max_tokens": 16,
            "temperature": 0.0,
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }
        _http_post_json(url, payload, headers, timeout=20)
        return f"OpenAI API ({model}) への接続に成功しました！"

    raise RuntimeError(f"未対応のプロバイダ: {provider}")


def _transcribe_openai_whisper(audio_bytes: bytes, api_key: str, subjects: list[str] | None = None) -> str:
    boundary = f"----StreamlitBoundary{uuid.uuid4().hex}"
    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(f"--{boundary}\r\n".encode("utf-8"))
        parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
        parts.append(value.encode("utf-8") + b"\r\n")

    subj_hint = "、".join(subjects[:20]) if subjects else "財務計算、財務理論、管理計算、管理理論、監査論、企業法、租税法、経営学"
    add_field("model", "whisper-1")
    add_field("language", "ja")
    add_field(
        "prompt",
        f"学習・復習記録の音声入力。登録科目: {subj_hint}。テキスト、問題集、答練、過去問、論証、Good、Hard、Easy、Again。",
    )

    parts.append(f"--{boundary}\r\n".encode("utf-8"))
    parts.append(b'Content-Disposition: form-data; name="file"; filename="voice.wav"\r\n')
    parts.append(b"Content-Type: audio/wav\r\n\r\n")
    parts.append(audio_bytes + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode("utf-8"))

    body = b"".join(parts)
    req = urllib.request.Request(
        "https://api.openai.com/v1/audio/transcriptions",
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": f"multipart/form-data; boundary={boundary}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return str(data.get("text", "")).strip()
    except urllib.error.HTTPError as e:
        err_text = e.read().decode("utf-8", errors="ignore")[:300]
        raise RuntimeError(f"Whisper文字起こしエラー ({e.code}): {err_text}") from e


def _build_task_context_lines(tasks: list[dict[str, Any]], today: date, limit: int = 240) -> str:
    """Format existing DB tasks compactly, prioritizing overdue and near-term tasks."""
    if not tasks:
        return "（現在登録されているタスクはありません）"

    def sort_key(t: dict[str, Any]) -> tuple[int, int]:
        try:
            d = datetime.strptime(str(t["next_review"])[:10], "%Y-%m-%d").date()
            diff = (d - today).days
            # Prioritize today & recent overdue (within 14 days), then upcoming, then older
            if -14 <= diff <= 14:
                return (0, abs(diff))
            if diff < -14:
                return (1, abs(diff))
            return (2, diff)
        except Exception:
            return (3, 9999)

    ordered = sorted(tasks, key=sort_key)[:limit]
    lines = []
    for t in ordered:
        status = "復習" if int(t.get("is_review") or 0) == 1 else "新規"
        lines.append(f"#{t['id']}|{t['subject']}|{t['topic']}|{str(t['next_review'])[:10]}|{status}")
    return "\n".join(lines)


def _build_ai_system_prompt(
    tasks: list[dict[str, Any]],
    subjects: list[str],
    today: date,
    include_transcript: bool,
) -> str:
    weekday_ja = ["月", "火", "水", "木", "金", "土", "日"][today.weekday()]
    today_str = today.strftime("%Y-%m-%d")
    task_lines = _build_task_context_lines(tasks, today)
    subj_str = " / ".join(subjects)

    transcript_field = (
        '  "transcript": "音声を自然な日本語に文字起こししたテキスト",\n'
        if include_transcript
        else ""
    )

    return f"""あなたは学習者向け「復習タイミング管理アプリ」の音声入力アシスタントです。
ユーザーの発話（または音声）から、実行すべき学習記録・タスク操作をすべて抽出し、指定のJSON形式のみで出力してください。

## 基準情報
- 今日の日付: {today_str} ({weekday_ja}曜日)
- アプリに登録されている科目名: {subj_str}

## 現在の登録済みタスク一覧（形式: #ID|科目|項目名|予定日|復習/新規）
{task_lines}

## 解析ルール
1. 1回の発話に複数の科目・タスクが含まれる場合は、必ずすべて別々の要素として `actions` 配列に分解してください。
2. 登録済みタスク一覧に該当するタスクがある場合:
   - 「やった」「終わった」「できた」「復習した」「解いた」などの実績報告 → `action: "review"` にし、該当する `task_id`（整数）を指定してください。
   - 「明後日にずらして」「来週に変更して」などの予定変更 → `action: "reschedule"` にし、該当する `task_id` と新しい `date` を指定してください。
   - 科目や回数（「3回目」「第3回」など）、キーワード、予定日（「今日の分」「昨日の遅れ」など）から最も近い既存タスクを特定してください。
3. 登録済みタスク一覧に該当するものが見当たらない場合:
   - すでに今日/昨日などに学習した報告（「今日〇〇をやった」「新しく〇〇を解いてできた」） → `action: "add_and_review"`（新規登録して同時に復習記録をつける）。
   - これからの予定追加（「明日の予定に〇〇を追加」「〇〇を登録して」） → `action: "add"`。
4. 理解度評価 (`feedback`) のマッピング（`review` / `add_and_review` で必須）:
   - `"Again"`: できなかった / 忘れた / ダメ / 全然わからなかった / やり直し / もう一度 / アゲイン
   - `"Hard"`: 難しかった / 難しい / まあまあ / 微妙 / ちょっと怪しい / うろ覚え / ハード
   - `"Good"`: できた / 普通 / だいたいOK / 順調 / グッド / **評価への言及がなく単に「やった・終わった」と言った場合のデフォルト**
   - `"Easy"`: 余裕 / 簡単 / 完璧 / バッチリ / 楽勝 / イージー
5. 日付 (`date`, YYYY-MM-DD):
   - 言及がなければ今日 (`{today_str}`)。「昨日」「一昨日」「明日」「明後日」「先週金曜」などは `{today_str}` を基準に正確に計算してください。
6. 音声誤変換・略称の補正:
   - 登録されている科目名に合わせて略称や同音異義語の誤変換（例: 財計→財務計算、財理→財務理論、管計→管理計算、債務→財務、蘇生→租税、起業→企業、当連→答練、担当→短答など）を文脈から適切に補正してください。
7. `subject` は可能な限り「アプリに登録されている科目名」の中から最も近いものを選んでください。
8. ひとこと間違いメモ (`memo`):
   - 発話の中に「〜を忘れた」「〜でミスした」「〜が怪しい」「次回は〜に注意」「メモ：〜」など、次回復習時に役立つ気付き・苦手ポイントが含まれている場合は簡潔に `memo` へ抽出してください（言及がなければ空文字 `""`）。
9. 重要度 (`importance`):
   - 「重要度A」「Aランク」「最重要」→ `"A"`、「重要度C」「Cランク」「優先度低」→ `"C"`、言及がなければ `"B"`。

## 出力JSON形式（JSON以外の文字は出力しないこと）
{{
{transcript_field}  "actions": [
    {{
      "action": "review" | "add_and_review" | "add" | "reschedule",
      "task_id": 既存タスクの整数IDまたはnull,
      "subject": "科目名",
      "topic": "学習項目名",
      "date": "YYYY-MM-DD",
      "feedback": "Again" | "Hard" | "Good" | "Easy",
      "is_review": 0または1,
      "importance": "A" | "B" | "C",
      "memo": "次回復習時のひとことメモ・注意点（なければ空文字）",
      "note": "どの発話部分・どのタスクと照合したかの短い補足（20〜40字程度）"
    }}
  ]
}}"""


def _normalize_actions(
    raw_actions: Any,
    tasks_by_id: dict[int, dict[str, Any]],
    subjects: list[str],
    today_str: str,
) -> list[dict[str, Any]]:
    if not isinstance(raw_actions, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw_actions:
        if not isinstance(item, dict):
            continue
        action = str(item.get("action", "review")).strip()
        if action not in ("review", "add_and_review", "add", "reschedule"):
            action = "review"

        raw_tid = item.get("task_id")
        task_id: int | None = None
        if raw_tid is not None and str(raw_tid).strip() != "":
            try:
                cand = int(str(raw_tid).lstrip("#"))
                if cand in tasks_by_id:
                    task_id = cand
            except ValueError:
                task_id = None

        # If review/reschedule has no valid task_id, gracefully fall back
        if action == "review" and task_id is None:
            action = "add_and_review"
        elif action == "reschedule" and task_id is None:
            action = "add"

        matched_task = tasks_by_id.get(task_id) if task_id is not None else None
        subject = str(item.get("subject", "")).strip()
        topic = str(item.get("topic", "")).strip()
        if matched_task:
            subject = str(matched_task["subject"])
            if not topic:
                topic = str(matched_task["topic"])
        if not subject:
            subject = subjects[0] if subjects else "その他"

        date_str = str(item.get("date", today_str)).strip()[:10]
        try:
            datetime.strptime(date_str, "%Y-%m-%d")
        except ValueError:
            date_str = today_str

        feedback = str(item.get("feedback", "Good")).strip().capitalize()
        if feedback not in FEEDBACK_VALUES:
            feedback = "Good"

        is_review = 1 if item.get("is_review") in (1, True, "1") else 0
        raw_imp = str(item.get("importance", "B")).strip().upper()
        importance = raw_imp if raw_imp in ("A", "B", "C") else "B"
        memo = str(item.get("memo", "")).strip()
        note = str(item.get("note", "")).strip()

        if not topic and action in ("add", "add_and_review"):
            continue

        out.append(
            {
                "action": action,
                "task_id": task_id,
                "subject": subject,
                "topic": topic or (matched_task["topic"] if matched_task else ""),
                "date": date_str,
                "feedback": feedback,
                "is_review": is_review,
                "importance": importance,
                "memo": memo,
                "note": note,
            }
        )
    return out


def parse_with_ai(
    *,
    cfg: dict[str, Any],
    tasks: list[dict[str, Any]],
    subjects: list[str],
    text: str | None = None,
    audio_bytes: bytes | None = None,
    today: date | None = None,
) -> tuple[str, list[dict[str, Any]], str]:
    """
    Parse spoken audio or transcript into structured study actions via Gemini or OpenAI.
    Returns: (transcript, actions, engine_label)
    """
    today = today or datetime.now().date()
    today_str = today.strftime("%Y-%m-%d")
    provider = cfg.get("provider", "local")
    api_key = get_active_api_key(cfg)
    tasks_by_id = {int(t["id"]): t for t in tasks}

    if provider == "gemini" and api_key:
        model = str(cfg.get("gemini_model", "gemini-2.5-flash")).strip().removeprefix("models/") or "gemini-2.5-flash"
        url = (
            f"https://generativelanguage.googleapis.com/v1beta/models/"
            f"{urllib.parse.quote(model)}:generateContent?key={urllib.parse.quote(api_key)}"
        )
        has_audio = bool(audio_bytes)
        sys_prompt = _build_ai_system_prompt(tasks, subjects, today, include_transcript=has_audio)

        user_parts: list[dict[str, Any]] = []
        if has_audio and audio_bytes:
            user_parts.append(
                {
                    "inlineData": {
                        "mimeType": "audio/wav",
                        "data": base64.b64encode(audio_bytes).decode("ascii"),
                    }
                }
            )
            extra = f"\n補足テキスト: {text.strip()}" if text and text.strip() else ""
            user_parts.append(
                {
                    "text": f"添付した日本語の音声を文字起こしし、学習記録・タスク操作をJSONで抽出してください。{extra}"
                }
            )
        else:
            user_parts.append({"text": f"以下のユーザー発話から学習記録・タスク操作をJSONで抽出してください:\n{text or ''}"})

        payload = {
            "systemInstruction": {"parts": [{"text": sys_prompt}]},
            "contents": [{"role": "user", "parts": user_parts}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
        resp = _http_post_json(url, payload, {"Content-Type": "application/json"}, timeout=50)
        candidates = resp.get("candidates") or []
        parts = (candidates[0].get("content") or {}).get("parts") or [] if candidates else []
        raw_text = "".join(str(p.get("text", "")) for p in parts)
        if not raw_text.strip():
            raise RuntimeError("Gemini APIから空の応答が返されました。")
        parsed = _extract_json(raw_text)
        transcript = str(parsed.get("transcript", "")).strip() if has_audio else (text or "").strip()
        actions = _normalize_actions(parsed.get("actions"), tasks_by_id, subjects, today_str)
        return transcript, actions, f"Gemini ({model})"

    if provider == "openai" and api_key:
        model = str(cfg.get("openai_model", "gpt-4o-mini")).strip() or "gpt-4o-mini"
        transcript = (text or "").strip()
        if audio_bytes:
            spoken = _transcribe_openai_whisper(audio_bytes, api_key, subjects=subjects)
            transcript = "\n".join(x for x in [spoken, transcript] if x).strip()
        if not transcript:
            return "", [], f"OpenAI ({model})"

        sys_prompt = _build_ai_system_prompt(tasks, subjects, today, include_transcript=False)
        payload = {
            "model": model,
            "temperature": 0.1,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": f"以下のユーザー発話から学習記録・タスク操作をJSONで抽出してください:\n{transcript}"},
            ],
        }
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        resp = _http_post_json("https://api.openai.com/v1/chat/completions", payload, headers, timeout=50)
        raw_text = str(((resp.get("choices") or [{}])[0].get("message") or {}).get("content", ""))
        parsed = _extract_json(raw_text)
        actions = _normalize_actions(parsed.get("actions"), tasks_by_id, subjects, today_str)
        return transcript, actions, f"OpenAI ({model})"

    # Fallback to local parser (text only)
    if audio_bytes and not (text and text.strip()):
        raise RuntimeError(
            "「高精度AI録音」を使うには、左サイドバーの「⚙️ 音声・AI設定」から Gemini または OpenAI のAPIキーを設定してください。\n"
            "APIキーなしで使う場合は「🎙️ リアルタイム音声」をお使いください。"
        )
    actions = parse_locally(text or "", tasks, subjects, today=today)
    return (text or "").strip(), actions, "ローカル解析（APIキー不要）"


# =============================================================================
# 4. Offline / Zero-API-Key Japanese Rule + Fuzzy Task Matcher
# =============================================================================

_KANJI_NUM_MAP = {
    "一": "1", "二": "2", "三": "3", "四": "4", "五": "5",
    "六": "6", "七": "7", "八": "8", "九": "9", "十": "10",
    "０": "0", "１": "1", "２": "2", "３": "3", "４": "4",
    "５": "5", "６": "6", "７": "7", "８": "8", "９": "9",
}

_SUBJECT_ALIASES: list[tuple[str, list[str], bool]] = [
    # (canonical, aliases, strip_alias_from_topic)
    ("財務計算", ["財務計算", "財計", "財務会計計算", "財務の計算", "債務計算"], True),
    ("財務理論", ["財務理論", "財理", "財務会計理論", "財務の理論", "債務理論"], True),
    ("財務会計論", ["財務会計論", "財務会計", "財務", "債務"], True),
    ("管理計算", ["管理計算", "管計", "管理会計計算", "管理の計算"], True),
    ("管理理論", ["管理理論", "管理会計理論", "管理の理論"], True),
    ("管理会計論", ["管理会計論", "管理会計", "管理"], True),
    ("監査論", ["監査論", "監査"], True),
    ("企業法", ["企業法", "企業", "起業法", "起業"], True),
    ("租税法", ["租税法", "租税", "蘇生法", "蘇生"], True),
    ("経営学", ["経営学", "経営"], True),
    # Domain topic hints: infer subject WITHOUT erasing the topic keyword!
    ("管理計算", ["原価計算"], False),
    ("監査論", ["監基報"], False),
    ("企業法", ["会社法", "商法"], False),
    ("租税法", ["法人税", "所得税", "消費税"], False),
    ("経営学", ["ファイナンス", "経営管理"], False),
]

_FEEDBACK_RULES: list[tuple[str, list[str]]] = [
    ("Again", ["アゲイン", "again", "できなかった", "できない", "忘れた", "忘れてた", "ダメ", "だめ", "やり直し", "もう一度", "もう一回", "全然", "ボロボロ", "わからない", "わからなかった"]),
    ("Easy", ["イージー", "easy", "余裕", "簡単", "かんたん", "完璧", "かんぺき", "バッチリ", "ばっちり", "楽勝", "すらすら", "スラスラ", "瞬殺"]),
    ("Hard", ["ハード", "hard", "難しかった", "難しい", "むずかしい", "むずかった", "まあまあ", "まぁまぁ", "微妙", "びみょう", "怪しい", "あやしい", "うろ覚え", "ぎりぎり", "ギリギリ", "きつかった", "苦戦"]),
    ("Good", ["グッド", "good", "できた", "普通", "ふつう", "だいたいok", "ok", "オッケー", "おっけー", "大丈夫", "順調", "よかった", "良かった", "問題ない"]),
]


def _normalize_for_match(s: str) -> str:
    out = s.lower().strip()
    # Convert full-width digits and basic kanji numbers
    for k, v in _KANJI_NUM_MAP.items():
        out = out.replace(k, v)
    out = re.sub(r"第(\d+)(回|章|問|講)?", r"\1", out)
    out = re.sub(r"[\s\-_・、。,:：/（）()「」『』]", "", out)
    return out


def _extract_numbers(s: str) -> set[str]:
    norm = s
    for k, v in _KANJI_NUM_MAP.items():
        norm = norm.replace(k, v)
    return set(re.findall(r"\d+", norm))


def _detect_date(clause: str, today: date) -> tuple[date, str]:
    """Detect Japanese relative/absolute date in a clause and return (date, cleaned_clause)."""
    cleaned = clause
    detected = today

    m_md = re.search(r"(\d{1,2})\s*月\s*(\d{1,2})\s*日", cleaned)
    if m_md:
        mo, dy = int(m_md.group(1)), int(m_md.group(2))
        try:
            cand = date(today.year, mo, dy)
            if (cand - today).days < -180:
                cand = date(today.year + 1, mo, dy)
            elif (cand - today).days > 180:
                cand = date(today.year - 1, mo, dy)
            detected = cand
            cleaned = cleaned[: m_md.start()] + cleaned[m_md.end() :]
            return detected, cleaned
        except ValueError:
            pass

    m_ago = re.search(r"(\d+)\s*日前", cleaned)
    if m_ago:
        detected = today - timedelta(days=int(m_ago.group(1)))
        cleaned = cleaned[: m_ago.start()] + cleaned[m_ago.end() :]
        return detected, cleaned

    m_later = re.search(r"(\d+)\s*日後", cleaned)
    if m_later:
        detected = today + timedelta(days=int(m_later.group(1)))
        cleaned = cleaned[: m_later.start()] + cleaned[m_later.end() :]
        return detected, cleaned

    relative_words = [
        ("おととい", -2),
        ("一昨日", -2),
        ("きのう", -1),
        ("昨日", -1),
        ("あさって", 2),
        ("明後日", 2),
        ("あした", 1),
        ("明日", 1),
        ("きょう", 0),
        ("今日", 0),
        ("本日", 0),
    ]
    for word, offset in relative_words:
        if word in cleaned:
            detected = today + timedelta(days=offset)
            cleaned = cleaned.replace(word, "")
            return detected, cleaned

    m_wd = re.search(r"(今週|来週|次の|今度の)?(月|火|水|木|金|土|日)曜(?:日)?", cleaned)
    if m_wd:
        prefix = m_wd.group(1) or ""
        target_wd = "月火水木金土日".index(m_wd.group(2))
        diff = (target_wd - today.weekday()) % 7
        if prefix == "来週":
            diff = (7 - today.weekday()) + target_wd
        elif diff == 0 and prefix in ("次の", "今度の"):
            diff = 7
        detected = today + timedelta(days=diff)
        cleaned = cleaned[: m_wd.start()] + cleaned[m_wd.end() :]
        return detected, cleaned

    return detected, cleaned


def _detect_feedback(clause: str) -> tuple[str, bool, str]:
    """Return (feedback, explicitly_found, cleaned_clause)."""
    lower = clause.lower()
    for fb, words in _FEEDBACK_RULES:
        for w in words:
            if w in lower:
                # Remove matched word case-insensitively
                cleaned = re.sub(re.escape(w), "", clause, flags=re.IGNORECASE)
                return fb, True, cleaned
    return "Good", False, clause


def _resolve_subject(clause: str, available_subjects: list[str]) -> tuple[str | None, str]:
    """Detect subject from clause and map it to one of the user's registered subjects."""
    # 1. Exact match against user's registered / DB subjects first (longest match first)
    for subj in sorted(available_subjects, key=len, reverse=True):
        if subj and subj != "その他" and subj in clause:
            return subj, clause.replace(subj, "", 1)

    # 2. Fallback to common CPA / shorthand aliases (only when relevant subjects exist or as helpful hint)
    for canonical, aliases, should_strip in _SUBJECT_ALIASES:
        for alias in sorted(aliases, key=len, reverse=True):
            if alias in clause:
                cleaned = clause.replace(alias, "", 1) if should_strip else clause
                if canonical in available_subjects:
                    return canonical, cleaned
                prefix = canonical[:2]
                for subj in available_subjects:
                    if subj.startswith(prefix):
                        return subj, cleaned
                if should_strip:
                    return canonical, cleaned
    return None, clause


def _extract_importance(clause: str) -> tuple[str, str]:
    """Detect optional importance rank A/B/C in a spoken clause."""
    m = re.search(r"(?:重要度|ランク|優先度)\s*([ABCＡＢＣabc])|([ABCＡＢＣ])ランク", clause)
    if m:
        raw = (m.group(1) or m.group(2) or "B").translate(str.maketrans("ＡＢＣabc", "ABCABC"))
        cleaned = (clause[: m.start()] + clause[m.end() :]).strip(" 、。")
        return raw, cleaned
    if "最重要" in clause:
        return "A", clause.replace("最重要", "").strip(" 、。")
    return "B", clause


def _extract_memo(clause: str) -> tuple[str, str]:
    """Extract optional mistake/caution memo from a Japanese clause."""
    # Explicit memo marker: "メモ: ..." or "メモは..."
    m_explicit = re.search(r"(?:メモ|注意点|ポイント)[：:は]?\s*(.+)$", clause)
    if m_explicit:
        memo_text = m_explicit.group(1).strip(" 、。")
        return memo_text, clause[: m_explicit.start()].strip(" 、。")

    # Natural mistake phrase: "〜を忘れた", "〜でミスした", "〜を間違えた", "〜に注意"
    m_mistake = re.search(
        r"(?:、|\s|けど|が|で)([^、。]{3,40}?(?:を忘れた|を忘れてた|を間違えた|でミス|ミスした|に注意|が抜けた|抜けやすい|引っかかった|勘違い))",
        clause,
    )
    if m_mistake:
        memo_text = m_mistake.group(1).strip(" 、。")
        cleaned = (clause[: m_mistake.start()] + clause[m_mistake.end() :]).strip(" 、。")
        return memo_text, cleaned

    return "", clause


def _clean_topic_phrase(raw: str) -> str:
    s = raw.strip()
    # Strip leading date/intent filler words
    s = re.sub(
        r"^(今日|昨日|おととい|一昨日|明日|あさって|明後日|あと|それから|それと|次に|また|新しく|新規で|予定として|予定で|予定に|復習として|の|を|は|が|に|へ|、|\s)+",
        "",
        s,
    )
    # Strip trailing verbs/particles commonly spoken when reporting
    s = re.sub(
        r"(を|は|が|も|で|に|から|まで)?(新しく|新規で|予定として|予定で|予定に|復習として)?(やった|やりました|やって|終わった|終わりました|終えた|終えて|解いた|解きました|解いて|読んだ|読みました|読んで|復習した|復習しました|復習して|学習した|勉強した|追加して|追加した|追加|登録して|登録した|登録|入れて|ずらして|変更して|移動して|延期して|だった|でした|です|だよ|よ|ね|かな)+$",
        "",
        s,
    )
    s = re.sub(r"^(の|を|は|が|に|へ|、|\s)+", "", s)
    s = re.sub(r"(の|を|は|が|に|へ|、|\s)+$", "", s)
    return s.strip()


def _match_best_task(
    subject: str | None,
    topic_hint: str,
    raw_clause: str,
    tasks: list[dict[str, Any]],
    today: date,
) -> tuple[dict[str, Any] | None, float]:
    if not tasks:
        return None, 0.0

    norm_hint = _normalize_for_match(topic_hint or raw_clause)
    hint_nums = _extract_numbers(topic_hint or raw_clause)

    best_task = None
    best_score = 0.0

    for t in tasks:
        t_subj = str(t.get("subject", ""))
        t_topic = str(t.get("topic", ""))
        norm_topic = _normalize_for_match(t_topic)
        topic_nums = _extract_numbers(t_topic)

        score = 0.0
        subj_matched = False
        if subject:
            if t_subj == subject:
                score += 0.35
                subj_matched = True
            elif t_subj[:2] == subject[:2]:
                score += 0.25
                subj_matched = True
            else:
                score -= 0.25

        if norm_hint and norm_topic:
            if norm_hint in norm_topic or norm_topic in norm_hint:
                score += 0.45
            else:
                sim = difflib.SequenceMatcher(None, norm_hint, norm_topic).ratio()
                score += sim * 0.45

        if hint_nums and topic_nums:
            if hint_nums & topic_nums:
                score += 0.22
            else:
                score -= 0.15

        # Slight tie-breaker toward tasks scheduled around today or overdue
        try:
            d = datetime.strptime(str(t["next_review"])[:10], "%Y-%m-%d").date()
            diff = abs((d - today).days)
            if diff == 0:
                score += 0.08
            elif diff <= 3:
                score += 0.05
            elif diff <= 7:
                score += 0.02
        except Exception:
            pass

        # Avoid matching a completely unrelated task just on subject alone if topic hint has content
        if subj_matched and not norm_hint:
            score += 0.1

        if score > best_score:
            best_score = score
            best_task = t

    return best_task, best_score


def parse_locally(
    text: str,
    tasks: list[dict[str, Any]],
    subjects: list[str],
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Offline Japanese rule-based + fuzzy matcher for study utterances."""
    today = today or datetime.now().date()
    cleaned_text = text.strip()
    if not cleaned_text:
        return []

    available_subjects = list(dict.fromkeys([s for s in subjects if s] + ["その他"]))
    split_subject_tokens = list(
        dict.fromkeys(
            [s for s in available_subjects if s and s != "その他"]
            + ["財務", "財計", "財理", "管理", "管計", "監査", "企業", "租税", "経営"]
        )
    )
    subj_lookahead = "|".join(re.escape(tok) for tok in sorted(split_subject_tokens, key=len, reverse=True))

    # Split multi-item utterances into individual clauses
    split_pattern = r"[。\n！？!?]+|(?:、|\s)*(?:あとね|あと|それから|それと|次に|また|そして)(?:、|\s)*"
    if subj_lookahead:
        split_pattern += rf"|[、,]\s*(?=(?:{subj_lookahead}))"
    clauses = re.split(split_pattern, cleaned_text)
    clauses = [c.strip(" 、,") for c in clauses if c.strip(" 、,")]

    inherited_date = today
    actions: list[dict[str, Any]] = []

    for clause in clauses:
        memo_text, c_no_memo = _extract_memo(clause)
        importance, c_no_imp = _extract_importance(c_no_memo)
        dt, c_no_date = _detect_date(c_no_imp, today)
        explicit_date = c_no_date != c_no_imp

        is_reschedule = bool(re.search(r"ずらし|延期|変更|移動|後ろ倒し|前倒し", clause))
        is_explicit_add = bool(re.search(r"追加|新規|新しく|登録|予定に入れ|予定として", clause))
        has_done_verb = bool(re.search(r"やった|やりました|終わった|終わりました|終えた|解いた|読んだ|復習した|できた|学習した|勉強した", clause))

        feedback, fb_explicit, c_no_fb = _detect_feedback(c_no_date)
        # If memo itself implies a mistake and no explicit feedback was given, gently hint Hard
        if memo_text and not fb_explicit and re.search(r"忘れた|間違えた|ミス|抜け|勘違い", memo_text):
            feedback = "Hard"
        subject, c_no_subj = _resolve_subject(c_no_fb, available_subjects)
        topic_hint = _clean_topic_phrase(c_no_subj)

        # Standalone date prefix (e.g. "昨日、...") or standalone memo ("メモ：...")
        if subject is None and not topic_hint:
            if explicit_date:
                inherited_date = dt
            if memo_text and actions:
                prev_memo = actions[-1].get("memo", "")
                actions[-1]["memo"] = f"{prev_memo} / {memo_text}".strip(" /") if prev_memo else memo_text
            continue

        if not explicit_date:
            dt = inherited_date
        elif dt <= today and not is_reschedule and not is_explicit_add:
            # Past/today report date can carry over when listing multiple completed items
            inherited_date = dt

        best_task, score = _match_best_task(subject, topic_hint, clause, tasks, today)

        if is_reschedule and best_task and score >= 0.42:
            actions.append(
                {
                    "action": "reschedule",
                    "task_id": int(best_task["id"]),
                    "subject": str(best_task["subject"]),
                    "topic": str(best_task["topic"]),
                    "date": dt.strftime("%Y-%m-%d"),
                    "feedback": "Good",
                    "is_review": int(best_task.get("is_review") or 0),
                    "importance": str(best_task.get("importance") or importance),
                    "memo": memo_text,
                    "note": f"既存タスク #{best_task['id']} の予定日変更候補",
                }
            )
            continue

        if is_explicit_add and not (has_done_verb or fb_explicit):
            actions.append(
                {
                    "action": "add",
                    "task_id": None,
                    "subject": subject or (available_subjects[0] if available_subjects else "その他"),
                    "topic": topic_hint or clause,
                    "date": dt.strftime("%Y-%m-%d"),
                    "feedback": "Good",
                    "is_review": 1 if "復習" in clause else 0,
                    "importance": importance,
                    "memo": memo_text,
                    "note": "新規タスク追加",
                }
            )
            continue

        if best_task and score >= 0.52 and not is_explicit_add:
            actions.append(
                {
                    "action": "review",
                    "task_id": int(best_task["id"]),
                    "subject": str(best_task["subject"]),
                    "topic": str(best_task["topic"]),
                    "date": dt.strftime("%Y-%m-%d"),
                    "feedback": feedback,
                    "is_review": 1,
                    "importance": str(best_task.get("importance") or importance),
                    "memo": memo_text,
                    "note": f"既存タスク #{best_task['id']} と一致（予定日 {str(best_task['next_review'])[:10]}）",
                }
            )
        else:
            action_type = "add_and_review" if (has_done_verb or fb_explicit or not is_explicit_add) else "add"
            actions.append(
                {
                    "action": action_type,
                    "task_id": None,
                    "subject": subject or (available_subjects[0] if available_subjects else "その他"),
                    "topic": topic_hint or clause,
                    "date": dt.strftime("%Y-%m-%d"),
                    "feedback": feedback,
                    "is_review": 1 if action_type == "add_and_review" else 0,
                    "importance": importance,
                    "memo": memo_text,
                    "note": "一致する既存タスクがないため新規追加" + ("＋記録" if action_type == "add_and_review" else ""),
                }
            )

    return actions
