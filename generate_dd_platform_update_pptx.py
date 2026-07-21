#!/usr/bin/env python3
"""Generate DD_Platform_Update.pptx — AI Due Diligence Platform Update for stakeholders."""
from pathlib import Path
from pptx import Presentation
from pptx.util import Inches, Pt, Emu
from pptx.enum.text import PP_ALIGN
from pptx.dml.color import RGBColor
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt
import copy
from lxml import etree

# ── Colour palette ────────────────────────────────────────────────────────────
NAVY        = RGBColor(0x1B, 0x2A, 0x4A)
GOLD        = RGBColor(0xC9, 0xA8, 0x4C)
WHITE       = RGBColor(0xFF, 0xFF, 0xFF)
DARK_GREY   = RGBColor(0x2C, 0x2C, 0x2C)
SUCCESS_GRN = RGBColor(0x2E, 0x7D, 0x32)
AMBER       = RGBColor(0xE6, 0x5C, 0x00)
MID_GREY    = RGBColor(0x75, 0x75, 0x75)
LIGHT_GREY  = RGBColor(0xF5, 0xF5, 0xF5)
NAVY_LIGHT  = RGBColor(0x26, 0x3A, 0x5E)
GRN_LIGHT   = RGBColor(0xE8, 0xF5, 0xE9)
AMBER_LIGHT = RGBColor(0xFF, 0xF3, 0xE0)
GREY_LIGHT  = RGBColor(0xF5, 0xF5, 0xF5)

SLIDE_W = Inches(13.33)
SLIDE_H = Inches(7.5)


# ── Helpers ───────────────────────────────────────────────────────────────────

def set_bg(slide, color: RGBColor):
    """Set solid background colour for a slide."""
    bg = slide.background
    fill = bg.fill
    fill.solid()
    fill.fore_color.rgb = color


def add_rect(slide, left, top, width, height, fill_color=None, line_color=None, line_width=Pt(0)):
    """Add a filled rectangle shape."""
    shape = slide.shapes.add_shape(
        1,  # MSO_SHAPE_TYPE.RECTANGLE
        left, top, width, height
    )
    shape.line.width = line_width
    if fill_color:
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill_color
    else:
        shape.fill.background()
    if line_color:
        shape.line.color.rgb = line_color
    else:
        shape.line.fill.background()
    return shape


def add_textbox(slide, left, top, width, height, text, font_size=Pt(18),
                bold=False, color=DARK_GREY, align=PP_ALIGN.LEFT,
                font_name="Calibri", italic=False, wrap=True):
    """Add a simple single-paragraph textbox."""
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.word_wrap = wrap
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.size = font_size
    run.font.bold = bold
    run.font.italic = italic
    run.font.color.rgb = color
    run.font.name = font_name
    return txBox


def add_multiline_textbox(slide, left, top, width, height, lines,
                          font_size=Pt(16), bold=False, color=DARK_GREY,
                          align=PP_ALIGN.LEFT, font_name="Calibri",
                          line_spacing=None, space_after=Pt(4)):
    """Add a textbox with multiple paragraphs (one per item in lines)."""
    txBox = slide.shapes.add_textbox(left, top, width, height)
    tf = txBox.text_frame
    tf.word_wrap = True
    for i, (txt, props) in enumerate(lines):
        if i == 0:
            p = tf.paragraphs[0]
        else:
            p = tf.add_paragraph()
        p.alignment = align
        if space_after:
            p.space_after = space_after
        run = p.add_run()
        run.text = txt
        run.font.size = props.get("size", font_size)
        run.font.bold = props.get("bold", bold)
        run.font.color.rgb = props.get("color", color)
        run.font.name = font_name
        run.font.italic = props.get("italic", False)
    return txBox


