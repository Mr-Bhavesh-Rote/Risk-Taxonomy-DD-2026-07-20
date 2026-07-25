"""Self-contained report viewer UI (§8 alternative).

Serves a single-page HTML viewer at /ui/reports that lists all completed runs and
renders their final report inline — same pattern as report_query_service_base_v3's
artifacts_viewer.py. No React build required; works directly from the FastAPI process.

Routes:
  GET /ui/reports          — the HTML SPA shell
  GET /ui/api/runs         — JSON list of completed runs (sidebar)
  GET /ui/api/report/{id}  — rendered HTML for one run's final report
  GET /ui/api/raw/{id}     — raw report JSON download
  GET /ui/api/docx/{id}    — DOCX download (uses existing render_docx)
"""
from __future__ import annotations

import os
import re
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_user
from app.db.models import Report, Run
from app.db.session import get_db

router = APIRouter(prefix="/ui", tags=["UI"])


def _api_prefix() -> str:
    p = os.getenv("APP_ROOT_PATH", "").strip().rstrip("/")
    return p  # e.g. "/dev/v3.0"  or ""


# ---------------------------------------------------------------------------
# HTML shell
# ---------------------------------------------------------------------------

_HTML = r"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8"/>
  <title>Deep Due-Diligence Reports</title>
  <meta name="viewport" content="width=device-width,initial-scale=1"/>
  <style>
    :root {
      --bg:#0b1020; --panel:#121a33; --panel2:#182246; --text:#e9eefb;
      --muted:#a8b3cf; --accent:#6ea8ff; --green:#3ddc97; --border:#26325f;
    }
    html,body{height:100%;margin:0;background:var(--bg);color:var(--text);
      font-family:ui-sans-serif,system-ui,-apple-system,Segoe UI,Roboto,"Helvetica Neue",Arial;}
    .app{display:grid;grid-template-columns:380px 1fr;height:100vh;}
    .left{border-right:1px solid var(--border);background:var(--panel);display:flex;flex-direction:column;}
    .right{background:var(--panel2);display:flex;flex-direction:column;overflow:hidden;}
    .header{padding:14px 16px;border-bottom:1px solid var(--border);font-weight:600;letter-spacing:.3px;
      display:flex;align-items:center;gap:10px;}
    .header-title{flex:1;}
    .search{width:100%;box-sizing:border-box;padding:8px 12px;background:#0f1733;
      border:1px solid var(--border);border-radius:6px;color:var(--text);font-size:13px;margin:8px 0;}
    .search:focus{outline:none;border-color:var(--accent);}
    .list{overflow:auto;flex:1;}
    .row{display:flex;flex-direction:column;gap:3px;padding:10px 14px;
      border-bottom:1px dashed #23315d;cursor:pointer;transition:background .15s;}
    .row:hover,.row.active{background:#0f1733;}
    .row.active{border-left:3px solid var(--accent);}
    .row-subject{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--text);font-weight:500;}
    .row-meta{display:flex;gap:8px;align-items:center;font-size:12px;color:var(--muted);}
    .badge{display:inline-block;padding:1px 6px;border-radius:4px;font-size:11px;font-weight:600;}
    .badge-individual{background:#1f3a6e;color:#93b8ff;}
    .badge-company{background:#1a3a24;color:#5ddc8a;}
    .badge-done{background:#163024;color:#3ddc97;}
    .badge-needs_review{background:#3a2a0a;color:#f59f00;}
    .badge-failed{background:#3a0e0e;color:#ff6b6b;}
    .controls{display:flex;gap:8px;align-items:center;padding:10px 14px;
      border-bottom:1px solid var(--border);flex-shrink:0;}
    .current-title{flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;
      color:var(--muted);font-size:13px;}
    .btn{background:#1f2a52;border:1px solid var(--border);color:var(--text);
      padding:6px 12px;border-radius:6px;text-decoration:none;font-size:13px;
      cursor:pointer;white-space:nowrap;}
    .btn:hover{background:#283666;}
    .viewer{overflow:auto;padding:24px 32px;flex:1;}
    .doc{max-width:960px;margin:0 auto;background:#0c142c;border:1px solid var(--border);
      padding:32px 40px;border-radius:12px;box-shadow:0 0 0 1px #0a1230 inset;}
    .doc h1{font-size:28px;color:#fff;border-bottom:1px solid #23315d;padding-bottom:.4em;margin-top:0;}
    .doc h2{font-size:22px;color:#d7e3ff;}
    .doc h3{font-size:18px;color:#bcd0ff;}
    .doc p,.doc li{line-height:1.6;color:#e5ecff;}
    .doc table{border-collapse:collapse;width:100%;margin:1em 0;font-size:14px;}
    .doc th,.doc td{border:1px solid #2a396d;padding:8px 10px;}
    .doc a{color:var(--accent);}
    .meta-box{background:#101a38;border:1px solid #293766;padding:12px 16px;
      border-radius:8px;margin-bottom:20px;display:flex;gap:24px;flex-wrap:wrap;font-size:13px;}
    .meta-item{display:flex;flex-direction:column;gap:3px;}
    .meta-label{color:var(--muted);font-size:11px;text-transform:uppercase;letter-spacing:.5px;}
    .meta-value{color:var(--text);font-weight:500;}
    .section-block{margin-bottom:28px;}
    .section-title{color:#bcd0ff;font-size:20px;font-weight:600;margin-bottom:10px;
      padding-bottom:6px;border-bottom:1px solid #1e2e5a;}
    .cite{color:var(--accent);font-size:12px;text-decoration:none;}
    .cite:hover{text-decoration:underline;}
    .sources-list{margin:0;padding-left:0;list-style:none;}
    .sources-list li{display:flex;gap:8px;padding:5px 0;border-bottom:1px dashed #1e2e5a;font-size:13px;}
    .src-num{color:var(--muted);flex-shrink:0;width:28px;}
    .empty{color:var(--muted);padding:20px;}
    .risk-high{color:#ff6b6b;font-weight:700;}
    .risk-medium{color:#f59f00;font-weight:700;}
    .risk-low{color:var(--green);font-weight:700;}
    .risk-unknown{color:var(--muted);font-weight:600;}
    .spinner{color:var(--muted);padding:20px;font-size:14px;}
  </style>
</head>
<body>
<div class="app">
  <div class="left">
    <div class="header">
      <span class="header-title">Deep DD Reports</span>
      <button class="btn" onclick="reloadList()">&#8635;</button>
    </div>
    <div style="padding:0 10px;">
      <input class="search" type="text" id="searchInput" placeholder="Filter by name…" oninput="filterList()"/>
    </div>
    <div id="list" class="list"></div>
  </div>

  <div class="right">
    <div class="controls">
      <span id="currentTitle" class="current-title">Select a report…</span>
      <a id="rawBtn" class="btn" target="_blank" rel="noopener" style="display:none">Raw JSON</a>
      <a id="docxBtn" class="btn" style="display:none">Download DOCX</a>
    </div>
    <div class="viewer">
      <div id="viewer" class="doc"><p class="empty">Select a report from the list.</p></div>
    </div>
  </div>
</div>

<script>
const API = '__API_BASE__';
let allRuns = [];
let activeId = null;

async function reloadList() {
  const listEl = document.getElementById('list');
  listEl.innerHTML = '<div class="empty">Loading…</div>';
  try {
    const res = await fetch(API + '/ui/api/runs', {
      headers: authHeaders()
    });
    if (res.status === 401) { redirectLogin(); return; }
    allRuns = await res.json();
    renderList(allRuns);
  } catch(e) {
    listEl.innerHTML = '<div class="empty">Error loading runs.</div>';
  }
}

function filterList() {
  const q = document.getElementById('searchInput').value.toLowerCase();
  const filtered = q ? allRuns.filter(r => r.subject.toLowerCase().includes(q)) : allRuns;
  renderList(filtered);
}

function renderList(runs) {
  const listEl = document.getElementById('list');
  if (!runs.length) { listEl.innerHTML = '<div class="empty">No completed reports.</div>'; return; }
  listEl.innerHTML = '';
  for (const r of runs) {
    const row = document.createElement('div');
    row.className = 'row' + (r.id === activeId ? ' active' : '');
    row.dataset.id = r.id;
    const riskClass = r.risk_level ? 'risk-' + r.risk_level.toLowerCase() : 'risk-unknown';
    row.innerHTML = `
      <div class="row-subject">${r.subject}</div>
      <div class="row-meta">
        <span class="badge badge-${r.subject_type}">${r.subject_type}</span>
        <span class="badge badge-${r.status}">${r.status}</span>
        ${r.risk_level ? '<span class="' + riskClass + '">' + r.risk_level + '</span>' : ''}
        <span>${r.finished_at ? r.finished_at.slice(0,16).replace('T',' ') : '—'}</span>
      </div>
    `;
    row.onclick = () => showReport(r.id, r.subject);
    listEl.appendChild(row);
  }
}

async function showReport(id, subject) {
  activeId = id;
  // highlight active
  document.querySelectorAll('.row').forEach(r => r.classList.toggle('active', r.dataset.id === id));
  document.getElementById('currentTitle').textContent = subject;
  document.getElementById('rawBtn').href = API + '/ui/api/raw/' + id;
  document.getElementById('rawBtn').style.display = '';
  document.getElementById('docxBtn').href = API + '/ui/api/docx/' + id;
  document.getElementById('docxBtn').setAttribute('download', subject.replace(/[^a-zA-Z0-9]/g,'_') + '.docx');
  document.getElementById('docxBtn').style.display = '';

  const viewer = document.getElementById('viewer');
  viewer.innerHTML = '<p class="spinner">Rendering…</p>';
  try {
    const res = await fetch(API + '/ui/api/report/' + id, { headers: authHeaders() });
    if (res.status === 401) { redirectLogin(); return; }
    const html = await res.text();
    viewer.innerHTML = html;
    viewer.classList.add('doc');
  } catch(e) {
    viewer.innerHTML = '<p class="empty">Failed to load report.</p>';
  }
}

function authHeaders() {
  const token = localStorage.getItem('token');
  return token ? { 'Authorization': 'Bearer ' + token } : {};
}

function redirectLogin() {
  window.location.href = '__LOGIN_URL__';
}

// init
reloadList();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTML rendering helpers
# ---------------------------------------------------------------------------

def _md_to_html(text: str) -> str:
    """Minimal markdown → HTML: bold, italics, inline code, citations as links, newlines."""
    if not text:
        return ""
    # Escape HTML first
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    # Bold **text**
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    # Italic *text*
    text = re.sub(r"\*(.+?)\*", r"<em>\1</em>", text)
    # Inline code `text`
    text = re.sub(r"`(.+?)`", r"<code>\1</code>", text)
    # Citations [n] → anchor links
    text = re.sub(r"\[(\d+)\]", r'<a class="cite" href="#src-\1">[\1]</a>', text)
    # Bullet lines (- or *) → <li>
    lines = text.split("\n")
    out = []
    in_list = False
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("- ") or stripped.startswith("* "):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{stripped[2:]}</li>")
        else:
            if in_list:
                out.append("</ul>")
                in_list = False
            if stripped.startswith("### "):
                out.append(f"<h3>{stripped[4:]}</h3>")
            elif stripped.startswith("## "):
                out.append(f"<h2>{stripped[3:]}</h2>")
            elif stripped.startswith("# "):
                out.append(f"<h2>{stripped[2:]}</h2>")
            elif stripped:
                out.append(f"<p>{stripped}</p>")
    if in_list:
        out.append("</ul>")
    return "\n".join(out)


def _render_report_html(report: dict) -> str:
    """Convert final report JSON to styled HTML fragment (inserted into viewer div)."""
    subject = report.get("subject", "Unknown")
    generated = report.get("generated_at", "")[:19].replace("T", " ")
    verification = report.get("verification", {})
    qa = report.get("quality_assessment", {})
    risk = qa.get("overall_risk_level") or qa.get("risk_level") or ""
    sections = report.get("sections", [])
    sources = report.get("sources", [])

    risk_class = f"risk-{risk.lower()}" if risk else "risk-unknown"
    cov = verification.get("citation_coverage", 0)
    faith = verification.get("faithfulness_score", 0)

    parts = [
        f"<h1>{subject}</h1>",
        f"""<div class="meta-box">
  <div class="meta-item"><span class="meta-label">Generated</span><span class="meta-value">{generated} UTC</span></div>
  <div class="meta-item"><span class="meta-label">Risk Level</span><span class="meta-value {risk_class}">{risk or 'N/A'}</span></div>
  <div class="meta-item"><span class="meta-label">Citation Coverage</span><span class="meta-value">{cov*100:.0f}%</span></div>
  <div class="meta-item"><span class="meta-label">Faithfulness</span><span class="meta-value">{faith*100:.0f}%</span></div>
  <div class="meta-item"><span class="meta-label">Sections</span><span class="meta-value">{len(sections)}</span></div>
  <div class="meta-item"><span class="meta-label">Sources</span><span class="meta-value">{len(sources)}</span></div>
</div>""",
    ]

    # Executive summary from quality_assessment
    summary = qa.get("summary") or qa.get("executive_summary") or ""
    if summary:
        parts.append(f'<div class="section-block"><div class="section-title">Executive Summary</div><p>{summary}</p></div>')

    # Report sections
    for sec in sections:
        title = sec.get("title") or sec.get("agent") or ""
        body = sec.get("body_markdown") or sec.get("body") or ""
        parts.append(f'<div class="section-block"><div class="section-title">{title}</div>{_md_to_html(body)}</div>')

    # Sources list
    if sources:
        src_items = []
        for s in sources:
            sid = s.get("id", "")
            url = s.get("url", "")
            title_s = s.get("title") or url
            unreachable = s.get("unreachable", False)
            style = ' style="opacity:.5"' if unreachable else ""
            link = f'<a href="{url}" target="_blank" rel="noopener">{title_s}</a>' if url else title_s
            domain = ""
            if url:
                try:
                    from urllib.parse import urlparse
                    domain = f' <span style="color:var(--muted);font-size:11px;">({urlparse(url).netloc})</span>'
                except Exception:
                    pass
            src_items.append(f'<li id="src-{sid}"{style}><span class="src-num">[{sid}]</span><span>{link}{domain}</span></li>')
        parts.append(
            f'<div class="section-block"><div class="section-title">Sources ({len(sources)})</div>'
            f'<ul class="sources-list">{"".join(src_items)}</ul></div>'
        )

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# API endpoints
# ---------------------------------------------------------------------------

@router.get("", response_class=HTMLResponse, include_in_schema=False)
async def viewer_page():
    prefix = _api_prefix()
    html = _HTML.replace("__API_BASE__", prefix).replace("__LOGIN_URL__", f"{prefix}/login")
    return HTMLResponse(html)


@router.get("/reports", response_class=HTMLResponse, include_in_schema=False)
async def reports_page():
    return await viewer_page()


@router.get("/api/runs", response_class=JSONResponse)
async def api_list_runs(
    db: AsyncSession = Depends(get_db),
    _user=Depends(current_user),
):
    """List all completed + needs_review runs with their final report metadata, newest first."""
    stmt = (
        select(Run, Report)
        .outerjoin(Report, (Report.run_id == Run.id) & (Report.kind == "final"))
        .where(Run.status.in_(["done", "needs_review"]))
        .order_by(Run.finished_at.desc())
        .limit(200)
    )
    rows = (await db.execute(stmt)).all()
    results = []
    for run, report in rows:
        rj = report.report_json if report else {}
        verification = rj.get("verification", {})
        qa = rj.get("quality_assessment", {})
        risk = qa.get("overall_risk_level") or qa.get("risk_level") or ""
        results.append({
            "id": str(run.id),
            "subject": run.subject,
            "subject_type": run.subject_type,
            "status": run.status,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
            "risk_level": risk,
            "citation_coverage": verification.get("citation_coverage"),
            "cost_usd": run.cost_usd,
        })
    return results


@router.get("/api/report/{run_id}", response_class=HTMLResponse, include_in_schema=False)
async def api_render_report(
    run_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user=Depends(current_user),
):
    """Return rendered HTML for one run's final report."""
    report_row = (
        await db.execute(
            select(Report).where(Report.run_id == run_id, Report.kind == "final")
        )
    ).scalar_one_or_none()
    if not report_row:
        raise HTTPException(404, "Final report not found for this run")
    html = _render_report_html(report_row.report_json)
    return HTMLResponse(html)


@router.get("/api/raw/{run_id}", include_in_schema=False)
async def api_raw_report(
    run_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user=Depends(current_user),
):
    """Return raw report JSON for download."""
    # Prefer final, fall back to raw
    for kind in ("final", "raw"):
        report_row = (
            await db.execute(
                select(Report).where(Report.run_id == run_id, Report.kind == kind)
            )
        ).scalar_one_or_none()
        if report_row:
            import json
            run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
            subject = (run_row.subject if run_row else "report").replace(" ", "_")
            return Response(
                content=json.dumps(report_row.report_json, indent=2),
                media_type="application/json",
                headers={"Content-Disposition": f'attachment; filename="{subject}_{kind}.json"'},
            )
    raise HTTPException(404, "No report found for this run")


@router.get("/api/docx/{run_id}", include_in_schema=False)
async def api_docx_report(
    run_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    _user=Depends(current_user),
):
    """Return DOCX download of the final report."""
    import asyncio
    from exporters.docx import render_docx

    report_row = (
        await db.execute(
            select(Report).where(Report.run_id == run_id, Report.kind == "final")
        )
    ).scalar_one_or_none()
    if not report_row:
        raise HTTPException(404, "Final report not found for this run")

    run_row = (await db.execute(select(Run).where(Run.id == run_id))).scalar_one_or_none()
    subject = (run_row.subject if run_row else "report").replace(" ", "_")

    try:
        data = await asyncio.to_thread(render_docx, report_row.report_json, "final")
        return Response(
            content=data,
            media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            headers={"Content-Disposition": f'attachment; filename="{subject}_final.docx"'},
        )
    except Exception as e:
        raise HTTPException(500, f"DOCX generation failed: {e}")
