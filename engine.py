import json
import os
import random
import time
import requests
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv

from schemas import DLPTListeningPassage, DLPTPassage

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
DATA_DIR = Path(os.getenv("DLPT_DATA_DIR", BASE_DIR))

READING_BANK_DIR = DATA_DIR / "question_bank"
LISTENING_BANK_DIR = DATA_DIR / "listening_bank"
AUDIO_DIR = LISTENING_BANK_DIR / "audio"
SEEN_HISTORY_FILE = DATA_DIR / "seen_history.json"
FLAGGED_ITEMS_FILE = DATA_DIR / "flagged_items.jsonl"
FREE_SAMPLE_FILE = DATA_DIR / "free_sample_ids.json"

# Exported for backward compatibility with helper scripts
BANK_DIR = READING_BANK_DIR

Modality = Literal["reading", "listening"]
PassageRecord = DLPTPassage | DLPTListeningPassage

OFFICIAL_DEFAULTS = {
    "reading": {"target_questions": 35, "time_limit_minutes": 180},
    "listening": {"target_questions": 35, "time_limit_minutes": 180},
}

# Curated Free Diagnostic slice size per ILR level (10 passages/modality)
FREE_SLICE_QUOTA = {1: 2, 2: 2, 3: 3, 4: 3}


@dataclass
class PassageResult:
    passage_id: str
    ilr_level: int
    topic: str
    user_answers: list[str]
    correct_answers: list[str]
    num_correct: int
    num_questions: int


def load_seen_history() -> dict[str, list[str]]:
    if not SEEN_HISTORY_FILE.exists():
        return {"reading": [], "listening": []}
    try:
        data = json.loads(SEEN_HISTORY_FILE.read_text(encoding="utf-8"))
        return {
            "reading": list(data.get("reading", [])),
            "listening": list(data.get("listening", [])),
        }
    except Exception:
        return {"reading": [], "listening": []}