def style_table_cell(cell, text, font_size=Pt(14), bold=False,
                      bg_color=None, fg_color=DARK_GREY,
                      align=PP_ALIGN.LEFT, font_name="Calibri",
                      v_anchor=None):
    """Style a single table cell."""
    cell.text = ""
    tf = cell.text_frame
    tf.word_wrap = True
    p = tf.paragraphs[0]
    p.alignment = align
    run = p.add_run()
    run.text = text
    run.font.size = font_size
    run.font.bold = bold
    run.font.color.rgb = fg_color
    run.font.name = font_name
    if bg_color:
        cell.fill.solid()
        cell.fill.fore_color.rgb = bg_color
    if v_anchor:
        cell.vertical_anchor = v_anchor


# ── SLIDE 1: Title ────────────────────────────────────────────────────────────

def slide1_title(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])  # blank
    set_bg(slide, NAVY)

    # Gold accent bar at top
    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(0.08), fill_color=GOLD)

    # Gold accent bar at bottom
    add_rect(slide, Inches(0), Inches(7.42), SLIDE_W, Inches(0.08), fill_color=GOLD)

    # Subtle mid-navy panel for content area
    add_rect(slide, Inches(0.6), Inches(1.6), Inches(12.13), Inches(4.6),
             fill_color=NAVY_LIGHT)

    # Main title
    add_textbox(slide,
                Inches(0.9), Inches(1.9), Inches(11.5), Inches(1.5),
                "AI Due Diligence Platform — Update",
                font_size=Pt(44), bold=True, color=WHITE, align=PP_ALIGN.LEFT)

    # Gold divider line
    add_rect(slide, Inches(0.9), Inches(3.35), Inches(4), Inches(0.05), fill_color=GOLD)

    # Subtitle
    add_textbox(slide,
                Inches(0.9), Inches(3.5), Inches(11.5), Inches(0.7),
                "Risk Taxonomy & Agent Framework Implementation",
                font_size=Pt(24), bold=False, color=GOLD, align=PP_ALIGN.LEFT)

    # Date and company
    add_textbox(slide,
                Inches(0.9), Inches(4.5), Inches(6), Inches(0.4),
                "July 20, 2026",
                font_size=Pt(16), color=WHITE, align=PP_ALIGN.LEFT)

    add_textbox(slide,
                Inches(0.9), Inches(4.9), Inches(6), Inches(0.4),
                "TDI — Internal Stakeholder Briefing",
                font_size=Pt(16), color=WHITE, align=PP_ALIGN.LEFT, italic=True)

    # TDI badge bottom-right
    add_rect(slide, Inches(10.8), Inches(6.8), Inches(2.0), Inches(0.45), fill_color=GOLD)
    add_textbox(slide, Inches(10.8), Inches(6.82), Inches(2.0), Inches(0.38),
                "TDI  CONFIDENTIAL",
                font_size=Pt(10), bold=True, color=NAVY, align=PP_ALIGN.CENTER)


# ── SLIDE 2: Executive Summary ────────────────────────────────────────────────

def slide2_exec_summary(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    # Navy header bar
    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "What We Delivered",
                font_size=Pt(36), bold=True, color=WHITE)

    bullets = [
        ("Implemented 6-agent AI research framework per stakeholder brief",   {"size": Pt(22), "bold": False, "color": DARK_GREY}),
        ("Deployed 15-category risk taxonomy across all reports (DS-6031 compliant)", {"size": Pt(22), "bold": False, "color": DARK_GREY}),
        ("Achieved >85% faithfulness scores on all 3 new company reports",    {"size": Pt(22), "bold": False, "color": DARK_GREY}),
    ]

    y_positions = [Inches(1.8), Inches(3.0), Inches(4.2)]
    for i, ((txt, props), y) in enumerate(zip(bullets, y_positions)):
        # Bullet icon box
        add_rect(slide, Inches(0.5), y, Inches(0.5), Inches(0.5), fill_color=NAVY)
        add_textbox(slide, Inches(0.5), y + Inches(0.07), Inches(0.5), Inches(0.4),
                    str(i + 1), font_size=Pt(18), bold=True, color=WHITE, align=PP_ALIGN.CENTER)
        # Bullet text
        add_multiline_textbox(slide, Inches(1.2), y, Inches(11.4), Inches(0.75),
                              [(txt, props)], space_after=Pt(0))

    # Gold accent bottom-left
    add_rect(slide, Inches(0), Inches(7.35), Inches(13.33), Inches(0.15), fill_color=GOLD)

    # Slide number
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "2", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── SLIDE 3: 6-Agent Framework ────────────────────────────────────────────────

