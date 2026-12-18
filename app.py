import base64
import re
import uuid

from pathlib import Path

import streamlit as st
import streamlit.components.v1 as components

from engine import (
    AUDIO_DIR,
    OFFICIAL_DEFAULTS,
    DLPTAdaptiveEngine,
    Modality,
    PassageResult,
    load_or_create_free_sample_ids,
    load_seen_history,
    log_flagged_item,
    mark_passage_seen,
    reset_seen_history,
    log_telemetry,
)

# --- TIER & DEV SWITCHER CONFIGURATION ---
DEV_MODE = False  # Hides the sidebar switcher for beta testers
DEFAULT_PLAN = "free"

PLANS = {
    "free": {
        "label": "Beta Version",
        "premium_modalities": set(),
    },
    "premium_reading": {
        "label": "Premium — Reading Only",
        "premium_modalities": {"reading"},
    },
    "premium_listening": {
        "label": "Premium — Listening Only",
        "premium_modalities": {"listening"},
    },
    "premium_bundle": {
        "label": "Premium — Full Bundle",
        "premium_modalities": {"reading", "listening"},
    },
}

FREE_DIAGNOSTIC_SPEC = {
    "target_questions": 7,
    "time_limit_minutes": 25,
}
PREMIUM_MAX_QUESTIONS = 38

st.set_page_config(
    page_title="DLPT5-CA French Beta (ILR 1-2)",
    layout="wide",
)


def _get_webhook_url() -> str | None:
    try:
        return st.secrets.get("FLAG_WEBHOOK_URL")
    except Exception:
        return None


def format_russian_paragraphs(text: str) -> str:
    if "\n\n" not in text:
        text = re.sub(r"\s*(\(\d+\))\s*", r"\n\n**\1** ", text)
    return text.strip()


def format_clock(seconds: float) -> str:
    total = int(max(0, seconds))
    hrs, rem = divmod(total, 3600)
    mins, secs = divmod(rem, 60)
    if hrs > 0:
        return f"{hrs:d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def trigger_full_rerun() -> None:
    try:
        st.rerun(scope="app")
    except TypeError:
        st.rerun()


def init_state() -> None:
    defaults = {
        "stage": "start",
        "active_plan": DEFAULT_PLAN,
        "engine": None,
        "modality": "reading",
        "exam_mode": "Full DLPT5-CA Exam",
        "session_is_free": False,
        "instant_feedback": False,
        "max_audio_plays": 2,
        "strict_audio_lock": True,
        "current_passage": None,
        "passage_num": 0,
        "passage_graded_result": None,
        "history": [],
        "font_size": 17,
        "completion_logged": False,
    }
    for key, val in defaults.items():
        if key not in st.session_state:
            st.session_state[key] = val
    if "telemetry_session_id" not in st.session_state:
        st.session_state.telemetry_session_id = str(uuid.uuid4())[:8]
        log_telemetry(
            st.session_state.telemetry_session_id,
            "page_open",
            webhook_url=_get_webhook_url(),
        )


def render_dev_sidebar() -> str:
    """Collapsible sidebar switcher for testing Free vs. Premium plans locally."""
    if not DEV_MODE:
        return st.session_state.active_plan

    with st.sidebar:
        st.markdown("### 🛠️ Dev Tier Switcher")
        plan_keys = list(PLANS.keys())
        current_idx = plan_keys.index(st.session_state.active_plan)
        chosen = st.radio(
            "Simulate user plan:",
            options=plan_keys,
            index=current_idx,
            format_func=lambda k: PLANS[k]["label"],
            disabled=(st.session_state.stage == "testing"),
        )
        if chosen != st.session_state.active_plan:
            st.session_state.active_plan = chosen
            st.rerun()
        if st.session_state.stage == "testing":
            st.caption("Finish or exit the active test to switch plans.")
        else:
            st.caption("Set `DEV_MODE = False` in `app.py` before production launch.")
    return st.session_state.active_plan


def has_premium_for(plan_key: str, modality: Modality) -> bool:
    return modality in PLANS[plan_key]["premium_modalities"]