def save_seen_history(history: dict[str, list[str]]) -> None:
    SEEN_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
    SEEN_HISTORY_FILE.write_text(
        json.dumps(history, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def mark_passage_seen(modality: Modality, passage_id: str) -> None:
    history = load_seen_history()
    if passage_id not in history[modality]:
        history[modality].append(passage_id)
        save_seen_history(history)


def reset_seen_history(modality: Modality | None = None) -> None:
    history = load_seen_history()
    if modality is None:
        history = {"reading": [], "listening": []}
    else:
        history[modality] = []
    save_seen_history(history)


def log_flagged_item(
    modality: Modality,
    passage_id: str,
    ilr_level: int,
    note: str,
    webhook_url: str | None = None,
) -> bool:
    entry = {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "modality": modality,
        "passage_id": passage_id,
        "ilr_level": ilr_level,
        "note": note.strip(),
    }
    if webhook_url:
        try:
            resp = requests.post(webhook_url, json=entry, timeout=8)
            return resp.ok
        except Exception:
            return False

    FLAGGED_ITEMS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with FLAGGED_ITEMS_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return True

def log_telemetry(
    session_id: str,
    event: str,
    modality: str = "",
    elapsed_sec: int = 0,
    details: str = "",
    webhook_url: str | None = None,
) -> None:
    if not webhook_url:
        return
    payload = {
        "type": "telemetry",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "session_id": session_id,
        "event": event,
        "modality": modality,
        "elapsed_sec": int(elapsed_sec),
        "details": details,
    }

    def _send():
        try:
            requests.post(webhook_url, json=payload, timeout=5)
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()

def _select_starter_slice(modality: Modality) -> list[str]:
    """Deterministically picks a balanced starter slice (2/2/3/3 across ILR 1-4) for the Free tier."""
    bank_dir = READING_BANK_DIR if modality == "reading" else LISTENING_BANK_DIR
    model_cls = DLPTPassage if modality == "reading" else DLPTListeningPassage
    buckets: dict[int, list[str]] = {1: [], 2: [], 3: [], 4: []}

    if not bank_dir.exists():
        return []

    for path in sorted(bank_dir.glob("*.json")):
        if path.stem.endswith("_FAILED"):
            continue
        try:
            passage = model_cls.model_validate(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
        if not passage.audit.passed:
            continue
        if modality == "listening":
            audio_path = AUDIO_DIR / passage.audio_filename
            if not audio_path.exists() or audio_path.stat().st_size == 0:
                continue
        if len(buckets[passage.ilr_level]) < FREE_SLICE_QUOTA[passage.ilr_level]:
            buckets[passage.ilr_level].append(passage.id)

    selected: list[str] = []
    for lvl in (1, 2, 3, 4):
        selected.extend(buckets[lvl])
    return selected


def load_or_create_free_sample_ids() -> dict[str, list[str]]:
    """Loads curated Free Diagnostic passage IDs (auto-creates free_sample_ids.json on first run)."""
    if FREE_SAMPLE_FILE.exists():
        try:
            data = json.loads(FREE_SAMPLE_FILE.read_text(encoding="utf-8"))
            if data.get("reading") or data.get("listening"):
                return {
                    "reading": list(data.get("reading", [])),
                    "listening": list(data.get("listening", [])),
                }
        except Exception:
            pass

    samples = {
        "reading": _select_starter_slice("reading"),
        "listening": _select_starter_slice("listening"),
    }
    FREE_SAMPLE_FILE.parent.mkdir(parents=True, exist_ok=True)
    FREE_SAMPLE_FILE.write_text(json.dumps(samples, ensure_ascii=False, indent=2), encoding="utf-8")
    return samples


class DLPTAdaptiveEngine:
    """Dual-modality (Reading & Listening) DLPT5-CA adaptive engine with ILR Focus and tier slicing."""

    def __init__(
        self,
        modality: Modality = "reading",
        bank_dir: Path | None = None,
        target_questions: int | None = None,
        time_limit_minutes: int | None = 180,
        allowed_levels: list[int] | None = None,
        exclude_ids: set[str] | None = None,
        include_ids: set[str] | None = None,
    ):
        self.modality: Modality = modality
        self.bank_dir: Path = bank_dir or (
            READING_BANK_DIR if modality == "reading" else LISTENING_BANK_DIR
        )
        defaults = OFFICIAL_DEFAULTS[modality]
        self.target_questions: int = (
            target_questions if target_questions is not None else defaults["target_questions"]
        )
        self.time_limit_sec: int | None = (
            time_limit_minutes * 60 if (time_limit_minutes and time_limit_minutes > 0) else None
        )
        self.allowed_levels: list[int] = sorted(set(allowed_levels or [1, 2, 3, 4]))
        self.exclude_ids: set[str] = set(exclude_ids or set())
        self.include_ids: set[str] | None = set(include_ids) if include_ids is not None else None

        self.passages_by_level: dict[int, list[PassageRecord]] = {1: [], 2: [], 3: [], 4: []}
        self.total_bank_counts: dict[int, int] = {1: 0, 2: 0, 3: 0, 4: 0}
        self._load_bank()

        self.current_level: int = 2 if 2 in self.allowed_levels else self.allowed_levels[0]
        self.used_ids: set[str] = set()
        self.results: list[PassageResult] = []
        self.questions_answered: int = 0
        self.start_time: float | None = None

    def _load_bank(self) -> None:
        if not self.bank_dir.exists():
            return

        model_cls = DLPTPassage if self.modality == "reading" else DLPTListeningPassage

        for path in sorted(self.bank_dir.glob("*.json")):
            if path.stem.endswith("_FAILED"):
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                passage = model_cls.model_validate(raw)
            except Exception:
                continue

            if not passage.audit.passed:
                continue

            if self.modality == "listening":
                audio_path = AUDIO_DIR / passage.audio_filename
                if not audio_path.exists() or audio_path.stat().st_size == 0:
                    continue

            if self.include_ids is not None and passage.id not in self.include_ids:
                continue

            self.total_bank_counts[passage.ilr_level] += 1

            if passage.ilr_level in self.allowed_levels and passage.id not in self.exclude_ids:
                self.passages_by_level[passage.ilr_level].append(passage)

        for level_list in self.passages_by_level.values():
            random.shuffle(level_list)

    def total_available_passages(self) -> int:
        return sum(len(self.passages_by_level[lvl]) for lvl in self.allowed_levels)

    def available_counts_by_level(self) -> dict[int, int]:
        return {lvl: len(self.passages_by_level[lvl]) for lvl in [1, 2, 3, 4]}

    def start(self) -> None:
        self.start_time = time.perf_counter()

    def elapsed_seconds(self) -> float:
        if self.start_time is None:
            return 0.0
        return max(0.0, time.perf_counter() - self.start_time)

    def remaining_seconds(self) -> float | None:
        if self.time_limit_sec is None:
            return None
        if self.start_time is None:
            return float(self.time_limit_sec)
        return max(0.0, self.time_limit_sec - self.elapsed_seconds())

    def is_finished(self) -> bool:
        rem = self.remaining_seconds()
        if rem is not None and rem <= 0:
            return True
        if self.questions_answered >= self.target_questions:
            return True
        return self._peek_next_level() is None

    def _peek_next_level(self) -> int | None:
        candidates = sorted(
            self.allowed_levels,
            key=lambda lvl: (abs(lvl - self.current_level), -lvl),
        )
        for lvl in candidates:
            if any(p.id not in self.used_ids for p in self.passages_by_level[lvl]):
                return lvl
        return None

    def get_next_passage(self) -> PassageRecord | None:
        if self.is_finished():
            return None
        level = self._peek_next_level()
        if level is None:
            return None
        for passage in self.passages_by_level[level]:
            if passage.id not in self.used_ids:
                self.used_ids.add(passage.id)
                return passage
        return None

    def submit_answers(self, passage: PassageRecord, user_answers: list[str]) -> PassageResult:
        if len(user_answers) != len(passage.questions):
            raise ValueError("All questions on the passage must be answered before advancing.")

        normalized = [a.strip().upper() for a in user_answers]
        if any(a not in {"A", "B", "C", "D"} for a in normalized):
            raise ValueError("Answers must be A, B, C, or D.")

        correct_answers = [q.correct_answer for q in passage.questions]
        num_correct = sum(u == c for u, c in zip(normalized, correct_answers))
        num_questions = len(correct_answers)
        accuracy = num_correct / num_questions

        result = PassageResult(
            passage_id=passage.id,
            ilr_level=passage.ilr_level,
            topic=passage.topic,
            user_answers=normalized,
            correct_answers=correct_answers,
            num_correct=num_correct,
            num_questions=num_questions,
        )
        self.results.append(result)
        self.questions_answered += num_questions

        idx = self.allowed_levels.index(self.current_level)
        if accuracy >= 0.75 and idx < len(self.allowed_levels) - 1:
            self.current_level = self.allowed_levels[idx + 1]
        elif accuracy < 0.50 and idx > 0:
            self.current_level = self.allowed_levels[idx - 1]

        return result

    def calculate_summary(self) -> dict:
        by_level = {lvl: {"correct": 0, "total": 0} for lvl in [1, 2, 3, 4]}
        for r in self.results:
            by_level[r.ilr_level]["correct"] += r.num_correct
            by_level[r.ilr_level]["total"] += r.num_questions

        base_level = 0
        for lvl in [1, 2, 3, 4]:
            stats = by_level[lvl]
            if stats["total"] > 0 and (stats["correct"] / stats["total"]) >= 0.70:
                base_level = lvl
            elif stats["total"] > 0:
                break

        ilr_rating = str(base_level)
        next_level = base_level + 1
        if next_level <= 4:
            nxt = by_level[next_level]
            if nxt["total"] > 0 and (nxt["correct"] / nxt["total"]) >= 0.50:
                ilr_rating = f"{base_level}+"

        total_correct = sum(r.num_correct for r in self.results)
        total_questions = sum(r.num_questions for r in self.results)

        return {
            "modality": self.modality,
            "is_focus_mode": set(self.allowed_levels) != {1, 2, 3, 4},
            "allowed_levels": self.allowed_levels,
            "estimated_ilr": ilr_rating,
            "total_correct": total_correct,
            "total_questions": total_questions,
            "accuracy_pct": round((total_correct / total_questions) * 100, 1) if total_questions else 0.0,
            "by_level": by_level,
            "adaptive_path": [r.ilr_level for r in self.results],
            "elapsed_sec": self.elapsed_seconds(),
        }