def slide3_agents(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "AI Swarm — 6 Research Agents",
                font_size=Pt(36), bold=True, color=WHITE)

    agents = [
        ("Agent 1", "Company Overview",
         "1–2 para summary, founding date, operations, verified sources only"),
        ("Agent 2", "Company Ownership",
         "UBO chain, >5% shareholders, no assumptions"),
        ("Agent 3", "Sanctions",
         "OFAC SDN/NonSDN, BIS, DoD, EU, UN — direct, secondary & tertiary exposure"),
        ("Agent 4", "Litigation",
         "Criminal vs civil, date filed, judgement, operational impact"),
        ("Agent 5", "Adverse Media",
         "Scandals, investigative reports, financial difficulties"),
        ("Agent 6", "PEP Screening",
         "Leadership & shareholders PEP assessment"),
    ]

    # Table: 3 columns — Agent | Focus | Description
    n_rows = len(agents) + 1
    n_cols = 3
    tbl = slide.shapes.add_table(
        n_rows, n_cols,
        Inches(0.4), Inches(1.55), Inches(12.53), Inches(5.7)
    ).table

    # Column widths
    tbl.columns[0].width = Inches(1.4)
    tbl.columns[1].width = Inches(3.1)
    tbl.columns[2].width = Inches(8.03)

    headers = ["Agent", "Focus Area", "Scope & Instructions"]
    for c, h in enumerate(headers):
        style_table_cell(tbl.cell(0, c), h,
                         font_size=Pt(14), bold=True,
                         bg_color=NAVY, fg_color=WHITE, align=PP_ALIGN.CENTER)

    row_colors = [WHITE, LIGHT_GREY]
    for r, (agent, focus, desc) in enumerate(agents, start=1):
        bg = row_colors[r % 2]
        style_table_cell(tbl.cell(r, 0), agent,
                         font_size=Pt(13), bold=True,
                         bg_color=bg, fg_color=NAVY, align=PP_ALIGN.CENTER)
        style_table_cell(tbl.cell(r, 1), focus,
                         font_size=Pt(13), bold=True,
                         bg_color=bg, fg_color=DARK_GREY)
        style_table_cell(tbl.cell(r, 2), desc,
                         font_size=Pt(12), bold=False,
                         bg_color=bg, fg_color=DARK_GREY)

    add_rect(slide, Inches(0), Inches(7.35), SLIDE_W, Inches(0.15), fill_color=GOLD)
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "3", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── SLIDE 4: 15-Category Risk Taxonomy ───────────────────────────────────────