def start_new_exam(
    modality: Modality,
    exam_mode: str,
    session_is_free: bool,
    allowed_levels: list[int],
    target_questions: int,
    time_limit_minutes: int | None,
    instant_feedback: bool,
    max_audio_plays: int | None,
    strict_audio_lock: bool,
    avoid_seen: bool,
    include_ids: set[str] | None = None,
) -> None:
    seen_ids = set(load_seen_history()[modality]) if (avoid_seen and not session_is_free) else set()
    engine = DLPTAdaptiveEngine(
        modality=modality,
        target_questions=target_questions,
        time_limit_minutes=time_limit_minutes,
        allowed_levels=allowed_levels,
        exclude_ids=seen_ids,
        include_ids=include_ids,
    )
    engine.start()

    st.session_state.engine = engine
    st.session_state.modality = modality
    st.session_state.exam_mode = exam_mode
    st.session_state.session_is_free = session_is_free
    st.session_state.instant_feedback = instant_feedback
    st.session_state.max_audio_plays = max_audio_plays
    st.session_state.strict_audio_lock = strict_audio_lock
    st.session_state.current_passage = engine.get_next_passage()
    st.session_state.passage_num = 1
    st.session_state.passage_graded_result = None
    st.session_state.history = []
    st.session_state.completion_logged = False
    st.session_state.stage = "testing" if st.session_state.current_passage else "results"

    log_telemetry(
        st.session_state.telemetry_session_id,
        "exam_start",
        modality=modality,
        details=f"mode={exam_mode}",
        webhook_url=_get_webhook_url(),
    )


@st.fragment(run_every="1s")
def render_live_timer() -> None:
    engine: DLPTAdaptiveEngine = st.session_state.engine
    remaining = engine.remaining_seconds()

    if remaining is None:
        elapsed = engine.elapsed_seconds()
        st.markdown(
            f"<div style='text-align:center; font-weight:600; font-size:1.05rem;'>"
            f"Untimed &nbsp;|&nbsp; Elapsed: {format_clock(elapsed)}</div>",
            unsafe_allow_html=True,
        )
        return

    color = "#c0392b" if remaining <= 300 else "inherit"
    st.markdown(
        f"<div style='text-align:center; font-weight:600; font-size:1.05rem; color:{color};'>"
        f"Time remaining: {format_clock(remaining)}</div>",
        unsafe_allow_html=True,
    )
    if remaining <= 0 and st.session_state.stage == "testing":
        st.session_state.stage = "results"
        trigger_full_rerun()


