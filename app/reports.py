"""AI Meeting Report generation, schema validation, retries, and lifecycle orchestration."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select

from . import db, feedback, pdf_report, screenshots
from .models import (
    DemoSession,
    Escalation,
    EscalationStatus,
    MeetingFeedback,
    MeetingReport,
    MeetingScreenshot,
    Product,
    ReportStatus,
    SessionMode,
    SessionStatus,
    User,
)

log = logging.getLogger("metamate.reports")

_inflight_reports: set[str] = set()
_background_tasks: set[asyncio.Task] = set()


class ExecutiveSummaryDraft(BaseModel):
    why_customer_joined: str = "Not discussed"
    main_topics_discussed: list[str] = Field(default_factory=list)
    product_features_demonstrated: list[str] = Field(default_factory=list)
    important_customer_questions: list[str] = Field(default_factory=list)
    main_explanations_provided: list[str] = Field(default_factory=list)
    overall_outcome: str = "Not enough information"
    not_discussed: list[str] = Field(default_factory=list)


class RequirementItem(BaseModel):
    description: str
    related_feature: str = "Not discussed"
    stated_priority: str = "Not discussed"
    conversation_refs: list[int] = Field(default_factory=list)


class FeatureItem(BaseModel):
    feature_name: str
    what_was_demonstrated: str
    related_question: str = "Not discussed"
    screenshot_refs: list[str] = Field(default_factory=list)
    conversation_refs: list[int] = Field(default_factory=list)


class QAItem(BaseModel):
    customer_question: str
    answer_provided: str = "Not answered"
    answered_by: Literal["AI_AGENT", "SUPPORT_PERSON", "BOTH", "UNANSWERED"] = "UNANSWERED"
    resolution_status: Literal["RESOLVED", "PARTIALLY_RESOLVED", "UNRESOLVED"] = "UNRESOLVED"
    conversation_refs: list[int] = Field(default_factory=list)


class SupportPersonCommDraft(BaseModel):
    support_person_name: str
    reason_for_assistance: str = "Not discussed"
    explanation_provided: str = "Not enough information"
    follow_up_clarifications: str = "Not discussed"
    question_resolved: str = "Not enough information"
    conversation_refs: list[int] = Field(default_factory=list)


class UnansweredQuestionItem(BaseModel):
    question: str
    context: str = "Not discussed"
    reason_unresolved: str = "Not enough information"
    suggested_followup_action: str = "Follow up with customer"
    conversation_refs: list[int] = Field(default_factory=list)


class CustomerFeedbackDraft(BaseModel):
    positive_feedback: list[str] = Field(default_factory=list)
    concerns: list[str] = Field(default_factory=list)
    objections: list[str] = Field(default_factory=list)
    feature_requests: list[str] = Field(default_factory=list)
    complaints: list[str] = Field(default_factory=list)
    summary_note: str = "Not enough information"


class FollowUpActionItem(BaseModel):
    action_description: str
    related_item: str = "Not discussed"
    responsible_team: Literal[
        "Sales", "Business Analyst", "Product Team", "Support Team", "Engineering Team"
    ] = "Support Team"
    priority: str = "Not discussed"
    status: Literal["OPEN", "COMPLETED"] = "OPEN"
    assigned_owner: str | None = None


class LLMReportDraft(BaseModel):
    executive_summary: ExecutiveSummaryDraft
    customer_requirements: list[RequirementItem] = Field(default_factory=list)
    product_features_demonstrated: list[FeatureItem] = Field(default_factory=list)
    questions_and_answers: list[QAItem] = Field(default_factory=list)
    support_person_communication: SupportPersonCommDraft | None = None
    support_person_contributions: list[SupportPersonCommDraft] = Field(default_factory=list)
    unanswered_questions: list[UnansweredQuestionItem] = Field(default_factory=list)
    customer_feedback: CustomerFeedbackDraft = Field(default_factory=CustomerFeedbackDraft)
    follow_up_actions: list[FollowUpActionItem] = Field(default_factory=list)


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _duration_parts(started_at: datetime | None, ended_at: datetime | None) -> tuple[str, int]:
    if not started_at or not ended_at:
        return "0m 0s", 0
    total = max(0, int((ended_at - started_at).total_seconds()))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}h {mins}m {secs}s", total
    return f"{mins}m {secs}s", total


def extract_communication(
    transcript: list | None,
    *,
    customer_name: str,
    support_name: str | None,
    user_name_map: dict[str, str] | None = None,
) -> list[dict]:
    """Filter persisted transcript to strictly customer-facing communication in chronological order."""
    items: list[dict] = []
    seq = 0
    for raw in transcript or []:
        if not isinstance(raw, dict):
            continue
        speaker = str(raw.get("speaker") or "").strip().upper()
        action = str(raw.get("action") or "").strip().lower()
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        if speaker == "SYSTEM" or action in {
            "meeting_ended",
            "participant_joined",
            "support_left",
            "ai_resumed",
            "ai_resume_failed",
            "internal_log",
            "teammate_command",
        }:
            continue
        uid_str = str(raw.get("user_id") or "").strip()
        explicit_name = str(raw.get("speaker_name") or "").strip()
        if speaker == "PROSPECT":
            role = "CUSTOMER"
            name = explicit_name or customer_name or "Customer"
        elif speaker == "AGENT":
            role = "AI_AGENT"
            name = "MetaMate AI"
        elif speaker in {"TEAMMATE", "SUPPORT_PERSON"}:
            if text.lower().endswith("joined the call"):
                continue
            role = "SUPPORT_PERSON"
            name = (
                explicit_name
                or (user_name_map.get(uid_str) if user_name_map and uid_str else None)
                or support_name
                or "Support Person"
            )
        else:
            continue
        seq += 1
        entry = {
            "seq": seq,
            "speaker_name": name,
            "speaker_role": role,
            "text": text,
            "timestamp": raw.get("timestamp"),
        }
        if uid_str:
            entry["speaker_user_id"] = uid_str
        items.append(entry)
    return items


def extract_meeting_timeline(transcript: list | None) -> list[dict]:
    """Extract chronological handoff/takeover/end timeline milestones (not customer dialogue)."""
    timeline: list[dict] = []
    for raw in transcript or []:
        if not isinstance(raw, dict):
            continue
        action = str(raw.get("action") or "").strip().lower()
        text = str(raw.get("text") or "").strip()
        ts = raw.get("timestamp")
        if action in {"participant_joined", "support_left", "ai_resumed", "ai_resume_failed", "meeting_ended"}:
            timeline.append({
                "event": action,
                "label": text or action.replace("_", " ").title(),
                "timestamp": ts,
            })
        elif str(raw.get("speaker") or "").upper() == "TEAMMATE" and text.lower().endswith("joined the call"):
            timeline.append({
                "event": "participant_joined",
                "label": text,
                "timestamp": ts,
            })
    return timeline


def _collect_support_participants(s, demo: DemoSession) -> tuple[list[dict], dict[str, str], str | None]:
    """Return (support_participants, user_name_map, display_support_names)."""
    accepted_esc = s.scalars(
        select(Escalation)
        .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.ACCEPTED)
        .order_by(Escalation.joined_at.asc(), Escalation.pinged_at.asc())
    ).all()
    user_cache: dict[uuid.UUID, User] = {}
    if demo.assigned_teammate_id:
        u = s.get(User, demo.assigned_teammate_id)
        if u:
            user_cache[u.id] = u
    for esc in accepted_esc:
        for uid in (esc.teammate_id, esc.invited_by_user_id):
            if uid and uid not in user_cache:
                u = s.get(User, uid)
                if u:
                    user_cache[uid] = u

    user_name_map = {str(uid): u.full_name for uid, u in user_cache.items()}
    participants: list[dict] = []
    ordered_names: list[str] = []

    for esc in accepted_esc:
        u = user_cache.get(esc.teammate_id) if esc.teammate_id else None
        inviter = user_cache.get(esc.invited_by_user_id) if esc.invited_by_user_id else None
        name = u.full_name if u else "Support Person"
        if name not in ordered_names:
            ordered_names.append(name)
        joined = esc.joined_at or esc.pinged_at
        left = esc.left_at or demo.ended_at
        dur_str, dur_secs = _duration_parts(joined, left) if joined and left else ("—", 0)
        participants.append({
            "support_person_id": str(esc.teammate_id) if esc.teammate_id else "",
            "name": name,
            "role": (u.department or u.role.value) if u else "Support",
            "department": u.department if u else None,
            "designation": u.designation if u else None,
            "expertise": u.specialty if u else None,
            "joined_at": _iso(esc.joined_at),
            "left_at": _iso(esc.left_at),
            "duration": dur_str,
            "duration_seconds": dur_secs,
            "invitation_status": "LEFT" if esc.left_at else esc.status.value,
            "invitation_kind": esc.invitation_kind or "AI_HANDOFF",
            "invited_by": inviter.full_name if inviter else ("MetaMate AI" if (esc.invitation_kind or "AI_HANDOFF") == "AI_HANDOFF" else None),
            "invitation_reason": esc.trigger_reason,
        })

    if not participants and demo.assigned_teammate_id and demo.assigned_teammate_id in user_cache:
        u = user_cache[demo.assigned_teammate_id]
        ordered_names.append(u.full_name)
        participants.append({
            "support_person_id": str(u.id),
            "name": u.full_name,
            "role": u.department or u.role.value,
            "department": u.department,
            "designation": u.designation,
            "expertise": u.specialty,
            "joined_at": _iso(demo.started_at),
            "left_at": _iso(demo.ended_at),
            "duration": _duration_parts(demo.started_at, demo.ended_at)[0],
            "duration_seconds": _duration_parts(demo.started_at, demo.ended_at)[1],
            "invitation_status": "LEFT" if demo.ended_at else "ACCEPTED",
            "invitation_kind": "AI_HANDOFF",
            "invited_by": "MetaMate AI",
            "invitation_reason": "Human assistance",
        })

    display_names = ", ".join(ordered_names) if ordered_names else None
    return participants, user_name_map, display_names


def _build_meeting_context(session_id: uuid.UUID) -> dict:
    with db.session_scope() as s:
        demo = s.get(DemoSession, session_id)
        if demo is None:
            raise ValueError("Meeting session not found")
        if demo.status not in {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}:
            raise RuntimeError("Meeting is still active; reports are generated only after the meeting ends")

        product = s.get(Product, demo.product_id) if demo.product_id else None
        accepted_esc = s.scalars(
            select(Escalation)
            .where(Escalation.session_id == demo.id, Escalation.status == EscalationStatus.ACCEPTED)
            .order_by(Escalation.pinged_at.asc())
        ).all()
        support_participants, user_name_map, support_name = _collect_support_participants(s, demo)
        comms = extract_communication(
            demo.transcript,
            customer_name=demo.prospect_name or "Customer",
            support_name=support_name,
            user_name_map=user_name_map,
        )
        has_support_msg = any(c["speaker_role"] == "SUPPORT_PERSON" for c in comms)
        support_participated = bool(
            demo.mode == SessionMode.AI_WITH_HUMAN
            or demo.assigned_teammate_id is not None
            or len(accepted_esc) > 0
            or has_support_msg
        )

        shot_rows = s.scalars(
            select(MeetingScreenshot)
            .where(MeetingScreenshot.session_id == demo.id)
            .order_by(MeetingScreenshot.captured_at.asc())
        ).all()
        shots = [screenshots.screenshot_out(r) for r in shot_rows]
        timeline = extract_meeting_timeline(demo.transcript)
        fb_row = s.scalar(select(MeetingFeedback).where(MeetingFeedback.meeting_id == demo.id))
        customer_fb = feedback.feedback_out(fb_row, support_participated=support_participated)

        duration_str, duration_secs = _duration_parts(demo.started_at, demo.ended_at)
        now = datetime.now(timezone.utc)

        overview = {
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "product_id": str(demo.product_id) if demo.product_id else "",
            "product_name": product.name if product else "",
            "customer_name": demo.prospect_name or "Customer",
            "customer_email": demo.prospect_email or "Not provided",
            "meeting_date": demo.started_at.strftime("%Y-%m-%d") if demo.started_at else "",
            "meeting_start_time": _iso(demo.started_at),
            "meeting_end_time": _iso(demo.ended_at),
            "meeting_duration": duration_str,
            "duration_seconds": duration_secs,
            "support_person_name": support_name if support_participated else None,
            "support_persons": support_participants if support_participated else [],
            "support_participated": support_participated,
            "report_generation_date": now.isoformat(),
            "meeting_status": demo.status.value,
        }
        escalations_info = [
            {
                "reason": esc.trigger_reason,
                "customer_question": esc.prospect_question,
            }
            for esc in accepted_esc
        ]
        return {
            "overview": overview,
            "communication": comms,
            "timeline": timeline,
            "customer_feedback_submission": customer_fb,
            "screenshots": shots,
            "support_participated": support_participated,
            "support_name": support_name,
            "support_participants": support_participants if support_participated else [],
            "escalations": escalations_info,
        }


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        lines = txt.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        txt = "\n".join(lines).strip()
    return txt


def _build_llm_prompt(context: dict, validation_error: str = "") -> str:
    overview = context["overview"]
    llm_meta = {
        "product_name": overview["product_name"],
        "customer_role_label": "Customer",
        "support_person_participated": context["support_participated"],
        "support_person_name": context["support_name"] if context["support_participated"] else None,
        "support_participants": context.get("support_participants") or [],
        "accepted_escalations": context["escalations"],
        "meeting_duration": overview["meeting_duration"],
    }
    # Redact prospect identity/email when sending prompt context if needed; keep transcript factual.
    llm_comms = [
        {
            "seq": item["seq"],
            "speaker_role": item["speaker_role"],
            "speaker_label": (
                "Customer"
                if item["speaker_role"] == "CUSTOMER"
                else item["speaker_name"]
            ),
            "text": item["text"],
            "timestamp": item["timestamp"],
        }
        for item in context["communication"]
    ]
    llm_shots = [
        {
            "id": sh["id"],
            "feature_name": sh["feature_name"],
            "description": sh["description"],
            "category": sh["category"],
            "page_title": sh["page_title"],
            "captured_at": sh["captured_at"],
            "transcript_seq": sh["transcript_seq"],
            "captured_by": sh["captured_by"],
        }
        for sh in context["screenshots"]
    ]
    retry_note = ""
    if validation_error:
        retry_note = f"\nPREVIOUS OUTPUT FAILED VALIDATION ({validation_error}). Return strictly valid JSON matching every field.\n"

    return f"""You are generating a factual post-meeting business report for a MetaMate product demonstration.

