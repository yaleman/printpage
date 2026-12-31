from dataclasses import dataclass
from functools import lru_cache
from html import escape
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from jinja2 import Environment, FileSystemLoader, select_autoescape

from .models import LabelProfileInput
from .stock import ResolvedPrintLayout

PACKAGE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = PACKAGE_DIR / "templates"
LABEL_FONT_FAMILY = '"DejaVu Sans", "Liberation Sans", "Noto Sans", Arial, sans-serif'
LABEL_MARGIN_MM = 0.0
SAFE_INSET_MM = 0.5
MIN_HORIZONTAL_INSET_MM = 1.0
FONT_LIMIT_PT = {"normal": 8, "h1": 20, "h2": 16, "h3": 13, "h4": 11, "h5": 9, "h6": 8}
ROW_GAP_MM = 1.0
POINTS_PER_MM = 72 / 25.4
CSS_PIXELS_PER_MM = 96 / 25.4
MAX_DYNAMIC_FONT_PT = 240

templates = Environment(
    loader=FileSystemLoader(str(TEMPLATES_DIR)),
    autoescape=select_autoescape(["html", "xml"]),
)


def mm_to_css(value: float) -> str:
    return f"{value:g}"


def pt_to_css(value: float) -> str:
    return f"{value:.2f}".rstrip("0").rstrip(".")


def label_dimensions_mm(layout: ResolvedPrintLayout) -> dict[str, str]:
    page_width = max(layout.page_width_mm - (LABEL_MARGIN_MM * 2), 1.0)
    page_height = max(layout.page_height_mm - (LABEL_MARGIN_MM * 2), 1.0)
    content_width = max(layout.content_width_mm, 1.0)
    content_height = max(layout.content_height_mm, 1.0)
    return {
        "page_width_mm": mm_to_css(page_width),
        "page_height_mm": mm_to_css(page_height),
        "content_width_mm": mm_to_css(content_width),
        "content_height_mm": mm_to_css(content_height),
        "margin_mm": mm_to_css(LABEL_MARGIN_MM),
    }


@dataclass(frozen=True)
class TextMetrics:
    width_px: float
    height_px: float
    font_style: str
    font_weight: int | str


@lru_cache(maxsize=2048)
def measure_weasyprint_text(
    text: str,
    size_pt: int,
    bold: bool,
    italic: bool,
    wrap_width_mm: float | None = None,
) -> TextMetrics:
    from weasyprint import HTML

    font_weight = 700 if bold else 400
    font_style = "italic" if italic else "normal"
    width = mm_to_css(wrap_width_mm) if wrap_width_mm is not None else "1000"
    whitespace = "pre-wrap" if wrap_width_mm is not None else "nowrap"
    html = f"""<!doctype html>
<html>
  <head>
    <meta charset="utf-8">
    <style>
      @page {{ size: {width}mm 3000mm; margin: 0; }}
      html, body {{ margin: 0; padding: 0; }}
      .measure {{
        font-family: {LABEL_FONT_FAMILY};
        font-size: {size_pt}pt;
        font-weight: {font_weight};
        font-style: {font_style};
        line-height: 1.1;
        white-space: {whitespace};
        overflow-wrap: anywhere;
      }}
    </style>
  </head>
  <body><div class="measure">{escape(text)}</div></body>
</html>"""
    document = HTML(string=html).render()
    text_width = 0.0
    line_height = 0.0
    rendered_style = font_style
    rendered_weight: int | str = font_weight

    def collect_metrics(box: object) -> None:
        nonlocal text_width, line_height, rendered_style, rendered_weight
        # Isolate WeasyPrint's internal box-tree access here so fitting and
        # final PDF rendering still use one layout engine.
        box_type = type(box).__name__
        if box_type == "LineBox":
            line_height += float(getattr(box, "height", 0.0))
            text_width = max(text_width, float(getattr(box, "width", 0.0)))
        if box_type == "TextBox":
            text_width = max(text_width, float(getattr(box, "width", 0.0)))
            style = getattr(box, "style", {})
            rendered_style = style.get("font_style", rendered_style)
            rendered_weight = style.get("font_weight", rendered_weight)
        for child in getattr(box, "children", []):
            collect_metrics(child)

    for page in document.pages:
        collect_metrics(page._page_box)
    if line_height <= 0:
        line_height = size_pt * CSS_PIXELS_PER_MM / POINTS_PER_MM * 1.1
    return TextMetrics(
        width_px=text_width,
        height_px=line_height,
        font_style=rendered_style,
        font_weight=rendered_weight,
    )