def render_controlled_audio_player(
    audio_path: Path,
    passage_id: str,
    max_plays: int | None,
    strict_lock: bool = False,
) -> None:
    """Renders an exam-locked HTML5 player with optional Strict DLPT completion lock."""
    if not audio_path.exists():
        st.error(f"Missing audio file: `{audio_path.name}`. Run `backfill_audio.py` to render it.")
        return

    if max_plays is None:
        st.caption("Unlimited replays enabled (Focus Mode)")
        st.audio(str(audio_path), format="audio/mp3")
        return

    audio_b64 = base64.b64encode(audio_path.read_bytes()).decode("ascii")
    safe_id = re.sub(r"[^a-zA-Z0-9_]", "_", passage_id)
    strict_js = "true" if strict_lock else "false"

    html = f"""
    <div style="font-family: system-ui, -apple-system, sans-serif; border: 1px solid #d0d7de;
                border-radius: 10px; padding: 16px; background: #f8f9fa;">
      <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:12px;">
        <span style="font-weight:600; font-size:0.95rem; color:#1f2937;">Official Audio Player</span>
        <span id="badge_{safe_id}" style="font-size:0.85rem; font-weight:600; padding:3px 10px;
              border-radius:999px; background:#e0f2fe; color:#0369a1;">
          Plays remaining: {max_plays} of {max_plays}
        </span>
      </div>

      <audio id="audio_{safe_id}" preload="auto">
        <source src="data:audio/mp3;base64,{audio_b64}" type="audio/mp3" />
      </audio>

      <div style="display:flex; align-items:center; gap:12px;">
        <button id="btn_{safe_id}" type="button"
          style="background:#1d4ed8; color:white; border:none; border-radius:6px;
                 padding:9px 18px; font-size:0.92rem; font-weight:600; cursor:pointer;">
          ▶ Play Audio
        </button>
        <div style="flex:1; background:#e5e7eb; height:10px; border-radius:999px; overflow:hidden;">
          <div id="bar_{safe_id}" style="width:0%; height:100%; background:#2563eb; transition:width 0.15s;"></div>
        </div>
        <span id="time_{safe_id}" style="font-size:0.82rem; color:#4b5563; min-width:76px; text-align:right;">
          0:00 / 0:00
        </span>
      </div>

      <div id="status_{safe_id}" style="margin-top:8px; font-size:0.82rem; color:#6b7280;">
        Playback cannot be paused or rewound once started.
      </div>
      <div id="strict_{safe_id}" style="margin-top:5px; font-size:0.82rem; font-weight:600; color:#b45309;"></div>
    </div>

    <script>
      (function() {{
        const startKey = "dlpt_started_{safe_id}";
        const doneKey = "dlpt_completed_{safe_id}";
        const maxPlays = {max_plays};
        const strictLock = {strict_js};

        const audio = document.getElementById("audio_{safe_id}");
        const btn = document.getElementById("btn_{safe_id}");
        const badge = document.getElementById("badge_{safe_id}");
        const bar = document.getElementById("bar_{safe_id}");
        const timeEl = document.getElementById("time_{safe_id}");
        const statusEl = document.getElementById("status_{safe_id}");
        const strictEl = document.getElementById("strict_{safe_id}");

        let playsStarted = parseInt(sessionStorage.getItem(startKey) || "0", 10);
        let playsCompleted = parseInt(sessionStorage.getItem(doneKey) || "0", 10);

        function fmt(sec) {{
          if (!isFinite(sec)) return "0:00";
          const m = Math.floor(sec / 60);
          const s = Math.floor(sec % 60);
          return m + ":" + (s < 10 ? "0" + s : s);
        }}

        function syncNextButtonLock() {{
          if (!strictLock) return;
          const locked = playsCompleted < maxPlays;
          try {{
            const parentDoc = window.parent.document;
            const buttons = parentDoc.querySelectorAll("button");
            buttons.forEach((b) => {{
              const txt = (b.innerText || "").trim();
              if (txt === "Next →" || txt === "Check Answers") {{
                if (locked) {{
                  b.style.pointerEvents = "none";
                  b.style.opacity = "0.42";
                  b.title = "Strict DLPT Mode: Finish all " + maxPlays + " full audio plays to unlock.";
                }} else {{
                  b.style.pointerEvents = "";
                  b.style.opacity = "";
                  b.title = "";
                }}
              }}
            }});
          }} catch (e) {{
            // Ignore cross-origin restriction if ever hosted in an external frame
          }}
        }}

        function updateUI(isPlaying) {{
          const left = Math.max(0, maxPlays - playsStarted);
          badge.textContent = "Plays remaining: " + left + " of " + maxPlays;

          if (left === 0 && !isPlaying) {{
            badge.style.background = "#fee2e2";
            badge.style.color = "#991b1b";
            btn.disabled = true;
            btn.textContent = "Audio Locked";
            btn.style.background = "#9ca3af";
            btn.style.cursor = "not-allowed";
            statusEl.textContent = "Maximum plays reached for this passage.";
          }} else if (isPlaying) {{
            btn.disabled = true;
            btn.textContent = "Playing...";
            btn.style.background = "#60a5fa";
            btn.style.cursor = "default";
            statusEl.textContent = "Listen carefully — audio is playing.";
          }} else {{
            btn.disabled = false;
            btn.textContent = playsStarted === 0 ? "▶ Play Audio" : "▶ Play Again";
            btn.style.background = "#1d4ed8";
            btn.style.cursor = "pointer";
          }}

          if (strictLock) {{
            if (playsCompleted < maxPlays) {{
              strictEl.style.color = "#b45309";
              strictEl.textContent =
                "🔒 Strict DLPT Mode: Complete all " + maxPlays +
                " full plays to unlock Next (" + playsCompleted + "/" + maxPlays + " finished).";
            }} else {{
              strictEl.style.color = "#15803d";
              strictEl.textContent = "✅ All " + maxPlays + " full plays completed — Next is unlocked.";
            }}
          }} else {{
            strictEl.textContent = "";
          }}

          syncNextButtonLock();
        }}

        audio.addEventListener("loadedmetadata", () => {{
          timeEl.textContent = "0:00 / " + fmt(audio.duration);
        }});

        audio.addEventListener("timeupdate", () => {{
          if (audio.duration) {{
            bar.style.width = ((audio.currentTime / audio.duration) * 100) + "%";
            timeEl.textContent = fmt(audio.currentTime) + " / " + fmt(audio.duration);
          }}
        }});

        audio.addEventListener("ended", () => {{
          bar.style.width = "100%";
          playsCompleted = Math.min(maxPlays, playsCompleted + 1);
          sessionStorage.setItem(doneKey, String(playsCompleted));
          updateUI(false);
        }});

        btn.addEventListener("click", () => {{
          if (playsStarted >= maxPlays || !audio.paused) return;
          playsStarted += 1;
          sessionStorage.setItem(startKey, String(playsStarted));
          audio.currentTime = 0;
          bar.style.width = "0%";
          audio.play();
          updateUI(true);
        }});

        updateUI(false);
        if (strictLock) {{
          // Re-apply lock cleanly after Streamlit radio-button reruns without interrupting audio
          setInterval(syncNextButtonLock, 250);
        }}
      }})();
    </script>
    """
    components.html(html, height=168 if strict_lock else 148)