def slide4_taxonomy(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "DS-6031 Risk Taxonomy — 15 Categories",
                font_size=Pt(34), bold=True, color=WHITE)

    left_cats = [
        "1.  Litigation",
        "2.  Sanctions / Watchlists",
        "3.  PEP Screening",
        "4.  Regulatory Action",
        "5.  Legal Enforcement",
        "6.  Reputational / Adverse Media",
        "7.  Financial Crimes",
        "8.  Licensing Issues",
    ]
    right_cats = [
        "9.  AML Issues",
        "10. ESG and Corruption",
        "11. Operational Controversies / Safety Incidents",
        "12. Cross-border / International Fallout",
        "13. Institutional Credibility / Public Trust",
        "14. Sectoral Risk",
        "15. Defense / Surveillance / Aerospace / Gov Sector",
    ]

    # Left column box
    add_rect(slide, Inches(0.4), Inches(1.5), Inches(5.9), Inches(5.3),
             fill_color=LIGHT_GREY, line_color=NAVY, line_width=Pt(0.75))
    left_lines = [(c, {"size": Pt(14), "color": DARK_GREY}) for c in left_cats]
    add_multiline_textbox(slide, Inches(0.65), Inches(1.65), Inches(5.4), Inches(5.1),
                          left_lines, space_after=Pt(6))

    # Right column box
    add_rect(slide, Inches(6.8), Inches(1.5), Inches(6.1), Inches(5.3),
             fill_color=LIGHT_GREY, line_color=NAVY, line_width=Pt(0.75))
    right_lines = [(c, {"size": Pt(14), "color": DARK_GREY}) for c in right_cats]
    add_multiline_textbox(slide, Inches(7.05), Inches(1.65), Inches(5.7), Inches(5.1),
                          right_lines, space_after=Pt(6))

    # Divider labels
    add_textbox(slide, Inches(6.3), Inches(3.8), Inches(0.5), Inches(0.5),
                "│", font_size=Pt(60), color=GOLD, align=PP_ALIGN.CENTER)

    # Footer note
    add_rect(slide, Inches(0.4), Inches(6.9), Inches(12.53), Inches(0.35),
             fill_color=NAVY)
    add_textbox(slide, Inches(0.5), Inches(6.93), Inches(12.3), Inches(0.3),
                "All 15 categories appear in every report.  Three verification tiers: CONFIRMED / REPORTED / UNVERIFIED",
                font_size=Pt(12), bold=True, color=WHITE, align=PP_ALIGN.CENTER)

    add_rect(slide, Inches(0), Inches(7.35), SLIDE_W, Inches(0.15), fill_color=GOLD)
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "4", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── SLIDE 5: Report Results ───────────────────────────────────────────────────

def slide5_results(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "New Company Reports — Results",
                font_size=Pt(36), bold=True, color=WHITE)

    headers = ["Company", "Faithfulness", "Coverage", "15/15 Categories", "Flags"]
    rows = [
        ("KazMunayGas",                       "97.9%", "97.9%", "\u2713", "0"),
        ("Fortescue Ltd.",                    "90.3%", "90.3%", "\u2713", "0"),
        ("China General Nuclear Power Corp.", "86.3%", "86.3%", "\u2713", "0"),
    ]

    n_rows = len(rows) + 1
    tbl = slide.shapes.add_table(
        n_rows, 5,
        Inches(0.4), Inches(1.6), Inches(12.53), Inches(3.5)
    ).table

    tbl.columns[0].width = Inches(5.0)
    tbl.columns[1].width = Inches(1.9)
    tbl.columns[2].width = Inches(1.9)
    tbl.columns[3].width = Inches(2.1)
    tbl.columns[4].width = Inches(1.63)

    for c, h in enumerate(headers):
        style_table_cell(tbl.cell(0, c), h,
                         font_size=Pt(14), bold=True,
                         bg_color=NAVY, fg_color=WHITE, align=PP_ALIGN.CENTER)

    row_colors = [WHITE, LIGHT_GREY]
    for r, (company, faith, cov, cats, flags) in enumerate(rows, start=1):
        bg = row_colors[r % 2]
        style_table_cell(tbl.cell(r, 0), company, font_size=Pt(14),
                         bg_color=bg, fg_color=DARK_GREY)
        style_table_cell(tbl.cell(r, 1), faith, font_size=Pt(16), bold=True,
                         bg_color=bg, fg_color=SUCCESS_GRN, align=PP_ALIGN.CENTER)
        style_table_cell(tbl.cell(r, 2), cov, font_size=Pt(16), bold=True,
                         bg_color=bg, fg_color=SUCCESS_GRN, align=PP_ALIGN.CENTER)
        style_table_cell(tbl.cell(r, 3), cats, font_size=Pt(18), bold=True,
                         bg_color=bg, fg_color=SUCCESS_GRN, align=PP_ALIGN.CENTER)
        style_table_cell(tbl.cell(r, 4), flags, font_size=Pt(16), bold=True,
                         bg_color=bg, fg_color=DARK_GREY, align=PP_ALIGN.CENTER)

    # Target line
    add_rect(slide, Inches(0.4), Inches(5.3), Inches(12.53), Inches(0.7),
             fill_color=GRN_LIGHT, line_color=SUCCESS_GRN, line_width=Pt(1.5))
    add_textbox(slide, Inches(0.5), Inches(5.42), Inches(12.3), Inches(0.5),
                "Target: Faithfulness \u2265 85%  |  Coverage \u2265 80%  \u2014  ALL PASSED \u2713",
                font_size=Pt(16), bold=True, color=SUCCESS_GRN, align=PP_ALIGN.CENTER)

    add_rect(slide, Inches(0), Inches(7.35), SLIDE_W, Inches(0.15), fill_color=GOLD)
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "5", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── SLIDE 6: Three-Tier Verification ─────────────────────────────────────────

