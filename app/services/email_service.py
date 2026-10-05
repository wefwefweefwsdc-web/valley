from html import escape

import httpx

from app.core.config import settings


async def _send_email(to: str, subject: str, html_body: str) -> None:
    if not settings.resend_api_key:
        print(f"[EMAIL] Resend not configured. Would send to {to}: {subject}")
        return

    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {settings.resend_api_key}"},
            json={
                "from": settings.smtp_from,
                "to": [to],
                "subject": subject,
                "html": html_body,
            },
        )
        if resp.status_code >= 400:
            print(f"[EMAIL ERROR] Resend failed {resp.status_code}: {resp.text}")
        else:
            print(f"[EMAIL] Sent to {to}: {subject}")


async def send_password_reset_email(to: str, token: str) -> None:
    reset_url = f"{settings.frontend_url}/reset-password?token={token}"
    html = f"""
    <div style="font-family:sans-serif;max-width:480px;margin:0 auto;padding:32px;">
      <h2 style="color:#004AAB;">SAT VALLEY</h2>
      <h3>Password Reset Request</h3>
      <p>Click the button below to reset your password. This link expires in <strong>1 hour</strong>.</p>
      <a href="{reset_url}"
         style="display:inline-block;padding:12px 28px;background:#0ea5e9;color:white;
                border-radius:8px;text-decoration:none;font-weight:600;margin:16px 0;">
        Reset Password
      </a>
      <p style="color:#64748b;font-size:13px;">
        If you didn't request this, you can safely ignore this email.<br>
        Link: <a href="{reset_url}">{reset_url}</a>
      </p>
    </div>
    """
    await _send_email(to, "Reset your SAT Platform password", html)


async def send_broadcast_email(to: str, subject: str, html_body: str) -> None:
    await _send_email(to, subject, html_body)


_DOMAIN_LABELS = {
    "craft_and_structure": "Craft & Structure",
    "information_and_ideas": "Information & Ideas",
    "standard_english_conventions": "Standard English Conventions",
    "expression_of_ideas": "Expression of Ideas",
    "algebra": "Algebra",
    "advanced_math": "Advanced Math",
    "problem_solving_data_analysis": "Problem Solving & Data Analysis",
    "geometry_trigonometry": "Geometry & Trigonometry",
}

_RW_DOMAINS = {"craft_and_structure", "information_and_ideas", "standard_english_conventions", "expression_of_ideas"}
_MATH_DOMAINS = {"algebra", "advanced_math", "problem_solving_data_analysis", "geometry_trigonometry"}


def _perf_badge(pct: int) -> str:
    if pct >= 80:
        return '<span style="background:#dcfce7;color:#166534;padding:2px 10px;border-radius:20px;font-size:12px;font-weight:600;">Strong</span>'
    if pct >= 60:
        return '<span style="background:#fef9c3;color:#854d0e;padding:2px 10px;border-radius:20px;font-size:12px;font-weight:600;">Good</span>'
    return '<span style="background:#fee2e2;color:#991b1b;padding:2px 10px;border-radius:20px;font-size:12px;font-weight:600;">Needs Work</span>'


def _domain_rows(domains: list[dict], keys: set[str]) -> str:
    rows = ""
    for d in domains:
        key = d.get("domain", "")
        if key not in keys:
            continue
        label = _DOMAIN_LABELS.get(key, key.replace("_", " ").title())
        correct = d.get("correct", 0)
        total = d.get("total", 0)
        pct = round(correct / total * 100) if total else 0
        bar_width = pct
        rows += f"""
        <tr>
          <td style="padding:10px 12px;font-size:14px;color:#1e293b;">{label}</td>
          <td style="padding:10px 12px;text-align:center;font-size:14px;font-weight:600;color:#1e293b;">{correct}/{total}</td>
          <td style="padding:10px 12px;min-width:120px;">
            <div style="background:#e2e8f0;border-radius:4px;height:8px;overflow:hidden;">
              <div style="background:#0ea5e9;width:{bar_width}%;height:8px;border-radius:4px;"></div>
            </div>
            <span style="font-size:12px;color:#64748b;">{pct}%</span>
          </td>
          <td style="padding:10px 12px;">{_perf_badge(pct)}</td>
        </tr>"""
    return rows