def render_start_screen(plan_key: str) -> None:
    st.title("DLPT5-CA French Simulator (ILR 1-2 Beta)")
    st.caption(f"Active Plan: **{PLANS[plan_key]['label']}**")
    st.divider()

    col_setup, col_summary = st.columns([1.2, 1], gap="large")

    with col_setup:
        st.subheader("1. Choose Modality")
        modality_label = st.radio(
            "Modality",
            options=["Reading Comprehension", "Listening Comprehension"],
            horizontal=True,
            label_visibility="collapsed",
        )
        modality: Modality = "reading" if modality_label.startswith("Reading") else "listening"
        is_premium_modality = has_premium_for(plan_key, modality)

        st.subheader("2. Choose Exam Mode")
        if is_premium_modality:
            exam_mode = st.radio(
                "Exam Mode",
                options=["Full DLPT5-CA Exam", "ILR Focus Mode"],
                horizontal=True,
                label_visibility="collapsed",
            )
        else:
            exam_mode = "Beta Testers Mode"
            st.radio(
                "Exam Mode",
                options=["Beta Testers Mode"],
                index=0,
                disabled=True,
                label_visibility="collapsed",
            )
            modality_short = "Reading" if modality == "reading" else "Listening"
            st.info(
                f"You are previewing {modality_short} comprehension on the Beta Tester mode. "
                "Please leave your feedback."
            )

        is_focus = is_premium_modality and exam_mode == "ILR Focus Mode"

        st.subheader("3. Session Options")
        strict_audio_lock = False

        if not is_premium_modality:
            allowed_levels = [1, 2]
            target_questions = FREE_DIAGNOSTIC_SPEC["target_questions"]
            time_limit_minutes: int | None = FREE_DIAGNOSTIC_SPEC["time_limit_minutes"]
            instant_feedback = False
            max_audio_plays: int | None = 2 if modality == "listening" else None
            avoid_seen = False

            st.caption(
                f"Adaptive ILR 1–2 • 5 passages (7 questions) • 25-minute clock • "
                f"**{target_questions} questions** • **{time_limit_minutes}-minute** clock"
                + (" • **2-play audio limit**" if modality == "listening" else "")
            )
            if modality == "listening":
                strict_audio_lock = st.toggle(
                    "Strict DLPT Audio Lock (must finish both full plays before Next unlocks)",
                    value=True,
                    help="Mirrors the real DLPT5-CA, where examinees cannot skip ahead until both full audio plays finish.",
                )

        elif not is_focus:
            avoid_seen = st.checkbox(
                "Avoid previously seen passages (ensures fresh tests)",
                value=True,
            )
            official = OFFICIAL_DEFAULTS[modality]
            allowed_levels = [1, 2, 3, 4]
            target_questions = official["target_questions"]
            time_limit_minutes = official["time_limit_minutes"]
            instant_feedback = False
            max_audio_plays = 2 if modality == "listening" else None

            st.info(
                f"**Official DLPT5-CA {modality_label} Spec:** "
                f"Adaptive ILR 1–4 (starts at ILR 2) • **{target_questions} questions** • "
                f"**180-minute** clock"
                + (" • **2-play audio limit**" if modality == "listening" else "")
            )
            if modality == "listening":
                strict_audio_lock = st.toggle(
                    "Strict DLPT Audio Lock (must finish both full plays before Next unlocks)",
                    value=True,
                    help="On the real DLPT5-CA, you cannot advance until you listen to the audio all the way through both times. Turn off if you prefer to move on early.",
                )

        else:
            avoid_seen = st.checkbox(
                "Avoid previously seen passages (ensures fresh drills)",
                value=True,
            )
            allowed_levels = st.multiselect(
                "Target ILR Levels",
                options=[1, 2, 3, 4],
                default=[3, 4],
                format_func=lambda x: f"ILR {x}",
            )
            if not allowed_levels:
                st.warning("Select at least one ILR level to start Focus Mode.")

            target_questions = st.slider(
                "Target number of questions",
                min_value=5,
                max_value=PREMIUM_MAX_QUESTIONS,
                value=15,
            )

            use_timer = st.toggle("Enable countdown timer", value=False)
            if use_timer:
                time_limit_minutes = st.slider(
                    "Time limit (minutes)", min_value=15, max_value=180, value=60, step=15
                )
            else:
                time_limit_minutes = None

            instant_feedback = st.toggle(
                "Show correct answers & justifications immediately after each passage",
                value=False,
                help="Off = wait until the final Score Report. On = reveal answers and transcript after each passage.",
            )

            if modality == "listening":
                play_choice = st.radio(
                    "Audio playback limit",
                    options=["2 plays (Official)", "1 play (Hardcore)", "Unlimited"],
                    horizontal=True,
                )
                max_audio_plays = {"1 play (Hardcore)": 1, "2 plays (Official)": 2, "Unlimited": None}[
                    play_choice
                ]
                if max_audio_plays is not None:
                    strict_audio_lock = st.toggle(
                        f"Strict DLPT Audio Lock (must finish all {max_audio_plays} full play(s) before continuing)",
                        value=False,
                        help="Locks Next / Check Answers until every allowed audio play finishes completely.",
                    )
            else:
                max_audio_plays = None

    # Live bank preview
    free_samples = load_or_create_free_sample_ids()
    include_ids = None if is_premium_modality else set(free_samples[modality])

    seen_history = load_seen_history()
    seen_ids = set(seen_history[modality]) if (avoid_seen and is_premium_modality) else set()
    preview_levels = [1, 2]
    preview = DLPTAdaptiveEngine(
        modality=modality,
        allowed_levels=preview_levels,
        exclude_ids=seen_ids,
        include_ids=include_ids,
    )
    avail = preview.available_counts_by_level()
    totals = preview.total_bank_counts
    selected_avail = sum(avail[lvl] for lvl in preview_levels)

    with col_summary:
        bank_heading = f"{modality_label} Bank" if is_premium_modality else f"{modality_label} Beta Pool"
        st.subheader(bank_heading)

        if sum(totals.values()) == 0:
            st.error(
                f"No passing `{modality}` passages found. Run your builder script"
                + (" (and `backfill_audio.py`)" if modality == "listening" else "")
                + " first."
            )
        else:
            label_word = "unseen" if is_premium_modality else "curated sample"
            st.success(f"**{selected_avail}** {label_word} passage(s) ready in your selected ILR range.")
            c1, c2, c3, c4 = st.columns(4)
            for col, lvl in zip([c1, c2, c3, c4], [1, 2, 3, 4]):
                marker = "" if lvl in preview_levels else " (off)"
                val = f"{avail[lvl]}/{totals[lvl]}" if is_premium_modality else str(avail[lvl])
                col.metric(f"ILR {lvl}{marker}", val)

            if is_premium_modality:
                st.caption("Showing **unseen / total** audited passages per level.")
                if 4 in preview_levels and avail[4] < 5:
                    st.warning(
                        f"Only **{avail[4]}** unseen ILR 4 passage(s) remain. "
                        "Reset Seen History below if you want a full ILR 4 ceiling on this run."
                    )
                seen_count = len(seen_history[modality])
                if seen_count > 0:
                    if st.button(f"Reset Seen {modality.capitalize()} History ({seen_count} seen)"):
                        reset_seen_history(modality)
                        st.rerun()
            else:
                st.caption("Beta Diagnostic draws from a fixed curated sample across ILR 1–4.")

        st.markdown("---")
        st.subheader("Rules")
        if not is_focus:
            audio_rule = ""
            if modality == "listening":
                audio_rule = (
                    "\n- **Strict DLPT Audio Lock ON:** You must listen to both full plays before **Next →** unlocks."
                    if strict_audio_lock
                    else "\n- **Audio freedom:** Capped at 2 plays, but you may click **Next →** as soon as all questions are answered."
                )
            st.markdown(
                f"""
- **Adaptive branching:** Opens at ILR 2 and adapts up or down after every passage.
- **Strict progression:** Answer **all** questions on screen to unlock **Next →**; no skipping or backtracking.
- **Blind difficulty:** ILR levels stay hidden until your final Score Report.{audio_rule}
                """
            )
        else:
            fb_text = (
                "Answers, justifications"
                + (", and transcript/audio replay" if modality == "listening" else "")
                + " reveal right after each passage."
                if instant_feedback
                else "All answers and justifications unlock together on the final Score Report."
            )
            st.markdown(
                f"""
- **Focused adaptive range:** Stays strictly inside your selected ILR levels.
- **Feedback mode:** {fb_text}
- **Zero API latency:** Loads directly from your local repository.
                """
            )

        st.write("")
        can_start = bool(allowed_levels) and selected_avail > 0
        btn_text = "Start Beta Version Test" if not is_premium_modality else "Start Session"
        if st.button(btn_text, type="primary", disabled=not can_start, use_container_width=True):
            start_new_exam(
                modality=modality,
                exam_mode=exam_mode,
                session_is_free=not is_premium_modality,
                allowed_levels=allowed_levels,
                target_questions=target_questions,
                time_limit_minutes=time_limit_minutes,
                instant_feedback=instant_feedback,
                max_audio_plays=max_audio_plays,
                strict_audio_lock=strict_audio_lock,
                avoid_seen=avoid_seen,
                include_ids=include_ids,
            )
            st.rerun()