def slide6_tiers(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "Verification Tier Structure",
                font_size=Pt(36), bold=True, color=WHITE)

    tiers = [
        {
            "label": "CONFIRMED",
            "bg": GRN_LIGHT,
            "border": SUCCESS_GRN,
            "label_bg": SUCCESS_GRN,
            "label_fg": WHITE,
            "body": (
                "Government and regulatory sources with retrieved source text.\n\n"
                "Examples: OFAC SDN / NonSDN list entries, BIS Entity List, "
                "court records, official government databases."
            ),
        },
        {
            "label": "REPORTED",
            "bg": AMBER_LIGHT,
            "border": AMBER,
            "label_bg": AMBER,
            "label_fg": WHITE,
            "body": (
                "Credible journalism, NGO reports, or SEC self-disclosures.\n\n"
                "Source is named and reputable but content has not been "
                "independently verified against primary records."
            ),
        },
        {
            "label": "UNVERIFIED",
            "bg": GREY_LIGHT,
            "border": MID_GREY,
            "label_bg": MID_GREY,
            "label_fg": WHITE,
            "body": (
                "Named source, but could not be independently confirmed.\n\n"
                "Included for completeness — should not drive risk decisions "
                "without further investigation."
            ),
        },
    ]

    box_w = Inches(3.9)
    box_h = Inches(4.8)
    xs = [Inches(0.4), Inches(4.72), Inches(9.0)]

    for tier, x in zip(tiers, xs):
        # Outer box
        add_rect(slide, x, Inches(1.55), box_w, box_h,
                 fill_color=tier["bg"], line_color=tier["border"], line_width=Pt(2))
        # Label banner
        add_rect(slide, x, Inches(1.55), box_w, Inches(0.65),
                 fill_color=tier["label_bg"])
        add_textbox(slide, x, Inches(1.6), box_w, Inches(0.55),
                    tier["label"], font_size=Pt(20), bold=True,
                    color=tier["label_fg"], align=PP_ALIGN.CENTER)
        # Body text
        add_textbox(slide, x + Inches(0.15), Inches(2.3),
                    box_w - Inches(0.3), Inches(3.9),
                    tier["body"], font_size=Pt(14), color=DARK_GREY,
                    align=PP_ALIGN.LEFT, wrap=True)

    add_rect(slide, Inches(0), Inches(7.35), SLIDE_W, Inches(0.15), fill_color=GOLD)
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "6", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── SLIDE 7: DS-6031 Compliance Status ───────────────────────────────────────

