from typing import Literal
from pydantic import BaseModel, Field


class PassageDraft(BaseModel):
    """Output of Step 1 (Author Call): Russian passage only, no questions."""
    ilr_level: int = Field(description="Target ILR level (1, 2, 3, or 4).")
    orientation: str = Field(
        description="Short English context statement, e.g., 'From a newspaper article'."
    )
    topic: str = Field(description="Brief topic tag in English, e.g., 'Urban transit'.")
    passage_russian: str = Field(
        description="Authentic Russian text matching the target ILR rubric."
    )


class AnswerOptions(BaseModel):
    A: str
    B: str
    C: str
    D: str


class QuestionItem(BaseModel):
    question_text: str = Field(
        description="Complete question or incomplete statement in English."
    )
    options: AnswerOptions
    correct_answer: Literal["A", "B", "C", "D"]
    justifications: AnswerOptions = Field(
        description="Brief explanation for why each option (A-D) is correct or incorrect."
    )


class QuestionSet(BaseModel):
    """Output of Step 2 (Item Writer Call): English questions for the Russian passage."""
    questions: list[QuestionItem]


class AuditResult(BaseModel):
    """Output of Step 3 (Auditor Call): Strict DLI-style difficulty calibration check."""
    passed: bool = Field(
        description="True only if both the passage and all questions match the target ILR level."
    )
    estimated_ilr: float = Field(
        description="Estimated ILR level (e.g., 1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0)."
    )
    issues: list[str] = Field(
        description="Specific flaws in length, register, implicitness, or distractors."
    )


class DLPTPassage(BaseModel):
    """Final combined record saved to question_bank/ as JSON."""
    id: str
    ilr_level: Literal[1, 2, 3, 4]
    orientation: str
    topic: str
    passage_russian: str
    questions: list[QuestionItem]
    audit: AuditResult

class StepTelemetry(BaseModel):
    step: str
    model_used: str
    attempts_on_model: int
    total_attempts: int
    duration_sec: float
    prompt_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    total_tokens: int = 0


class PipelineTelemetry(BaseModel):
    total_duration_sec: float
    total_tokens: int
    steps: list[StepTelemetry]


class DLPTPassage(BaseModel):
    """Final combined record saved to question_bank/ as JSON."""
    id: str
    ilr_level: Literal[1, 2, 3, 4]
    orientation: str
    topic: str
    passage_russian: str
    questions: list[QuestionItem]
    audit: AuditResult
    telemetry: PipelineTelemetry

class DialogueTurn(BaseModel):
    """A single spoken line for TTS rendering."""
    speaker: Literal["male", "female"] = Field(
        description="Voice role for TTS rendering: 'male' or 'female'."
    )
    text: str = Field(
        description="Spoken Russian text for this turn. Plain speech only—no stage directions or markdown."
    )


class ListeningDraft(BaseModel):
    """Output of Step 1 (Listening Script Author Call): Russian audio script only."""
    ilr_level: int = Field(description="Target ILR level (1, 2, 3, or 4).")
    orientation: str = Field(
        description="Short English context statement, e.g., 'From a radio interview'."
    )
    topic: str = Field(description="Brief topic tag in English, e.g., 'Remote work policy'.")
    turns: list[DialogueTurn] = Field(
        description="Ordered spoken dialogue turns (1 turn for monologue/voicemail, 2+ for dialogue)."
    )


class DLPTListeningPassage(BaseModel):
    """Final combined Listening record saved to listening_bank/ as JSON."""
    id: str
    ilr_level: Literal[1, 2, 3, 4]
    orientation: str
    topic: str
    audio_filename: str
    turns: list[DialogueTurn]
    transcript_russian: str
    questions: list[QuestionItem]
    audit: AuditResult
    telemetry: PipelineTelemetry | None = None