def render_inline_feedback(passage, result: PassageResult) -> None:
    pct = round((result.num_correct / result.num_questions) * 100)
    st.markdown("---")
    st.markdown(
        f"#### Passage Review — ILR {passage.ilr_level} "
        f"({result.num_correct}/{result.num_questions} correct • {pct}%)"
    )

    if st.session_state.modality == "listening":
        with st.expander("French Transcript & Unlocked Audio Replay", expanded=True):
            audio_path = AUDIO_DIR / passage.audio_filename
            if audio_path.exists():
                st.audio(str(audio_path), format="audio/mp3")
            st.markdown(passage.transcript_russian.replace("\n", "  \n"))

    for q_idx, q in enumerate(passage.questions):
        user_ans = result.user_answers[q_idx]
        correct_ans = result.correct_answers[q_idx]
        badge = "✅ Correct" if user_ans == correct_ans else f"❌ Your answer: ({user_ans}) | Correct: ({correct_ans})"
        st.markdown(f"**Q{q_idx + 1}. {q.question_text}** — {badge}")
        for opt in ["A", "B", "C", "D"]:
            opt_text = getattr(q.options, opt)
            just_text = getattr(q.justifications, opt)
            prefix = "**[Correct]** " if opt == correct_ans else ""
            st.markdown(f"- **({opt})** {prefix}{opt_text}  \n  *{just_text}*")


