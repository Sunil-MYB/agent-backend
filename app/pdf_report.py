"""Professional multi-page PDF generator for completed MetaMate meeting reports."""
from __future__ import annotations

import asyncio
import base64
import html
import logging
import sys
from typing import Any

from playwright.async_api import async_playwright

from . import screenshots, storage

log = logging.getLogger("metamate.pdf")


def _esc(val: Any, fallback: str = "") -> str:
    text = str(val if val is not None and str(val).strip() != "" else fallback)
    return html.escape(text, quote=True)


def _list_items(items: list[str] | None, empty_label: str = "Not discussed") -> str:
    cleaned = [str(x).strip() for x in (items or []) if str(x).strip()]
    if not cleaned:
        return f'<p class="muted">{_esc(empty_label)}</p>'
    lis = "".join(f"<li>{_esc(x)}</li>" for x in cleaned)
    return f'<ul class="bullet-list">{lis}</ul>'


def _refs_badge(refs: list[int] | None, prefix: str = "#") -> str:
    vals = [str(r) for r in (refs or []) if r is not None]
    if not vals:
        return '<span class="muted">—</span>'
    return " ".join(f'<span class="ref-chip">{_esc(prefix + v)}</span>' for v in vals)


def _embed_image_data_uri(meeting_id: str, shot: dict) -> str:
    shot_id = shot.get("id") or ""
    if meeting_id and shot_id:
        try:
            loaded = screenshots.get_screenshot_bytes(meeting_id, shot_id)
            if loaded:
                raw, mime = loaded
                b64 = base64.b64encode(raw).decode("ascii")
                return f"data:{mime};base64,{b64}"
        except Exception as exc:
            log.warning("could not load screenshot %s for PDF: %s", shot_id, exc)
    return ""