CRITICAL EVIDENCE RULES:
1. Use ONLY the supplied meeting metadata, transcript, and screenshot metadata below.
2. NEVER fabricate conversation messages, customer requirements, product capabilities, commitments, priorities, or metrics.
3. Reference transcript entries ONLY using their exact integer `seq` numbers in `conversation_refs`, and screenshots ONLY using their exact `id` strings in `screenshot_refs`.
4. Do NOT claim a feature was demonstrated solely because a screenshot exists unless the transcript also supports what was shown or discussed.
5. Use "Not discussed" when a topic was not raised, and "Not enough information" when evidence is insufficient.
6. Set `support_person_communication` to null when `support_person_participated` is false.
7. Never invent named assignees for follow-up actions. Leave `assigned_owner` null unless support_person_name is clearly identified and responsible.
8. Return ONLY valid JSON with these top-level keys:
{{
  "executive_summary": {{
    "why_customer_joined": "string",
    "main_topics_discussed": ["string"],
    "product_features_demonstrated": ["string"],
    "important_customer_questions": ["string"],
    "main_explanations_provided": ["string"],
    "overall_outcome": "string",
    "not_discussed": ["string"]
  }},
  "customer_requirements": [
    {{"description": "string", "related_feature": "string", "stated_priority": "string", "conversation_refs": [1]}}
  ],
  "product_features_demonstrated": [
    {{"feature_name": "string", "what_was_demonstrated": "string", "related_question": "string", "screenshot_refs": ["uuid"], "conversation_refs": [1]}}
  ],
  "questions_and_answers": [
    {{"customer_question": "string", "answer_provided": "string", "answered_by": "AI_AGENT|SUPPORT_PERSON|BOTH|UNANSWERED", "resolution_status": "RESOLVED|PARTIALLY_RESOLVED|UNRESOLVED", "conversation_refs": [1]}}
  ],
  "support_person_communication": null or {{
    "support_person_name": "string",
    "reason_for_assistance": "string",
    "explanation_provided": "string",
    "follow_up_clarifications": "string",
    "question_resolved": "string",
    "conversation_refs": [1]
  }},
  "support_person_contributions": [
    {{
      "support_person_name": "string",
      "reason_for_assistance": "string",
      "explanation_provided": "string",
      "follow_up_clarifications": "string",
      "question_resolved": "string",
      "conversation_refs": [1]
    }}
  ],
  "unanswered_questions": [
    {{"question": "string", "context": "string", "reason_unresolved": "string", "suggested_followup_action": "string", "conversation_refs": [1]}}
  ],
  "customer_feedback": {{
    "positive_feedback": ["string"],
    "concerns": ["string"],
    "objections": ["string"],
    "feature_requests": ["string"],
    "complaints": ["string"],
    "summary_note": "string"
  }},
  "follow_up_actions": [
    {{"action_description": "string", "related_item": "string", "responsible_team": "Sales|Business Analyst|Product Team|Support Team|Engineering Team", "priority": "string", "status": "OPEN|COMPLETED", "assigned_owner": null}}
  ]
}}
{retry_note}
MEETING METADATA:
{json.dumps(llm_meta, indent=2)}