def slide7_compliance(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "DS-6031 AC1 — Compliance Status",
                font_size=Pt(36), bold=True, color=WHITE)

    # Main green compliance panel
    add_rect(slide, Inches(0.4), Inches(1.55), Inches(12.53), Inches(4.9),
             fill_color=GRN_LIGHT, line_color=SUCCESS_GRN, line_width=Pt(2))

    checks = [
        "All 15 taxonomy categories present in every report",
        "Three-tier structure (CONFIRMED / REPORTED / UNVERIFIED) enforced via code",
        "Faithfulness score \u2265 85% achieved",
        "Citation coverage \u2265 80% achieved",
        "Zero flags on all 3 new company reports",
    ]

    check_lines = []
    for txt in checks:
        check_lines.append(("\u2713  " + txt, {"size": Pt(20), "bold": True, "color": SUCCESS_GRN}))

    add_multiline_textbox(slide, Inches(0.8), Inches(1.75), Inches(11.8), Inches(4.5),
                          check_lines, space_after=Pt(10))

    # Status badge
    add_rect(slide, Inches(4.15), Inches(6.65), Inches(5.0), Inches(0.6),
             fill_color=SUCCESS_GRN)
    add_textbox(slide, Inches(4.15), Inches(6.7), Inches(5.0), Inches(0.5),
                "TICKET STATUS: DONE",
                font_size=Pt(22), bold=True, color=WHITE, align=PP_ALIGN.CENTER)

    add_rect(slide, Inches(0), Inches(7.35), SLIDE_W, Inches(0.15), fill_color=GOLD)
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "7", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── SLIDE 8: Next Steps ───────────────────────────────────────────────────────

def slide8_next_steps(prs):
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    set_bg(slide, WHITE)

    add_rect(slide, Inches(0), Inches(0), SLIDE_W, Inches(1.3), fill_color=NAVY)
    add_rect(slide, Inches(0), Inches(1.3), SLIDE_W, Inches(0.06), fill_color=GOLD)

    add_textbox(slide, Inches(0.5), Inches(0.3), Inches(12), Inches(0.8),
                "Next Steps",
                font_size=Pt(36), bold=True, color=WHITE)

    steps = [
        ("Awaiting detailed agent prompts from Ankita & Davis (expected next week)",
         {"size": Pt(20), "bold": False, "color": DARK_GREY}),
        ("Will apply updated prompts immediately on receipt",
         {"size": Pt(20), "bold": False, "color": DARK_GREY}),
        ("Ready to run additional company reports on request",
         {"size": Pt(20), "bold": False, "color": DARK_GREY}),
        ("DS-6031 AC2: Taxonomy documentation in Confluence (manual action pending)",
         {"size": Pt(20), "bold": False, "color": DARK_GREY}),
    ]

    icons = ["\u2192", "\u2192", "\u2192", "\u26A0"]
    icon_colors = [NAVY, NAVY, NAVY, AMBER]

    y_positions = [Inches(1.75), Inches(2.85), Inches(3.95), Inches(5.05)]

    for (txt, props), icon, ic_col, y in zip(steps, icons, icon_colors, y_positions):
        # Background row
        add_rect(slide, Inches(0.4), y, Inches(12.53), Inches(0.8),
                 fill_color=LIGHT_GREY, line_color=None)
        add_textbox(slide, Inches(0.55), y + Inches(0.1), Inches(0.5), Inches(0.6),
                    icon, font_size=Pt(22), bold=True, color=ic_col, align=PP_ALIGN.CENTER)
        add_multiline_textbox(slide, Inches(1.15), y + Inches(0.05), Inches(11.5), Inches(0.75),
                              [(txt, props)], space_after=Pt(0))

    add_rect(slide, Inches(0), Inches(7.35), SLIDE_W, Inches(0.15), fill_color=GOLD)
    add_textbox(slide, Inches(12.5), Inches(7.1), Inches(0.7), Inches(0.3),
                "8", font_size=Pt(10), color=MID_GREY, align=PP_ALIGN.RIGHT)


# ── Main ──────────────────────────────────────────────────────────────────────

def main():
    prs = Presentation()
    prs.slide_width  = SLIDE_W
    prs.slide_height = SLIDE_H

    slide1_title(prs)
    slide2_exec_summary(prs)
    slide3_agents(prs)
    slide4_taxonomy(prs)
    slide5_results(prs)
    slide6_tiers(prs)
    slide7_compliance(prs)
    slide8_next_steps(prs)

    output = Path("/home/bhavesh/Documents/deep-dd/deep-dd-2026-06-24/DD_Platform_Update.pptx")
    prs.save(output)
    print(f"Saved: {output}")


if __name__ == "__main__":
    main()