def build_report_html(report_data: dict, *, include_images: bool = True) -> str:
    overview = report_data.get("meeting_overview") or {}
    summary = report_data.get("executive_summary") or {}
    comms = report_data.get("chronological_communication") or []
    timeline = report_data.get("meeting_timeline") or []
    reqs = report_data.get("customer_requirements") or []
    features = report_data.get("product_features_demonstrated") or []
    qas = report_data.get("questions_and_answers") or []
    support_comm = report_data.get("support_person_communication")
    support_participants = report_data.get("support_participants") or []
    unanswered = report_data.get("unanswered_questions") or []
    feedback = report_data.get("customer_feedback") or {}
    fb_sub = report_data.get("customer_feedback_submission") or {}
    actions = report_data.get("follow_up_actions") or []
    shots = report_data.get("demonstration_screenshots") or []

    # A. Meeting Overview
    overview_rows = [
        ("Meeting ID", overview.get("meeting_id") or "—"),
        ("Room Name", overview.get("room_name") or "—"),
        ("Product / Application", overview.get("product_name") or "—"),
        ("Customer Name", overview.get("customer_name") or "—"),
        ("Customer Email", overview.get("customer_email") or "Not provided"),
        ("Meeting Date", overview.get("meeting_date") or "—"),
        ("Start Time (UTC)", overview.get("meeting_start_time") or "—"),
        ("End Time (UTC)", overview.get("meeting_end_time") or "—"),
        ("Duration", overview.get("meeting_duration") or "—"),
        ("Support Person", overview.get("support_person_name") or "Not involved (AI-only demo)"),
        ("Report Generated (UTC)", overview.get("report_generation_date") or "—"),
        ("Meeting Status", overview.get("meeting_status") or "—"),
    ]
    overview_html = "".join(
        f'<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>' for k, v in overview_rows
    )

    # C. Chronological Communication
    if comms:
        comm_rows = []
        for item in comms:
            role = str(item.get("speaker_role") or "CUSTOMER")
            role_label = {
                "CUSTOMER": "Customer",
                "AI_AGENT": "AI Agent",
                "SUPPORT_PERSON": "Support Person",
            }.get(role, role)
            badge_cls = {
                "CUSTOMER": "badge-customer",
                "AI_AGENT": "badge-ai",
                "SUPPORT_PERSON": "badge-support",
            }.get(role, "badge-neutral")
            ts = str(item.get("timestamp") or "")[:19].replace("T", " ")
            comm_rows.append(
                "<tr class=\"avoid-break\">"
                f"<td class=\"seq-col\">#{_esc(item.get('seq', ''))}</td>"
                f"<td><strong>{_esc(item.get('speaker_name', ''))}</strong>"
                f"<br/><span class=\"badge {badge_cls}\">{_esc(role_label)}</span></td>"
                f"<td class=\"msg-col\">{_esc(item.get('text', ''))}</td>"
                f"<td class=\"ts-col\">{_esc(ts or '—')}</td>"
                "</tr>"
            )
        comm_html = (
            "<table class=\"data-table\">"
            "<thead><tr><th style=\"width:44px\">Seq</th><th style=\"width:140px\">Speaker</th>"
            "<th>Communication</th><th style=\"width:125px\">Timestamp</th></tr></thead>"
            f"<tbody>{''.join(comm_rows)}</tbody></table>"
        )
    else:
        comm_html = '<p class="muted">No customer-facing communication was recorded during this meeting.</p>'

    # D. Customer Requirements
    if reqs:
        req_rows = "".join(
            "<tr class=\"avoid-break\">"
            f"<td>{_esc(r.get('description'))}</td>"
            f"<td>{_esc(r.get('related_feature') or 'Not discussed')}</td>"
            f"<td>{_esc(r.get('stated_priority') or 'Not discussed')}</td>"
            f"<td>{_refs_badge(r.get('conversation_refs'))}</td>"
            "</tr>"
            for r in reqs
        )
        req_html = (
            "<table class=\"data-table\"><thead><tr>"
            "<th>Requirement</th><th>Related Feature</th><th>Priority</th><th style=\"width:90px\">Refs</th>"
            f"</tr></thead><tbody>{req_rows}</tbody></table>"
        )
    else:
        req_html = '<p class="muted">Not discussed</p>'

    # E. Product Features Demonstrated
    if features:
        feat_rows = "".join(
            "<tr class=\"avoid-break\">"
            f"<td><strong>{_esc(f.get('feature_name'))}</strong></td>"
            f"<td>{_esc(f.get('what_was_demonstrated'))}</td>"
            f"<td>{_esc(f.get('related_question') or 'Not discussed')}</td>"
            f"<td>{_refs_badge(f.get('conversation_refs'))}</td>"
            "</tr>"
            for f in features
        )
        feat_html = (
            "<table class=\"data-table\"><thead><tr>"
            "<th>Feature / Module</th><th>What Was Demonstrated</th><th>Related Question</th><th style=\"width:90px\">Refs</th>"
            f"</tr></thead><tbody>{feat_rows}</tbody></table>"
        )
    else:
        feat_html = '<p class="muted">Not enough information</p>'

    # F. Questions and Answers
    if qas:
        qa_rows = []
        for q in qas:
            st = str(q.get("resolution_status") or "UNRESOLVED")
            st_cls = {
                "RESOLVED": "badge-customer",
                "PARTIALLY_RESOLVED": "badge-warn",
                "UNRESOLVED": "badge-danger",
            }.get(st, "badge-neutral")
            qa_rows.append(
                "<tr class=\"avoid-break\">"
                f"<td>{_esc(q.get('customer_question'))}</td>"
                f"<td>{_esc(q.get('answer_provided') or 'Not answered')}</td>"
                f"<td>{_esc(q.get('answered_by') or 'UNANSWERED')}</td>"
                f"<td><span class=\"badge {st_cls}\">{_esc(st)}</span></td>"
                f"<td>{_refs_badge(q.get('conversation_refs'))}</td>"
                "</tr>"
            )
        qa_html = (
            "<table class=\"data-table\"><thead><tr>"
            "<th>Customer Question</th><th>Answer Provided</th><th style=\"width:110px\">Answered By</th>"
            "<th style=\"width:120px\">Status</th><th style=\"width:80px\">Refs</th>"
            f"</tr></thead><tbody>{''.join(qa_rows)}</tbody></table>"
        )
    else:
        qa_html = '<p class="muted">Not discussed</p>'

    # G. Support Person Communication & Takeover Timeline (only if Support Person joined or timeline has handoff events)
    support_section_html = ""
    timeline_html = ""
    if timeline:
        tl_rows = "".join(
            "<tr class=\"avoid-break\">"
            f"<td><span class=\"badge badge-neutral\">{_esc(t.get('event'))}</span></td>"
            f"<td>{_esc(t.get('label'))}</td>"
            f"<td class=\"ts-col\">{_esc(str(t.get('timestamp') or '')[:19].replace('T', ' ') or '—')}</td>"
            "</tr>"
            for t in timeline
        )
        timeline_html = (
            "<h3 style=\"margin-top:10px\">Support Handover &amp; AI Takeover Timeline</h3>"
            "<table class=\"data-table\"><thead><tr><th style=\"width:130px\">Event</th><th>Detail</th>"
            f"<th style=\"width:130px\">Timestamp</th></tr></thead><tbody>{tl_rows}</tbody></table>"
        )

    participants_html = ""
    if support_participants:
        sp_rows = "".join(
            "<tr class=\"avoid-break\">"
            f"<td><strong>{_esc(sp.get('name'))}</strong>"
            f"{'<br/><span class=\"muted\">' + _esc(sp.get('role') or '') + (' · ' + _esc(sp.get('expertise')) if sp.get('expertise') else '') + '</span>' if (sp.get('role') or sp.get('expertise')) else ''}</td>"
            f"<td>{_esc(sp.get('invited_by') or 'MetaMate AI')}<br/><span class=\"muted\">{_esc(sp.get('invitation_reason') or '')}</span></td>"
            f"<td class=\"ts-col\">{_esc(str(sp.get('joined_at') or '')[:19].replace('T', ' ') or '—')}</td>"
            f"<td class=\"ts-col\">{_esc(str(sp.get('left_at') or '')[:19].replace('T', ' ') or '—')}</td>"
            f"<td>{_esc(sp.get('duration') or '—')}</td>"
            f"<td>{_esc(sp.get('contribution') or 'Joined live call')} {_refs_badge(sp.get('conversation_refs'))}</td>"
            "</tr>"
            for sp in support_participants
        )
        participants_html = (
            "<h3 style=\"margin-top:10px\">Participating Support Specialists</h3>"
            "<table class=\"data-table\"><thead><tr>"
            "<th>Specialist</th><th>Invited By / Reason</th><th style=\"width:110px\">Joined</th>"
            "<th style=\"width:110px\">Left</th><th style=\"width:70px\">Duration</th><th>Contribution</th>"
            f"</tr></thead><tbody>{sp_rows}</tbody></table>"
        )

    if support_comm or participants_html:
        card_html = ""
        if support_comm:
            card_html = f"""
          <div class="card">
            <p><strong>Support Person:</strong> {_esc(support_comm.get('support_person_name') or overview.get('support_person_name') or 'Support Specialist')}</p>
            <p><strong>Customer Question / Reason for Assistance:</strong> {_esc(support_comm.get('reason_for_assistance') or 'Not discussed')}</p>
            <p><strong>Explanation Provided:</strong> {_esc(support_comm.get('explanation_provided') or 'Not enough information')}</p>
            <p><strong>Follow-up Clarifications:</strong> {_esc(support_comm.get('follow_up_clarifications') or 'Not discussed')}</p>
            <p><strong>Question Resolved:</strong> {_esc(support_comm.get('question_resolved') or 'Not enough information')} {_refs_badge(support_comm.get('conversation_refs'))}</p>
          </div>
            """
        support_section_html = f"""
        <section class="section avoid-break">
          <h2>G. Support Person Communication</h2>
          {card_html}
          {participants_html}
          {timeline_html}
        </section>
        """
    elif timeline_html:
        support_section_html = f"""
        <section class="section avoid-break">
          <h2>G. Meeting Handoff Timeline</h2>
          {timeline_html}
        </section>
        """

    # H. Unanswered Questions
    if unanswered:
        un_rows = "".join(
            "<tr class=\"avoid-break\">"
            f"<td>{_esc(u.get('question'))}</td>"
            f"<td>{_esc(u.get('context') or 'Not discussed')}</td>"
            f"<td>{_esc(u.get('reason_unresolved') or 'Not enough information')}</td>"
            f"<td>{_esc(u.get('suggested_followup_action') or 'Review in follow-up')}</td>"
            "</tr>"
            for u in unanswered
        )
        unanswered_html = (
            "<table class=\"data-table\"><thead><tr>"
            "<th>Question</th><th>Context</th><th>Reason Unresolved</th><th>Suggested Follow-up</th>"
            f"</tr></thead><tbody>{un_rows}</tbody></table>"
        )
    else:
        unanswered_html = '<p class="muted">None identified from the conversation.</p>'

    # J. Follow-up Actions
    if actions:
        act_rows = "".join(
            "<tr class=\"avoid-break\">"
            f"<td>{_esc(a.get('action_description'))}</td>"
            f"<td>{_esc(a.get('related_item') or 'Not discussed')}</td>"
            f"<td>{_esc(a.get('responsible_team') or 'Support Team')}</td>"
            f"<td>{_esc(a.get('priority') or 'Not discussed')}</td>"
            f"<td>{_esc(a.get('status') or 'OPEN')}</td>"
            "</tr>"
            for a in actions
        )
        actions_html = (
            "<table class=\"data-table\"><thead><tr>"
            "<th>Action</th><th>Related Topic</th><th>Responsible Team</th><th>Priority</th><th>Status</th>"
            f"</tr></thead><tbody>{act_rows}</tbody></table>"
        )
    else:
        actions_html = '<p class="muted">Not discussed</p>'

    # K. Demonstration Screenshots
    if shots:
        shot_cards = []
        for idx, shot in enumerate(shots, start=1):
            uri = _embed_image_data_uri(str(overview.get("meeting_id") or ""), shot) if include_images else ""
            img_block = (
                f'<img src="{uri}" alt="{_esc(shot.get("feature_name") or "Screenshot")}" class="shot-img" />'
                if uri
                else '<div class="shot-placeholder">Screenshot image unavailable</div>'
            )
            seq_txt = f" · Conv #{shot['transcript_seq']}" if shot.get("transcript_seq") else ""
            ts_txt = str(shot.get("captured_at") or "")[:19].replace("T", " ")
            shot_cards.append(
                "<div class=\"shot-card avoid-break\">"
                f"<div class=\"shot-head\"><span><strong>#{idx} {_esc(shot.get('feature_name') or 'Product Screen')}</strong>"
                f" <span class=\"badge badge-neutral\">{_esc(shot.get('category') or 'FEATURE_DEMO')}</span></span>"
                f"<span class=\"muted\">{_esc(shot.get('captured_by') or 'AI_AGENT')} · {_esc(ts_txt)}{_esc(seq_txt)}</span></div>"
                f"{img_block}"
                f"<p class=\"shot-desc\">{_esc(shot.get('description') or shot.get('page_title') or 'Product screen')}</p>"
                f"<p class=\"shot-url\">{_esc(shot.get('page_url') or '')}</p>"
                "</div>"
            )
        shots_html = "".join(shot_cards)
    else:
        shots_html = '<p class="muted">No demonstration screenshots are available for this meeting.</p>'

    # I. Customer Submitted Post-Call Feedback + Conversation Feedback Notes
    fb_status = str(fb_sub.get("status") or "NOT_SUBMITTED").upper()
    if fb_status == "SUBMITTED":
        def _stars(val: Any) -> str:
            if val is None:
                return "Not rated"
            return f"{val}/5"

        rating_rows = [
            ("Feedback Status", "SUBMITTED"),
            ("Submitted At (UTC)", fb_sub.get("submitted_at") or "—"),
            ("Overall Experience", _stars(fb_sub.get("overall_rating"))),
            ("Demo Usefulness", _stars(fb_sub.get("demo_usefulness_rating"))),
            ("AI Agent Experience", _stars(fb_sub.get("ai_experience_rating"))),
        ]
        if fb_sub.get("support_participated") or overview.get("support_participated"):
            rating_rows.append(("Support Person Experience", _stars(fb_sub.get("support_experience_rating"))))
        rating_rows.extend([
            ("What Customer Liked", fb_sub.get("liked_about_demo") or "Not provided"),
            ("What Could Be Improved", fb_sub.get("improvement_suggestions") or "Not provided"),
            ("Additional Comments", fb_sub.get("additional_comments") or "Not provided"),
        ])
        fb_sub_rows_html = "".join(f"<tr><th>{_esc(k)}</th><td>{_esc(v)}</td></tr>" for k, v in rating_rows)
        fb_sub_html = f'<table class="kv-table" style="margin-bottom:10px"><tbody>{fb_sub_rows_html}</tbody></table>'
    else:
        fb_sub_html = (
            '<div class="card" style="margin-bottom:10px">'
            f'<p><strong>Feedback Status:</strong> {_esc(fb_status)}</p>'
            '<p class="muted">Customer did not submit feedback.</p>'
            '</div>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>MetaMate Meeting Report - {_esc(overview.get('room_name') or overview.get('meeting_id'))}</title>
<style>
  * {{ box-sizing: border-box; }}
  body {{
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
    color: #18181b;
    font-size: 11px;
    line-height: 1.5;
    margin: 0;
    padding: 0;
  }}
  .hero {{
    background: linear-gradient(135deg, #2e1065 0%, #4c1d95 55%, #1e1b4b 100%);
    color: #ffffff;
    padding: 20px 24px;
    border-radius: 10px;
    margin-bottom: 18px;
  }}
  .hero-brand {{
    font-size: 10px;
    letter-spacing: 0.14em;
    text-transform: uppercase;
    color: #ddd6fe;
    margin: 0 0 4px 0;
  }}
  .hero h1 {{
    font-size: 20px;
    margin: 0 0 6px 0;
    font-weight: 700;
  }}
  .hero-sub {{
    font-size: 11px;
    color: #e4e4e7;
    margin: 0;
  }}
  .section {{
    margin-bottom: 16px;
  }}
  h2 {{
    font-size: 13px;
    font-weight: 700;
    color: #3b0764;
    border-bottom: 1.5px solid #e4e4e7;
    padding-bottom: 4px;
    margin: 0 0 8px 0;
  }}
  h3 {{
    font-size: 11px;
    font-weight: 700;
    color: #27272a;
    margin: 8px 0 4px 0;
  }}
  .card {{
    border: 1px solid #e4e4e7;
    background: #fafafa;
    border-radius: 8px;
    padding: 10px 12px;
  }}
  .card p {{
    margin: 4px 0;
  }}
  .kv-table, .data-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 10.5px;
  }}
  .kv-table th, .kv-table td {{
    border: 1px solid #e4e4e7;
    padding: 5px 8px;
    text-align: left;
  }}
  .kv-table th {{
    width: 28%;
    background: #f4f4f5;
    color: #3f3f46;
    font-weight: 600;
  }}
  .data-table th, .data-table td {{
    border: 1px solid #e4e4e7;
    padding: 6px 8px;
    text-align: left;
    vertical-align: top;
  }}
  .data-table thead th {{
    background: #f4f4f5;
    color: #27272a;
    font-weight: 700;
  }}
  .seq-col {{ color: #71717a; font-family: monospace; }}
  .ts-col {{ color: #71717a; font-size: 9.5px; white-space: nowrap; }}
  .msg-col {{ white-space: pre-wrap; word-break: break-word; }}
  .badge {{
    display: inline-block;
    padding: 1px 6px;
    border-radius: 999px;
    font-size: 9px;
    font-weight: 600;
    margin-top: 2px;
  }}
  .badge-customer {{ background: #dcfce7; color: #166534; }}
  .badge-ai {{ background: #ede9fe; color: #5b21b6; }}
  .badge-support {{ background: #dbeafe; color: #1e40af; }}
  .badge-warn {{ background: #fef3c7; color: #92400e; }}
  .badge-danger {{ background: #fee2e2; color: #991b1b; }}
  .badge-neutral {{ background: #f4f4f5; color: #3f3f46; }}
  .ref-chip {{
    display: inline-block;
    padding: 1px 5px;
    border-radius: 4px;
    background: #f4f4f5;
    border: 1px solid #d4d4d8;
    font-family: monospace;
    font-size: 9px;
    margin-right: 2px;
  }}
  .bullet-list {{
    margin: 4px 0 6px 18px;
    padding: 0;
  }}
  .bullet-list li {{ margin-bottom: 2px; }}
  .muted {{ color: #71717a; font-style: italic; }}
  .avoid-break {{ break-inside: avoid; page-break-inside: avoid; }}
  .summary-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 8px;
  }}
  .shot-card {{
    border: 1px solid #e4e4e7;
    border-radius: 8px;
    padding: 10px;
    margin-bottom: 10px;
    background: #ffffff;
  }}
  .shot-head {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    gap: 8px;
    margin-bottom: 6px;
    font-size: 10px;
  }}
  .shot-img {{
    display: block;
    width: 100%;
    max-height: 270px;
    object-fit: contain;
    border-radius: 6px;
    border: 1px solid #e4e4e7;
    background: #09090b;
  }}
  .shot-desc {{ margin: 6px 0 2px 0; font-size: 10.5px; }}
  .shot-url {{ margin: 0; font-size: 9px; color: #71717a; word-break: break-all; }}
  .shot-placeholder {{ padding: 24px; text-align: center; color: #71717a; border: 1px dashed #d4d4d8; border-radius: 6px; }}
</style>
</head>
<body>
  <div class="hero">
    <p class="hero-brand">MetaMate · Post-Demo Intelligence Report</p>
    <h1>{_esc(overview.get('product_name') or 'Product Demonstration')} — Meeting Report</h1>
    <p class="hero-sub">
      Customer: {_esc(overview.get('customer_name') or 'Customer')} &nbsp;|&nbsp;
      Date: {_esc(overview.get('meeting_date') or '—')} &nbsp;|&nbsp;
      Duration: {_esc(overview.get('meeting_duration') or '—')} &nbsp;|&nbsp;
      Status: {_esc(overview.get('meeting_status') or 'ENDED')}
    </p>
  </div>

  <section class="section">
    <h2>A. Meeting Overview</h2>
    <table class="kv-table"><tbody>{overview_html}</tbody></table>
  </section>

  <section class="section avoid-break">
    <h2>B. Executive Summary</h2>
    <div class="card">
      <p><strong>Why Customer Joined:</strong> {_esc(summary.get('why_customer_joined') or 'Not discussed')}</p>
      <p><strong>Overall Outcome:</strong> {_esc(summary.get('overall_outcome') or 'Not enough information')}</p>
      <div class="summary-grid">
        <div><h3>Main Topics Discussed</h3>{_list_items(summary.get('main_topics_discussed'))}</div>
        <div><h3>Product Features Demonstrated</h3>{_list_items(summary.get('product_features_demonstrated'), 'Not enough information')}</div>
        <div><h3>Important Customer Questions</h3>{_list_items(summary.get('important_customer_questions'))}</div>
        <div><h3>Main Explanations Provided</h3>{_list_items(summary.get('main_explanations_provided'), 'Not enough information')}</div>
      </div>
      <h3>Not Discussed</h3>
      {_list_items(summary.get('not_discussed'), 'Not enough information')}
    </div>
  </section>

  <section class="section">
    <h2>C. Chronological Meeting Communication</h2>
    {comm_html}
  </section>

  <section class="section">
    <h2>D. Customer Requirements and Interests</h2>
    {req_html}
  </section>

  <section class="section">
    <h2>E. Product Features Demonstrated</h2>
    {feat_html}
  </section>

  <section class="section">
    <h2>F. Questions and Answers</h2>
    {qa_html}
  </section>

  {support_section_html}

  <section class="section">
    <h2>H. Unanswered Questions</h2>
    {unanswered_html}
  </section>

  <section class="section avoid-break">
    <h2>I. Customer Feedback</h2>
    {fb_sub_html}
    <div class="card">
      <div class="summary-grid">
        <div><h3>Positive Feedback</h3>{_list_items(feedback.get('positive_feedback'), 'Not enough information')}</div>
        <div><h3>Concerns</h3>{_list_items(feedback.get('concerns'), 'Not enough information')}</div>
        <div><h3>Objections</h3>{_list_items(feedback.get('objections'), 'Not enough information')}</div>
        <div><h3>Feature Requests</h3>{_list_items(feedback.get('feature_requests'), 'Not enough information')}</div>
      </div>
      <h3>Complaints</h3>
      {_list_items(feedback.get('complaints'), 'Not enough information')}
      <p><strong>Conversation Feedback Note:</strong> {_esc(feedback.get('summary_note') or 'Not enough information')}</p>
    </div>
  </section>

  <section class="section">
    <h2>J. Follow-up Actions</h2>
    {actions_html}
  </section>

  <section class="section">
    <h2>K. Demonstration Screenshots</h2>
    {shots_html}
  </section>
</body>
</html>"""


async def _render_pdf_with_chromium(html_content: str, title: str) -> bytes:
    async with async_playwright() as p:
        browser = await p.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(html_content, wait_until="load")
            header_tpl = (
                '<div style="font-size:8px;color:#71717a;width:100%;padding:0 18px;'
                'display:flex;justify-content:space-between;font-family:sans-serif;">'
                f'<span>MetaMate AI Meeting Report</span><span>{_esc(title)}</span></div>'
            )
            footer_tpl = (
                '<div style="font-size:8px;color:#71717a;width:100%;padding:0 18px;'
                'display:flex;justify-content:space-between;font-family:sans-serif;">'
                '<span>Confidential — Internal Product &amp; Sales Record</span>'
                '<span>Page <span class="pageNumber"></span> of <span class="totalPages"></span></span></div>'
            )
            return await page.pdf(
                format="A4",
                print_background=True,
                display_header_footer=True,
                header_template=header_tpl,
                footer_template=footer_tpl,
                margin={"top": "18mm", "bottom": "18mm", "left": "12mm", "right": "12mm"},
            )
        finally:
            await browser.close()


def _render_sync_in_thread(html_content: str, title: str) -> bytes:
    if sys.platform == "win32":
        loop = asyncio.ProactorEventLoop()
    else:
        loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(_render_pdf_with_chromium(html_content, title))
    finally:
        loop.close()


async def generate_and_store_pdf(meeting_id: str, report_data: dict) -> tuple[str, str, int]:
    """Render PDF bytes from structured `report_data` and store under `reports/{meeting_id}/report.pdf`."""
    overview = report_data.get("meeting_overview") or {}
    room_name = str(overview.get("room_name") or meeting_id).strip()
    safe_room = "".join(c if c.isalnum() or c in "-_" else "-" for c in room_name)[:64]
    file_name = f"metamate-report-{safe_room}.pdf"
    html_doc = build_report_html(report_data, include_images=True)
    pdf_bytes = await asyncio.to_thread(_render_sync_in_thread, html_doc, room_name)
    if not pdf_bytes or not pdf_bytes.startswith(b"%PDF"):
        raise RuntimeError("Generated PDF output was invalid")
    key = f"reports/{meeting_id}/report.pdf"
    stored_key = storage.get_storage().save_bytes(key, pdf_bytes)
    return stored_key, file_name, len(pdf_bytes)