def advance_to_next_passage(engine: DLPTAdaptiveEngine) -> None:
    st.session_state.passage_graded_result = None
    if engine.is_finished():
        st.session_state.current_passage = None
        st.session_state.stage = "results"
    else:
        st.session_state.current_passage = engine.get_next_passage()
        st.session_state.passage_num += 1


def render_testing_screen() -> None:
    engine: DLPTAdaptiveEngine = st.session_state.engine
    passage = st.session_state.current_passage
    modality: Modality = st.session_state.modality
    graded_result: PassageResult | None = st.session_state.passage_graded_result

    if passage is None or (graded_result is None and engine.is_finished()):
        st.session_state.stage = "results"
        st.rerun()
        return

    q_offset = engine.questions_answered - (graded_result.num_questions if graded_result else 0)
    q_start = q_offset + 1
    q_end = q_offset + len(passage.questions)

    bar_left, bar_mid, bar_right = st.columns([1.3, 1.1, 1.1])
    with bar_left:
        st.markdown(
            f"**Passage {st.session_state.passage_num}** &nbsp;|&nbsp; "
            f"Questions {q_start}–{q_end} (Target: {engine.target_questions})"
        )
    with bar_mid:
        render_live_timer()
    with bar_right:
        r1, r2 = st.columns([1.4, 1])
        with r1:
            if st.session_state.session_is_free:
                mode_tag = "Beta Version"
            elif st.session_state.exam_mode == "ILR Focus Mode":
                mode_tag = "Focus"
            else:
                mode_tag = "DLPT5-CA"
            st.markdown(
                f"<div style='text-align:right; color:#666; padding-top:4px;'>"
                f"{mode_tag} {modality.capitalize()}</div>",
                unsafe_allow_html=True,
            )
        with r2:
            with st.popover("🚩 Flag", use_container_width=True):
                flag_note = st.text_input(
                    "Describe issue (calibration, distractor, audio):",
                    key=f"flag_note_{passage.id}",
                )
                if st.button("Submit Flag", key=f"flag_btn_{passage.id}"):
                    ok = log_flagged_item(
                        modality,
                        passage.id,
                        passage.ilr_level,
                        flag_note or "Flagged without note",
                        webhook_url=_get_webhook_url(),
                    )
                    if ok:
                        st.success("Thanks! Feedback submitted.")
                    else:
                        st.error("Could not submit feedback right now. Please try again.")

    st.divider()

    col_left, col_right = st.columns([1.15, 1], gap="large")

    with col_left:
        if modality == "reading":
            f1, f2, f3 = st.columns([4, 0.7, 0.7])
            with f1:
                st.caption("Passage")
            with f2:
                if st.button("A-", key=f"fminus_{passage.id}", use_container_width=True):
                    st.session_state.font_size = max(13, st.session_state.font_size - 2)
                    st.rerun()
            with f3:
                if st.button("A+", key=f"fplus_{passage.id}", use_container_width=True):
                    st.session_state.font_size = min(26, st.session_state.font_size + 2)
                    st.rerun()

            with st.container(height=540, border=True):
                st.markdown(f"*{passage.orientation}*")
                body_html = format_russian_paragraphs(passage.passage_russian).replace("\n", "<br>")
                st.markdown(
                    f"<div style='font-size:{st.session_state.font_size}px; line-height:1.65;'>"
                    f"{body_html}</div>",
                    unsafe_allow_html=True,
                )
                st.markdown(
                    "<hr style='border:1px solid #c0392b; margin-top:24px; margin-bottom:6px;'>"
                    "<span style='color:#2c3e50; font-size:0.85rem;'>End of this passage</span>",
                    unsafe_allow_html=True,
                )
        else:
            with st.container(height=580, border=True):
                st.markdown(f"**Orientation:** *{passage.orientation}*")
                st.write("")
                audio_path = AUDIO_DIR / passage.audio_filename
                render_controlled_audio_player(
                    audio_path=audio_path,
                    passage_id=passage.id,
                    max_plays=st.session_state.max_audio_plays,
                    strict_lock=(st.session_state.strict_audio_lock and graded_result is None),
                )
                st.write("")
                st.text_area(
                    "Scratchpad / Notes (clears when you move to the next passage)",
                    height=245,
                    key=f"scratch_{passage.id}",
                    placeholder="Jot down names, numbers, dates, or speaker stances while listening...",
                )

    selected_answers: list[str | None] = []
    with col_right:
        with st.container(height=580, border=True):
            for idx, q in enumerate(passage.questions):
                q_num = q_start + idx
                st.markdown(f"**{q_num}. {q.question_text}**")
                option_labels = {
                    "A": f"(A) {q.options.A}",
                    "B": f"(B) {q.options.B}",
                    "C": f"(C) {q.options.C}",
                    "D": f"(D) {q.options.D}",
                }
                choice = st.radio(
                    label=f"Question {q_num}",
                    options=["A", "B", "C", "D"],
                    format_func=lambda k, labels=option_labels: labels[k],
                    index=None,
                    key=f"ans_{passage.id}_{idx}",
                    disabled=(graded_result is not None),
                    label_visibility="collapsed",
                )
                selected_answers.append(choice)
                st.write("")

            if graded_result is not None:
                render_inline_feedback(passage, graded_result)
            else:
                st.markdown(
                    "<hr style='border:1px solid #c0392b; margin-top:16px; margin-bottom:6px;'>"
                    "<span style='color:#2c3e50; font-size:0.85rem;'>End of questions for this passage</span>",
                    unsafe_allow_html=True,
                )

    all_answered = all(a is not None for a in selected_answers)
    nav_left, nav_right = st.columns([3, 1])

    if graded_result is None:
        with nav_left:
            if not all_answered:
                st.caption("Answer all questions on this screen to continue.")
            elif modality == "listening" and st.session_state.strict_audio_lock:
                st.caption("Strict DLPT Audio Lock is active — complete all audio plays to unlock the button.")
        with nav_right:
            btn_label = "Check Answers" if st.session_state.instant_feedback else "Next →"
            if st.button(btn_label, type="primary", disabled=not all_answered, use_container_width=True):
                result = engine.submit_answers(passage, selected_answers)  # type: ignore[arg-type]
                if not st.session_state.session_is_free:
                    mark_passage_seen(modality, passage.id)
                st.session_state.history.append((passage, result))

                log_telemetry(
                    st.session_state.telemetry_session_id,
                    "passage_next",
                    modality=modality,
                    elapsed_sec=int(engine.elapsed_seconds()),
                    details=(
                        f"p={st.session_state.passage_num}, id={passage.id}, "
                        f"ilr={passage.ilr_level}, score={result.num_correct}/{result.num_questions}"
                    ),
                    webhook_url=_get_webhook_url(),
                )

                if st.session_state.instant_feedback:
                    st.session_state.passage_graded_result = result
                else:
                    advance_to_next_passage(engine)
                st.rerun()
    else:
        with nav_left:
            st.caption("Review the justifications above, then continue when ready.")
        with nav_right:
            next_label = "Finish & Score Report →" if engine.is_finished() else "Next Passage →"
            if st.button(next_label, type="primary", use_container_width=True):
                advance_to_next_passage(engine)
                st.rerun()