async def send_score_report_html_email(
    to: str,
    attempt_id: int,
    student_name: str,
    test_title: str,
    completed_at: str,
    total_score: int | None,
    rw_score: int | None,
    math_score: int | None,
    percentile: float | None,
    domain_breakdown: list[dict],
) -> None:
    # Names and titles are user-typed; unescaped they could put links or markup into our mail
    student_name = escape(student_name)
    test_title = escape(test_title)
    score_str = str(total_score) if total_score else "N/A"
    rw_str = str(rw_score) if rw_score else "—"
    math_str = str(math_score) if math_score else "—"
    pct_str = f"Top {100 - round(percentile)}%" if percentile else ""

    rw_rows = _domain_rows(domain_breakdown, _RW_DOMAINS)
    math_rows = _domain_rows(domain_breakdown, _MATH_DOMAINS)

    has_rw = any(d.get("domain") in _RW_DOMAINS for d in domain_breakdown)
    has_math = any(d.get("domain") in _MATH_DOMAINS for d in domain_breakdown)

    section_scores_html = ""
    if has_rw and has_math:
        section_scores_html = f"""
        <table width="100%" cellpadding="0" cellspacing="12" style="margin:24px 0;">
          <tr>
            <td width="50%">
              <div style="background:#ede9fe;border-radius:16px;padding:20px;text-align:center;">
                <div style="font-size:13px;color:#7c3aed;font-weight:600;margin-bottom:4px;">READING & WRITING</div>
                <div style="font-size:42px;font-weight:800;color:#0ea5e9;">{rw_str}</div>
                <div style="font-size:12px;color:#8b5cf6;">out of 800</div>
              </div>
            </td>
            <td width="50%">
              <div style="background:#fef3c7;border-radius:16px;padding:20px;text-align:center;">
                <div style="font-size:13px;color:#d97706;font-weight:600;margin-bottom:4px;">MATH</div>
                <div style="font-size:42px;font-weight:800;color:#f59e0b;">{math_str}</div>
                <div style="font-size:12px;color:#d97706;">out of 800</div>
              </div>
            </td>
          </tr>
        </table>"""
    elif has_rw:
        section_scores_html = f"""
        <div style="background:#ede9fe;border-radius:16px;padding:20px;text-align:center;margin:24px 0;">
          <div style="font-size:13px;color:#7c3aed;font-weight:600;margin-bottom:4px;">READING & WRITING</div>
          <div style="font-size:42px;font-weight:800;color:#0ea5e9;">{rw_str}</div>
          <div style="font-size:12px;color:#8b5cf6;">out of 800</div>
        </div>"""
    elif has_math:
        section_scores_html = f"""
        <div style="background:#fef3c7;border-radius:16px;padding:20px;text-align:center;margin:24px 0;">
          <div style="font-size:13px;color:#d97706;font-weight:600;margin-bottom:4px;">MATH</div>
          <div style="font-size:42px;font-weight:800;color:#f59e0b;">{math_str}</div>
          <div style="font-size:12px;color:#d97706;">out of 800</div>
        </div>"""

    rw_table = ""
    if rw_rows:
        rw_table = f"""
        <h3 style="color:#0ea5e9;font-size:15px;margin:24px 0 8px;">Reading & Writing Breakdown</h3>
        <table width="100%" cellpadding="0" cellspacing="0"
               style="border-collapse:collapse;border-radius:12px;overflow:hidden;">
          <thead>
            <tr style="background:#f1f5f9;">
              <th style="padding:10px 12px;text-align:left;font-size:12px;color:#64748b;font-weight:600;">DOMAIN</th>
              <th style="padding:10px 12px;text-align:center;font-size:12px;color:#64748b;font-weight:600;">SCORE</th>
              <th style="padding:10px 12px;font-size:12px;color:#64748b;font-weight:600;">PROGRESS</th>
              <th style="padding:10px 12px;font-size:12px;color:#64748b;font-weight:600;">LEVEL</th>
            </tr>
          </thead>
          <tbody>{rw_rows}</tbody>
        </table>"""

    math_table = ""
    if math_rows:
        math_table = f"""
        <h3 style="color:#d97706;font-size:15px;margin:24px 0 8px;">Math Breakdown</h3>
        <table width="100%" cellpadding="0" cellspacing="0"
               style="border-collapse:collapse;border-radius:12px;overflow:hidden;">
          <thead>
            <tr style="background:#f1f5f9;">
              <th style="padding:10px 12px;text-align:left;font-size:12px;color:#64748b;font-weight:600;">DOMAIN</th>
              <th style="padding:10px 12px;text-align:center;font-size:12px;color:#64748b;font-weight:600;">SCORE</th>
              <th style="padding:10px 12px;font-size:12px;color:#64748b;font-weight:600;">PROGRESS</th>
              <th style="padding:10px 12px;font-size:12px;color:#64748b;font-weight:600;">LEVEL</th>
            </tr>
          </thead>
          <tbody>{math_rows}</tbody>
        </table>"""

    html = f"""<!DOCTYPE html>
<html>
<body style="margin:0;padding:0;background:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;">
<div style="max-width:600px;margin:32px auto;background:white;border-radius:20px;overflow:hidden;box-shadow:0 4px 24px rgba(0,0,0,0.08);">

  <!-- Header -->
  <div style="background:linear-gradient(135deg,#0ea5e9,#7c3aed);padding:32px;text-align:center;">
    <div style="font-size:26px;font-weight:800;color:white;letter-spacing:-0.5px;">SAT VALLEY</div>
    <div style="font-size:13px;color:#c4b5fd;margin-top:4px;">Score Report</div>
  </div>

  <!-- Body -->
  <div style="padding:32px;">
    <p style="margin:0 0 4px;font-size:18px;font-weight:700;color:#1e293b;">Hi, {student_name}!</p>
    <p style="margin:0;font-size:14px;color:#64748b;">{test_title} &nbsp;·&nbsp; {completed_at}</p>

    <!-- Total Score -->
    <div style="background:linear-gradient(135deg,#eef2ff,#f5f3ff);border-radius:20px;padding:28px;text-align:center;margin:24px 0;border:1px solid #e0e7ff;">
      <div style="font-size:13px;font-weight:600;color:#6366f1;letter-spacing:1px;text-transform:uppercase;margin-bottom:8px;">Total Score</div>
      <div style="font-size:72px;font-weight:900;color:#0ea5e9;line-height:1;">{score_str}</div>
      <div style="font-size:14px;color:#8b5cf6;margin-top:4px;">out of 1600{"&nbsp;·&nbsp;" + pct_str if pct_str else ""}</div>
    </div>

    {section_scores_html}
    {rw_table}
    {math_table}

    <div style="margin-top:32px;padding-top:24px;border-top:1px solid #f1f5f9;text-align:center;">
      <p style="font-size:13px;color:#94a3b8;margin:0;">Keep practicing — you're getting better every day! 💪</p>
      <p style="font-size:12px;color:#cbd5e1;margin:8px 0 0;">SAT VALLEY</p>
    </div>
  </div>
</div>
</body>
</html>"""

    subject = f"Your SAT Score Report — {score_str}/1600"
    await _send_email(to, subject, html)