def normalize_dynamic_text(text: str) -> str:
    return " ".join(text.split()) or " "


def dynamic_font_size_pt(
    *,
    text: str,
    bold: bool,
    italic: bool,
    available_width_mm: float,
    row_height_mm: float,
    level: str = "dynamic",
) -> float:
    target_width_px = available_width_mm * CSS_PIXELS_PER_MM
    target_height_px = row_height_mm * CSS_PIXELS_PER_MM
    max_height_pt = row_height_mm * POINTS_PER_MM / 1.1
    limit = MAX_DYNAMIC_FONT_PT if level == "dynamic" else FONT_LIMIT_PT[level]
    high = min(int(max_height_pt), limit)
    low = 1
    best = 0

    while low <= high:
        # Most preset rows fit at their requested size on the first pass.
        size = high if high == limit else (low + high) // 2
        if level == "dynamic":
            metrics = measure_weasyprint_text(normalize_dynamic_text(text), size, bold, italic)
        else:
            metrics = measure_weasyprint_text(text, size, bold, italic, available_width_mm)
        if metrics.width_px <= target_width_px and metrics.height_px <= target_height_px:
            best = size
            low = size + 1
        else:
            high = size - 1

    if not best:
        raise HTTPException(status_code=400, detail="Text does not fit. Shorten the text or enlarge the label.")
    return float(best)


def label_rows(
    profile: LabelProfileInput,
    layout: ResolvedPrintLayout,
    content_inset_mm: float,
) -> list[dict[str, Any]]:
    row_count = len(profile.rows)
    width = layout.content_width_mm - 2 * max(content_inset_mm, MIN_HORIZONTAL_INSET_MM)
    height = layout.content_height_mm - 2 * content_inset_mm
    row_height = (height - ROW_GAP_MM * (row_count - 1)) / row_count
    if width <= 0 or row_height <= 0:
        raise HTTPException(status_code=400, detail="No room for text. Reduce the border or row count.")

    rows: list[dict[str, Any]] = []
    for index, row in enumerate(profile.rows):
        size = dynamic_font_size_pt(
            text=row.text,
            bold=row.bold,
            italic=row.italic,
            available_width_mm=width,
            row_height_mm=row_height,
            level=row.level,
        )
        center = content_inset_mm + index * (row_height + ROW_GAP_MM) + row_height / 2
        rows.append({
            **row.model_dump(),
            "text": normalize_dynamic_text(row.text) if row.level == "dynamic" else row.text,
            "font_size_pt": pt_to_css(size),
            "center_mm": mm_to_css(center),
            "width_mm": mm_to_css(width),
        })
    return rows


def render_label_html(profile: LabelProfileInput, layout: ResolvedPrintLayout) -> str:
    template = templates.get_template("labels/label.html")
    page_dimensions = label_dimensions_mm(layout)
    border = profile.border
    border_inset = max(border.inset_mm, SAFE_INSET_MM) if border.enabled else 0.0
    border_thickness = border.thickness_mm if border.enabled else 0.0
    content_inset = border_inset + border_thickness + 0.75 if border.enabled else SAFE_INSET_MM
    return template.render(
        rows=label_rows(profile, layout, content_inset),
        rotate_artwork=layout.auto_switched_orientation,
        artwork_center_x_mm=mm_to_css((layout.artwork_center_x_mm if layout.artwork_center_x_mm is not None else layout.page_width_mm / 2) - layout.content_width_mm / 2),
        artwork_center_y_mm=mm_to_css((layout.artwork_center_y_mm if layout.artwork_center_y_mm is not None else layout.page_height_mm / 2) - layout.content_height_mm / 2),
        border=border,
        border_inset_mm=mm_to_css(border_inset),
        border_thickness_mm=mm_to_css(border_thickness),
        border_radius_mm=mm_to_css(border.radius_mm if border.enabled else 0.0),
        horizontal_inset_mm=mm_to_css(max(content_inset, MIN_HORIZONTAL_INSET_MM)),
        font_family=LABEL_FONT_FAMILY,
        **page_dimensions,
    )


def html_to_pdf_bytes(html: str) -> bytes:
    from weasyprint import HTML

    return HTML(string=html).write_pdf()