CHRONOLOGICAL CONVERSATION TRANSCRIPT:
{json.dumps(llm_comms, indent=2)}

SCREENSHOT METADATA:
{json.dumps(llm_shots, indent=2)}
"""


async def _call_groq(prompt: str) -> tuple[str, str, str]:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GROQ_API_KEY not configured")
    models = [
        os.getenv("REPORT_GROQ_MODEL") or os.getenv("GROQ_MODEL") or "openai/gpt-oss-120b",
        "openai/gpt-oss-20b",
    ]
    last_err: Exception | None = None
    async with httpx.AsyncClient(timeout=45) as client:
        for model in dict.fromkeys(m.strip() for m in models if m and m.strip()):
            try:
                r = await client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": [
                            {"role": "system", "content": "You output strictly valid JSON adhering to factual report instructions."},
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": 0.1,
                        "max_tokens": 3500,
                        "response_format": {"type": "json_object"},
                    },
                )
                r.raise_for_status()
                content = r.json()["choices"][0]["message"]["content"]
                return content, "groq", model
            except Exception as exc:
                last_err = exc
                log.warning("Groq report model %s failed: %s", model, exc)
    raise RuntimeError(f"Groq report generation failed: {last_err}")


async def _call_gemini(prompt: str, shots: list[dict]) -> tuple[str, str, str]:
    api_key = os.getenv("GOOGLE_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("GOOGLE_API_KEY not configured")
    model = (os.getenv("REPORT_GEMINI_MODEL") or os.getenv("GEMINI_MODEL") or "gemini-flash-lite-latest").strip()
    parts: list[dict[str, Any]] = [{"text": prompt}]
    # Attach up to 4 demonstration screenshots when available for multimodal verification.
    for shot in shots[:4]:
        try:
            loaded = screenshots.get_screenshot_bytes(shot["session_id"], shot["id"])
            if loaded:
                raw, mime = loaded
                parts.append({
                    "inlineData": {
                        "mimeType": mime or "image/jpeg",
                        "data": base64.b64encode(raw).decode("ascii"),
                    }
                })
        except Exception:
            continue

    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            url,
            params={"key": api_key},
            json={
                "contents": [{"parts": parts}],
                "generationConfig": {
                    "temperature": 0.1,
                    "responseMimeType": "application/json",
                },
            },
        )
        r.raise_for_status()
        data = r.json()
        text = data["candidates"][0]["content"]["parts"][0]["text"]
        return text, "google", model


async def _invoke_llm_json(context: dict, validation_error: str = "") -> tuple[str, str, str]:
    prompt = _build_llm_prompt(context, validation_error=validation_error)
    pref = (os.getenv("REPORT_LLM_PROVIDER") or "auto").strip().lower()
    errors: list[str] = []

    if pref in {"auto", "groq"} and os.getenv("GROQ_API_KEY"):
        try:
            return await _call_groq(prompt)
        except Exception as exc:
            errors.append(str(exc))

    if pref in {"auto", "gemini", "google"} and os.getenv("GOOGLE_API_KEY"):
        try:
            return await _call_gemini(prompt, context["screenshots"])
        except Exception as exc:
            errors.append(str(exc))

    raise RuntimeError("; ".join(errors) or "No LLM API key configured for report generation")


def _assemble_report(context: dict, draft: LLMReportDraft) -> dict:
    comms = context["communication"]
    shots = context["screenshots"]
    valid_seqs = {c["seq"] for c in comms}
    valid_shots = {s["id"] for s in shots}
    support_participated = context["support_participated"]
    support_name = context["support_name"]

    def _clean_seqs(refs: list[int]) -> list[int]:
        return [r for r in refs if r in valid_seqs]

    reqs = []
    for r in draft.customer_requirements:
        item = r.model_dump()
        item["conversation_refs"] = _clean_seqs(item["conversation_refs"])
        reqs.append(item)

    feats = []
    for f in draft.product_features_demonstrated:
        item = f.model_dump()
        item["conversation_refs"] = _clean_seqs(item["conversation_refs"])
        item["screenshot_refs"] = [sid for sid in item["screenshot_refs"] if sid in valid_shots]
        feats.append(item)

    qas = []
    for q in draft.questions_and_answers:
        item = q.model_dump()
        item["conversation_refs"] = _clean_seqs(item["conversation_refs"])
        if not support_participated and item["answered_by"] == "SUPPORT_PERSON":
            item["answered_by"] = "AI_AGENT"
        qas.append(item)

    support_comm: dict | None = None
    support_participants_out: list[dict] = []
    if support_participated:
        if draft.support_person_communication is not None:
            support_comm = draft.support_person_communication.model_dump()
            support_comm["support_person_name"] = support_name or support_comm["support_person_name"]
            support_comm["conversation_refs"] = _clean_seqs(support_comm["conversation_refs"])
        else:
            esc = context["escalations"][0] if context["escalations"] else {}
            support_msgs = [c for c in comms if c["speaker_role"] == "SUPPORT_PERSON"]
            support_comm = {
                "support_person_name": support_name or "Support Person",
                "reason_for_assistance": esc.get("customer_question") or esc.get("reason") or "Not discussed",
                "explanation_provided": " ".join(c["text"] for c in support_msgs) or "Not enough information",
                "follow_up_clarifications": "Not discussed",
                "question_resolved": "Not enough information",
                "conversation_refs": [c["seq"] for c in support_msgs],
            }

        draft_by_name = {
            c.support_person_name.strip().lower(): c.model_dump()
            for c in (draft.support_person_contributions or [])
            if c.support_person_name
        }
        for sp in context.get("support_participants") or []:
            sp_item = dict(sp)
            sp_id = sp_item.get("support_person_id") or ""
            sp_name_l = (sp_item.get("name") or "").strip().lower()
            sp_msgs = [
                c for c in comms
                if c["speaker_role"] == "SUPPORT_PERSON"
                and (
                    (sp_id and c.get("speaker_user_id") == sp_id)
                    or (sp_name_l and (c.get("speaker_name") or "").strip().lower() == sp_name_l)
                )
            ]
            matched_draft = draft_by_name.get(sp_name_l)
            sp_item["conversation_refs"] = (
                _clean_seqs(matched_draft.get("conversation_refs") or [])
                if matched_draft
                else [c["seq"] for c in sp_msgs]
            )
            if not sp_item["conversation_refs"] and sp_msgs:
                sp_item["conversation_refs"] = [c["seq"] for c in sp_msgs]
            sp_item["message_count"] = len(sp_msgs)
            sp_item["contribution"] = (
                matched_draft.get("explanation_provided")
                if matched_draft and matched_draft.get("explanation_provided")
                else (" ".join(c["text"] for c in sp_msgs) if sp_msgs else "Joined live call")
            )
            sp_item["question_resolved"] = (
                matched_draft.get("question_resolved")
                if matched_draft and matched_draft.get("question_resolved")
                else (support_comm.get("question_resolved") if support_comm else "Not enough information")
            )
            support_participants_out.append(sp_item)

    unanswered = []
    for u in draft.unanswered_questions:
        item = u.model_dump()
        item["conversation_refs"] = _clean_seqs(item["conversation_refs"])
        unanswered.append(item)

    actions = []
    allowed_owners = {sp["name"] for sp in support_participants_out if sp.get("name")}
    if support_name:
        allowed_owners.add(support_name)
    for a in draft.follow_up_actions:
        item = a.model_dump()
        if item.get("assigned_owner") and item["assigned_owner"] not in allowed_owners:
            item["assigned_owner"] = None
        actions.append(item)

    feedback = draft.customer_feedback.model_dump()
    if not any([
        feedback["positive_feedback"],
        feedback["concerns"],
        feedback["objections"],
        feedback["feature_requests"],
        feedback["complaints"],
    ]):
        feedback["summary_note"] = feedback.get("summary_note") or "Not enough information"

    return {
        "meeting_overview": context["overview"],
        "executive_summary": draft.executive_summary.model_dump(),
        "chronological_communication": comms,
        "meeting_timeline": context.get("timeline") or [],
        "customer_requirements": reqs,
        "product_features_demonstrated": feats,
        "questions_and_answers": qas,
        "support_person_communication": support_comm,
        "support_participants": support_participants_out,
        "unanswered_questions": unanswered,
        "customer_feedback": feedback,
        "customer_feedback_submission": context.get("customer_feedback_submission") or {},
        "follow_up_actions": actions,
        "demonstration_screenshots": shots,
    }


def _empty_transcript_draft(context: dict) -> LLMReportDraft:
    support_comm = None
    if context["support_participated"]:
        esc = context["escalations"][0] if context["escalations"] else {}
        support_comm = SupportPersonCommDraft(
            support_person_name=context["support_name"] or "Support Person",
            reason_for_assistance=esc.get("customer_question") or esc.get("reason") or "Not discussed",
            explanation_provided="Not enough information",
            follow_up_clarifications="Not discussed",
            question_resolved="Not enough information",
        )
    return LLMReportDraft(
        executive_summary=ExecutiveSummaryDraft(
            why_customer_joined="Not enough information",
            main_topics_discussed=[],
            product_features_demonstrated=[],
            important_customer_questions=[],
            main_explanations_provided=[],
            overall_outcome="No customer-facing conversation messages were recorded during this session.",
            not_discussed=["No conversation messages recorded"],
        ),
        support_person_communication=support_comm,
        customer_feedback=CustomerFeedbackDraft(summary_note="Not enough information"),
    )


def ensure_pending_report(meeting_id: str | uuid.UUID) -> dict | None:
    """Create a PENDING MeetingReport row if missing. Never creates duplicate report rows."""
    if not db.enabled():
        return None
    mid = uuid.UUID(str(meeting_id))
    with db.session_scope() as s:
        demo = s.get(DemoSession, mid)
        if demo is None:
            return None
        row = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        if row is None:
            row = MeetingReport(
                meeting_id=mid,
                status=ReportStatus.PENDING,
                pdf_status="PENDING",
                generation_attempts=0,
            )
            s.add(row)
            s.flush()
        return _report_out(row, demo)


async def generate_report_for_meeting(
    meeting_id: str | uuid.UUID,
    *,
    force_retry: bool = False,
) -> dict:
    """Run LLM structured report generation + automatic PDF rendering with failure isolation."""
    mid = uuid.UUID(str(meeting_id))
    mid_str = str(mid)

    # Acquire or verify lock state in DB
    with db.session_scope() as s:
        demo = s.get(DemoSession, mid)
        if demo is None:
            raise ValueError("Meeting not found")
        if demo.status not in {SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED}:
            raise RuntimeError("Meeting is still active")

        report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid).with_for_update())
        if report is None:
            report = MeetingReport(meeting_id=mid, status=ReportStatus.PENDING, pdf_status="PENDING")
            s.add(report)
            s.flush()

        if report.status == ReportStatus.COMPLETED and not force_retry:
            if report.pdf_status != "COMPLETED" and report.report_data:
                return await regenerate_pdf_only(mid_str)
            return _report_out(report, demo)

        if report.status == ReportStatus.GENERATING and not force_retry:
            return _report_out(report, demo)

        report.status = ReportStatus.GENERATING
        report.error_message = None
        report.generation_attempts = (report.generation_attempts or 0) + 1
        s.flush()

    provider: str | None = None
    model_name: str | None = None
    try:
        context = await asyncio.to_thread(_build_meeting_context, mid)
        if not context["communication"]:
            draft = _empty_transcript_draft(context)
            provider = "deterministic"
            model_name = "empty-transcript"
        else:
            last_validation_err = ""
            draft = None
            for attempt in range(2):
                raw_json, provider, model_name = await _invoke_llm_json(context, validation_error=last_validation_err)
                try:
                    parsed = json.loads(_strip_json_fences(raw_json))
                    draft = LLMReportDraft.model_validate(parsed)
                    break
                except (json.JSONDecodeError, ValidationError) as exc:
                    last_validation_err = str(exc)[:400]
                    log.warning("Report JSON validation failed (attempt %d) for %s: %s", attempt + 1, mid_str, exc)
            if draft is None:
                raise RuntimeError(f"AI output failed validation: {last_validation_err}")

        final_report = _assemble_report(context, draft)
        summary_text = (
            final_report["executive_summary"].get("overall_outcome")
            or final_report["executive_summary"].get("why_customer_joined")
            or ""
        )
        now = datetime.now(timezone.utc)
        with db.session_scope() as s:
            report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid).with_for_update())
            demo = s.get(DemoSession, mid)
            assert report is not None and demo is not None
            report.status = ReportStatus.COMPLETED
            report.report_data = final_report
            report.summary = summary_text
            report.generated_at = now
            report.error_message = None
            report.model_provider = provider
            report.model_name = model_name
            report.pdf_status = "PENDING"
            s.flush()
    except Exception as exc:
        log.exception("Meeting report generation failed for %s", mid_str)
        with db.session_scope() as s:
            report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid).with_for_update())
            demo = s.get(DemoSession, mid)
            if report:
                report.status = ReportStatus.FAILED
                report.error_message = str(exc)[:1000]
                if provider:
                    report.model_provider = provider
                if model_name:
                    report.model_name = model_name
                s.flush()
                return _report_out(report, demo)
        raise

    return await regenerate_pdf_only(mid_str)


async def regenerate_pdf_only(meeting_id: str | uuid.UUID) -> dict:
    """Render/save PDF from already-completed `report_data` without regenerating the LLM report."""
    mid = uuid.UUID(str(meeting_id))
    with db.session_scope() as s:
        report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        demo = s.get(DemoSession, mid)
        if report is None or demo is None:
            raise ValueError("Report not found")
        if report.status != ReportStatus.COMPLETED or not report.report_data:
            raise RuntimeError("Structured report must be completed before PDF generation")
        report_data = dict(report.report_data)
        # Ensure screenshots list reflects current persisted evidence metadata
        report_data["demonstration_screenshots"] = screenshots.list_screenshots(mid)

    try:
        key, filename, size = await pdf_report.generate_and_store_pdf(str(mid), report_data)
        now = datetime.now(timezone.utc)
        with db.session_scope() as s:
            report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid).with_for_update())
            demo = s.get(DemoSession, mid)
            assert report is not None and demo is not None
            report.pdf_file_path = key
            report.pdf_file_name = filename
            report.pdf_generated_at = now
            report.pdf_status = "COMPLETED"
            report.pdf_file_size = size
            report.error_message = None
            s.flush()
            return _report_out(report, demo)
    except Exception as exc:
        log.exception("PDF generation failed for meeting %s", mid)
        with db.session_scope() as s:
            report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid).with_for_update())
            demo = s.get(DemoSession, mid)
            assert report is not None and demo is not None
            report.pdf_status = "FAILED"
            report.error_message = f"PDF generation failed: {str(exc)[:800]}"
            s.flush()
            return _report_out(report, demo)


def schedule_meeting_report(meeting_id: str | uuid.UUID, *, force_retry: bool = False) -> None:
    """Schedule non-blocking report + PDF generation after meeting termination."""
    if not db.enabled():
        return
    mid_str = str(meeting_id)
    if mid_str in _inflight_reports and not force_retry:
        return

    ensure_pending_report(mid_str)

    async def _runner():
        _inflight_reports.add(mid_str)
        try:
            delay = float(os.getenv("REPORT_SETTLE_DELAY_SECONDS", "0.25"))
            if delay > 0 and not force_retry:
                await asyncio.sleep(delay)
            await generate_report_for_meeting(mid_str, force_retry=force_retry)
        except Exception:
            log.exception("Background report runner crashed for %s", mid_str)
        finally:
            _inflight_reports.discard(mid_str)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_runner())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    except RuntimeError:
        log.debug("No running event loop to schedule background report for %s", mid_str)


async def sync_feedback_into_report(meeting_id: str | uuid.UUID) -> dict | None:
    """Attach submitted/skipped feedback to a completed report and refresh its PDF without re-running LLM."""
    mid = uuid.UUID(str(meeting_id))
    need_pdf_refresh = False
    with db.session_scope() as s:
        demo = s.get(DemoSession, mid)
        if demo is None:
            return None
        report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid).with_for_update())
        if report is None:
            return None
        fb_data = feedback.get_feedback_for_meeting(mid)
        if report.status == ReportStatus.COMPLETED and report.report_data:
            rd = dict(report.report_data)
            rd["customer_feedback_submission"] = fb_data
            rd["meeting_timeline"] = extract_meeting_timeline(demo.transcript)
            report.report_data = rd
            need_pdf_refresh = True
            s.flush()
    if need_pdf_refresh:
        return await regenerate_pdf_only(mid)
    return None


def schedule_feedback_report_sync(meeting_id: str | uuid.UUID) -> None:
    """Asynchronously refresh report_data + PDF when customer submits/skips post-call feedback."""
    if not db.enabled():
        return
    mid_str = str(meeting_id)

    async def _runner():
        try:
            await sync_feedback_into_report(mid_str)
        except Exception:
            log.exception("Failed syncing feedback into report for %s", mid_str)

    try:
        loop = asyncio.get_running_loop()
        task = loop.create_task(_runner())
        _background_tasks.add(task)
        task.add_done_callback(_background_tasks.discard)
    except RuntimeError:
        log.debug("No running event loop to sync feedback for %s", mid_str)


def list_reports_for_admin(
    *,
    search: str = "",
    product_id: str = "",
    customer: str = "",
    status: str = "",
    support_person_id: str = "",
    date_from: str = "",
    date_to: str = "",
    page: int = 1,
    limit: int = 20,
) -> dict:
    """List ended/completed demo meetings with report, PDF, transcript, and screenshot metadata."""
    from .store import init_and_seed

    init_and_seed()
    page = max(1, page)
    limit = max(1, min(100, limit))
    ended_statuses = [SessionStatus.ENDED, SessionStatus.COMPLETED, SessionStatus.FAILED]

    with db.session_scope() as s:
        stmt = (
            select(DemoSession, Product, User, MeetingReport)
            .outerjoin(Product, DemoSession.product_id == Product.id)
            .outerjoin(User, DemoSession.assigned_teammate_id == User.id)
            .outerjoin(MeetingReport, MeetingReport.meeting_id == DemoSession.id)
            .where(DemoSession.status.in_(ended_statuses))
        )

        if product_id.strip():
            try:
                stmt = stmt.where(DemoSession.product_id == uuid.UUID(product_id.strip()))
            except ValueError:
                stmt = stmt.where(Product.name.ilike(f"%{product_id.strip()}%"))

        if customer.strip():
            stmt = stmt.where(DemoSession.prospect_name.ilike(f"%{customer.strip()}%"))

        if support_person_id.strip():
            try:
                sp_uid = uuid.UUID(support_person_id.strip())
                esc_sessions = select(Escalation.session_id).where(
                    Escalation.teammate_id == sp_uid,
                    Escalation.status == EscalationStatus.ACCEPTED,
                )
                stmt = stmt.where(
                    (DemoSession.assigned_teammate_id == sp_uid) | (DemoSession.id.in_(esc_sessions))
                )
            except ValueError:
                stmt = stmt.where(User.full_name.ilike(f"%{support_person_id.strip()}%"))

        if status.strip():
            st_upper = status.strip().upper()
            if st_upper == "PENDING":
                stmt = stmt.where(
                    (MeetingReport.status == ReportStatus.PENDING) | (MeetingReport.id.is_(None))
                )
            elif st_upper in {"GENERATING", "COMPLETED", "FAILED"}:
                stmt = stmt.where(MeetingReport.status == ReportStatus(st_upper))

        if date_from.strip():
            try:
                dt_from = datetime.fromisoformat(date_from.strip()).replace(tzinfo=timezone.utc)
                stmt = stmt.where(DemoSession.started_at >= dt_from)
            except ValueError:
                pass
        if date_to.strip():
            try:
                dt_to = datetime.fromisoformat(date_to.strip()).replace(
                    hour=23, minute=59, second=59, tzinfo=timezone.utc
                )
                stmt = stmt.where(DemoSession.started_at <= dt_to)
            except ValueError:
                pass

        if search.strip():
            q = f"%{search.strip()}%"
            stmt = stmt.where(
                DemoSession.prospect_name.ilike(q)
                | DemoSession.room_name.ilike(q)
                | Product.name.ilike(q)
                | User.full_name.ilike(q)
            )

        rows = s.execute(stmt.order_by(DemoSession.started_at.desc())).all()
        total = len(rows)
        paged = rows[(page - 1) * limit : page * limit]

        # Count screenshots and load feedback statuses per returned meeting
        session_ids = [demo.id for demo, _p, _u, _r in paged]
        shot_counts: dict[uuid.UUID, int] = {}
        fb_statuses: dict[uuid.UUID, str] = {}
        if session_ids:
            cnt_rows = s.execute(
                select(MeetingScreenshot.session_id, func.count(MeetingScreenshot.id))
                .where(MeetingScreenshot.session_id.in_(session_ids))
                .group_by(MeetingScreenshot.session_id)
            ).all()
            shot_counts = {sid: int(c) for sid, c in cnt_rows}
            fb_rows = s.execute(
                select(MeetingFeedback.meeting_id, MeetingFeedback.status)
                .where(MeetingFeedback.meeting_id.in_(session_ids))
            ).all()
            fb_statuses = {mid: st for mid, st in fb_rows}

        items = []
        for demo, prod, teammate, report in paged:
            dur, _ = _duration_parts(demo.started_at, demo.ended_at)
            rep_status = report.status.value if report else "PENDING"
            pdf_status = report.pdf_status if report else "PENDING"
            pdf_available = bool(report and report.pdf_status == "COMPLETED" and report.pdf_file_path)
            sp_parts, sp_name_map, display_sp_names = _collect_support_participants(s, demo)
            eff_sp_name = display_sp_names or (teammate.full_name if teammate else None)
            items.append({
                "meeting_id": str(demo.id),
                "room_name": demo.room_name,
                "product_id": str(prod.id) if prod else "",
                "product_name": prod.name if prod else "Custom URL Demo",
                "customer_name": demo.prospect_name,
                "customer_email": demo.prospect_email,
                "meeting_date": demo.started_at.strftime("%Y-%m-%d") if demo.started_at else "",
                "started_at": _iso(demo.started_at),
                "ended_at": _iso(demo.ended_at),
                "duration": dur,
                "meeting_status": demo.status.value,
                "support_person_id": str(teammate.id) if teammate else None,
                "support_person_name": eff_sp_name,
                "support_participants": sp_parts,
                "report_id": str(report.id) if report else None,
                "report_status": rep_status,
                "pdf_status": pdf_status,
                "pdf_available": pdf_available,
                "pdf_file_name": report.pdf_file_name if report else None,
                "pdf_file_size": report.pdf_file_size if report else None,
                "generated_at": _iso(report.generated_at) if report else None,
                "error_message": report.error_message if report else None,
                "feedback_status": fb_statuses.get(demo.id, "NOT_SUBMITTED"),
                "screenshot_count": shot_counts.get(demo.id, 0),
                "message_count": len(
                    extract_communication(
                        demo.transcript,
                        customer_name=demo.prospect_name or "Customer",
                        support_name=eff_sp_name,
                        user_name_map=sp_name_map,
                    )
                ),
            })

        return {
            "data": items,
            "total": total,
            "page": page,
            "limit": limit,
            "pages": max(1, (total + limit - 1) // limit),
        }


def get_report_detail(meeting_id: str | uuid.UUID) -> dict | None:
    try:
        mid = uuid.UUID(str(meeting_id))
    except ValueError:
        return None
    with db.session_scope() as s:
        demo = s.get(DemoSession, mid)
        if demo is None:
            return None
        prod = s.get(Product, demo.product_id) if demo.product_id else None
        teammate = s.get(User, demo.assigned_teammate_id) if demo.assigned_teammate_id else None
        report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        shots = screenshots.list_screenshots(mid)
        timeline = extract_meeting_timeline(demo.transcript)
        fb_data = feedback.get_feedback_for_meeting(mid)
        sp_parts, sp_name_map, display_sp_names = _collect_support_participants(s, demo)
        eff_sp_name = display_sp_names or (teammate.full_name if teammate else None)
        comms = extract_communication(
            demo.transcript,
            customer_name=demo.prospect_name or "Customer",
            support_name=eff_sp_name,
            user_name_map=sp_name_map,
        )
        dur, _ = _duration_parts(demo.started_at, demo.ended_at)
        out = _report_out(report, demo) if report else {
            "id": None,
            "meeting_id": str(demo.id),
            "room_name": demo.room_name,
            "status": "PENDING",
            "pdf_status": "PENDING",
            "pdf_available": False,
            "pdf_file_name": None,
            "pdf_file_size": None,
            "pdf_generated_at": None,
            "generated_at": None,
            "summary": None,
            "report_data": None,
            "error_message": None,
            "generation_attempts": 0,
            "model_provider": None,
            "model_name": None,
        }
        out.update({
            "product_id": str(demo.product_id) if demo.product_id else "",
            "product_name": prod.name if prod else "Custom URL Demo",
            "customer_name": demo.prospect_name,
            "customer_email": demo.prospect_email,
            "support_person_name": eff_sp_name,
            "support_participants": sp_parts,
            "started_at": _iso(demo.started_at),
            "ended_at": _iso(demo.ended_at),
            "duration": dur,
            "meeting_status": demo.status.value,
            "customer_feedback": fb_data,
            "meeting_timeline": timeline,
            "screenshots": shots,
            "transcript": comms,
        })
        if out.get("report_data"):
            rd = dict(out["report_data"])
            rd["demonstration_screenshots"] = shots
            rd["customer_feedback_submission"] = fb_data
            rd["meeting_timeline"] = timeline
            if not rd.get("support_participants") and sp_parts:
                rd["support_participants"] = sp_parts
            out["report_data"] = rd
        return out


def get_report_pdf_bytes(meeting_id: str | uuid.UUID) -> tuple[bytes, str] | None:
    try:
        mid = uuid.UUID(str(meeting_id))
    except ValueError:
        return None
    from . import storage

    with db.session_scope() as s:
        report = s.scalar(select(MeetingReport).where(MeetingReport.meeting_id == mid))
        if report is None or report.pdf_status != "COMPLETED" or not report.pdf_file_path:
            return None
        key = report.pdf_file_path
        filename = report.pdf_file_name or f"metamate-report-{mid}.pdf"
    try:
        data = storage.get_storage().read_bytes(key)
        return data, filename
    except FileNotFoundError:
        return None


def _report_out(report: MeetingReport, demo: DemoSession | None) -> dict:
    return {
        "id": str(report.id),
        "meeting_id": str(report.meeting_id),
        "room_name": demo.room_name if demo else "",
        "status": report.status.value,
        "pdf_status": report.pdf_status,
        "pdf_available": bool(report.pdf_status == "COMPLETED" and report.pdf_file_path),
        "pdf_file_name": report.pdf_file_name,
        "pdf_file_size": report.pdf_file_size,
        "pdf_generated_at": _iso(report.pdf_generated_at),
        "generated_at": _iso(report.generated_at),
        "summary": report.summary,
        "report_data": report.report_data,
        "error_message": report.error_message,
        "generation_attempts": report.generation_attempts,
        "model_provider": report.model_provider,
        "model_name": report.model_name,
    }