def render_results_screen() -> None:
    engine: DLPTAdaptiveEngine = st.session_state.engine
    summary = engine.calculate_summary()
    modality: Modality = summary["modality"]

    if not st.session_state.get("completion_logged"):
        st.session_state.completion_logged = True
        log_telemetry(
            st.session_state.telemetry_session_id,
            "exam_complete",
            modality=modality,
            elapsed_sec=int(summary["elapsed_sec"]),
            details=(
                f"est_ilr={summary['estimated_ilr']}, "
                f"score={summary['total_correct']}/{summary['total_questions']}, "
                f"acc={summary['accuracy_pct']}%"
            ),
            webhook_url=_get_webhook_url(),
        )

    title_prefix = "Free Diagnostic Complete" if st.session_state.session_is_free else "Session Complete"
    st.title(f"{title_prefix} — {modality.capitalize()} Score Report")
    st.divider()

    m1, m2, m3, m4 = st.columns(4)
    ilr_label = "Estimated ILR (Focus)" if summary["is_focus_mode"] else "Estimated ILR Rating"
    m1.metric(ilr_label, summary["estimated_ilr"])
    m2.metric("Overall Score", f"{summary['total_correct']} / {summary['total_questions']}")
    m3.metric("Accuracy", f"{summary['accuracy_pct']}%")
    m4.metric("Time Taken", format_clock(summary["elapsed_sec"]))

    if summary["adaptive_path"]:
        trail = " → ".join(f"ILR {lvl}" for lvl in summary["adaptive_path"])
        st.caption(f"**Adaptive Path:** {trail}")

    if st.session_state.session_is_free:
        st.info(
            "**Ready for the full DLPT5-CA experience?** Upgrade to Premium to unlock full 35-question "
            "adaptive exams, targeted **ILR 3–4 Focus Mode** drills, instant per-passage review, "
            "and 250+ fresh passages across Reading and Listening."
        )

    st.subheader("Performance by ILR Level")
    level_cols = st.columns(4)
    for idx, lvl in enumerate([1, 2, 3, 4]):
        stats = summary["by_level"][lvl]
        with level_cols[idx]:
            if stats["total"] > 0:
                pct = round((stats["correct"] / stats["total"]) * 100, 1)
                st.metric(f"ILR {lvl}", f"{pct}%", f"{stats['correct']}/{stats['total']} correct")
            else:
                st.metric(f"ILR {lvl}", "—", "Not reached")

    st.divider()
    h_left, h_right = st.columns([2, 1])
    with h_left:
        st.subheader("Answer Review & Justifications")
    with h_right:
        missed_only = st.toggle("Show missed questions only", value=False)

    shown_any = False
    for p_idx, (passage, result) in enumerate(st.session_state.history, start=1):
        has_miss = result.num_correct < result.num_questions
        if missed_only and not has_miss:
            continue
        shown_any = True

        header = (
            f"Passage {p_idx} — ILR {passage.ilr_level} | {passage.topic} "
            f"({result.num_correct}/{result.num_questions} correct)"
        )
        with st.expander(header, expanded=has_miss):
            st.markdown(f"*{passage.orientation}*")
            if modality == "reading":
                st.markdown(format_russian_paragraphs(passage.passage_russian))
            else:
                audio_path = AUDIO_DIR / passage.audio_filename
                if audio_path.exists():
                    st.audio(str(audio_path), format="audio/mp3")
                st.markdown("**French Transcript:**")
                st.markdown(passage.transcript_russian.replace("\n", "  \n"))

            st.divider()
            for q_idx, q in enumerate(passage.questions):
                user_ans = result.user_answers[q_idx]
                correct_ans = result.correct_answers[q_idx]
                is_right = user_ans == correct_ans
                if missed_only and is_right:
                    continue

                badge = "✅ Correct" if is_right else f"❌ Your answer: ({user_ans}) | Correct: ({correct_ans})"
                st.markdown(f"**Q{q_idx + 1}. {q.question_text}** — {badge}")
                for opt in ["A", "B", "C", "D"]:
                    opt_text = getattr(q.options, opt)
                    just_text = getattr(q.justifications, opt)
                    prefix = "**[Correct]** " if opt == correct_ans else ""
                    st.markdown(f"- **({opt})** {prefix}{opt_text}  \n  *{just_text}*")
                st.write("")

    if missed_only and not shown_any:
        st.success("Perfect score—no missed questions to review!")

    st.divider()
    if st.button("Return to Start Screen", type="primary"):
        st.session_state.stage = "start"
        st.rerun()


def main() -> None:
    init_state()
    plan_key = render_dev_sidebar()
    if st.session_state.stage == "start":
        render_start_screen(plan_key)
    elif st.session_state.stage == "testing":
        render_testing_screen()
    else:
        render_results_screen()


if __name__ == "__main__":
    main()