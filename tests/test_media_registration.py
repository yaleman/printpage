"""Regression tests derived from the deployed QL-700's real PPD."""
import runpy
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import printpage
from printpage import printer, state

FIXTURES = Path(__file__).parent / "fixtures"
ORIGINAL_PPD = (FIXTURES / "brother-ql700-media.ppd").read_text()
REGISTERED_PPD = (FIXTURES / "brother-ql700-registered-media.ppd").read_text()
FILTER = '*cupsFilter: "application/vnd.cups-postscript 0 brother_lpdwrapper_ql700"\n'
FORM = "BrL0F3E00FFD17A"
CHOICES = (
    "PageSize/Media Size: 62x29 62x100 *62X1\n"
    "BrCutLabel/Cut every: *1 2 3\n"
    "BrPriority/Quality: BrSpeed *BrQuality\n"
)
HELPER = runpy.run_path("scripts/printpage-register-media")


@pytest.fixture
def short_label(tmp_path, monkeypatch):
    monkeypatch.setattr(state, "CONFIG_PATH", tmp_path / "printpage.json")
    state.save_state(state.build_default_state(queue_name="Brother_QL700").model_copy(
        update={"stock_is_continuous": True, "stock_width_mm": 62, "stock_length_mm": None}
    ))
    return {
        "name": "Test plug label",
        "width_mm": 62,
        "height_mm": 15,
        "orientation": "portrait",
        "rows": [
            {"text": "0123-456-7890", "level": "dynamic", "alignment": "center"},
            {"text": "GRILLPLATS 0123", "level": "dynamic", "alignment": "center"},
        ],
        "quantity": 1,
    }


@pytest.mark.parametrize("existing", [True, False])
def test_real_driver_short_label_uses_registered_form(short_label, monkeypatch, existing):
    registered = existing
    calls = []
    captured = []

    def run(cmd):
        nonlocal registered
        calls.append(cmd)
        if cmd == ["lpoptions", "-p", "Brother_QL700", "-l"]:
            options = CHOICES.replace(" *62X1", f" *62X1 {FORM}") if registered else CHOICES
            return subprocess.CompletedProcess(cmd, 0, stdout=options, stderr="")
        if cmd == ["sudo", "-n", printer.REGISTER_MEDIA, "62", "15"]:
            registered = True
            return subprocess.CompletedProcess(cmd, 0, stdout=FORM, stderr="")
        if cmd[:2] == ["lp", "-d"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="request id is Brother_QL700-1", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(printer, "run_command", run)
    monkeypatch.setattr(printer, "get_queue_ppd", lambda _: REGISTERED_PPD if registered else ORIGINAL_PPD)
    monkeypatch.setattr(printpage, "html_to_pdf_bytes", lambda html: captured.append(html) or b"%PDF-test")
    # The preview describes the authored design, while print dimensions and
    # printable content come from actual PPD values, not fake custom sizing.
    client = TestClient(printpage.app)
    preview = client.post("/labels.pdf", json=short_label)
    assert preview.status_code == 200
    assert preview.headers["x-printpage-preview"] == ("registered" if existing else "estimated")
    assert all(cmd[0] != "sudo" for cmd in calls)
    calls.clear()
    if existing:
        preview_html = captured[-1]
    response = client.post("/print", json=short_label)
    assert response.status_code == 200, response.text
    assert len(calls) == (2 if existing else 4)
    assert calls[-1][:5] == ["lp", "-d", "Brother_QL700", "-n", "1"]
    assert f"PageSize={FORM}" in calls[-1]
    assert "orientation-requested=3" in calls[-1]
    assert not any("lpadmin" in " ".join(cmd) for cmd in calls)
    assert not any("media=62x15" in " ".join(cmd) for cmd in calls)
    form = next(form for form in printer.parse_media_forms(REGISTERED_PPD) if form.key == FORM)
    assert abs(form.length_mm - 15) < 0.1
    assert abs(form.imageable_width_mm - 59) < 0.2
    assert abs(form.imageable_length_mm - 9.05) < 0.1
    assert "rotate(90deg)" not in captured[-1]
    if existing:
        assert preview_html == captured[-1]
    assert f"size: {form.width_mm:g}mm {form.length_mm:g}mm;" in captured[-1]
    assert f"width: {form.imageable_width_mm:g}mm;" in captured[-1]
    assert f"height: {form.imageable_length_mm:g}mm;" in captured[-1]


@pytest.mark.parametrize("scenario", ["helper-fails", "no-readback", "fractional", "invalid-size"])
def test_registration_failure_never_prints(short_label, monkeypatch, scenario):
    calls = []
    def run(cmd):
        calls.append(cmd)
        if cmd == ["lpoptions", "-p", "Brother_QL700", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=CHOICES, stderr="")
        if cmd == ["sudo", "-n", printer.REGISTER_MEDIA, "62", "15"]:
            return subprocess.CompletedProcess(cmd, int(scenario == "helper-fails"), stdout="", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(printer, "run_command", run)
    monkeypatch.setattr(printer, "get_queue_ppd", lambda _: ORIGINAL_PPD)
    if scenario == "fractional":
        short_label["height_mm"] = 15.5
    elif scenario == "invalid-size":
        short_label["height_mm"] = 12

    response = TestClient(printpage.app).post("/print", json=short_label)
    assert response.status_code in (400, 503), response.text
    assert all(cmd[0] != "lp" for cmd in calls)
    if scenario in ("fractional", "invalid-size"):
        assert len(calls) == 1


def test_helper_security_boundary():
    parse_args = HELPER["parse_args"]
    assert parse_args(["62", "15"]) == (62, 15)
    for args in (
        ["62", "12"], ["62", "1001"], ["61", "15"], ["62", "15.5"],
        ["62", "15;id"], ["62", "--help"], ["--queue", "other"],
        ["Brother_QL700", "62", "15"], ["62", "15", "-d"],
    ):
        with pytest.raises(ValueError):
            parse_args(args)


def test_helper_uses_observed_driver_receipt_and_preserves_existing_forms():
    verify = HELPER["verify_result"]
    assert verify(ORIGINAL_PPD + FILTER, REGISTERED_PPD + FILTER, 62, 15) == FORM
    with pytest.raises(ValueError, match="default media"):
        verify(ORIGINAL_PPD + FILTER, (REGISTERED_PPD + FILTER).replace("*DefaultPageSize: 62X1", f"*DefaultPageSize: {FORM}"), 62, 15)
    with pytest.raises(ValueError):
        verify(ORIGINAL_PPD + FILTER, ORIGINAL_PPD + FILTER, 62, 15)
    with pytest.raises(ValueError, match="existing forms"):
        verify(ORIGINAL_PPD + FILTER, (REGISTERED_PPD + FILTER).replace("175.68 282.46", "175.68 282.00"), 62, 15)


def test_helper_distinguishes_die_cut_from_continuous():
    sizes = HELPER["read_media"](ORIGINAL_PPD + FILTER)
    assert HELPER["exact_form"](sizes, 62, 29) is None
    assert HELPER["exact_form"](sizes, 62, 100) == "62X1"



def test_real_driver_swapped_design_rotates_artwork_once(short_label, monkeypatch):
    short_label["orientation"] = "landscape"
    commands = []
    captured = []

    def run(cmd):
        commands.append(cmd)
        if cmd == ["lpoptions", "-p", "Brother_QL700", "-l"]:
            return subprocess.CompletedProcess(cmd, 0, stdout=CHOICES.replace(" *62X1", f" *62X1 {FORM}"), stderr="")
        if cmd[:2] == ["lp", "-d"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="request sent", stderr="")
        raise AssertionError(cmd)

    monkeypatch.setattr(printer, "run_command", run)
    monkeypatch.setattr(printer, "get_queue_ppd", lambda _: REGISTERED_PPD)
    monkeypatch.setattr(printpage, "html_to_pdf_bytes", lambda html: captured.append(html) or b"%PDF-test")
    client = TestClient(printpage.app)
    assert client.post("/labels.pdf", json=short_label).status_code == 200
    assert client.post("/print", json=short_label).status_code == 200
    assert captured[-1] == captured[-2]
    assert captured[-1].count("rotate(90deg)") == 1
    assert "orientation-requested=3" in commands[-1]


@pytest.mark.parametrize("orientation", ["portrait", "landscape"])
@pytest.mark.parametrize("form_key", [FORM, "62x29"])
def test_heading_fits_imageable_area(short_label, orientation, form_key):
    from weasyprint import HTML

    from printpage import models, stock

    form = next(f for f in printer.parse_media_forms(REGISTERED_PPD) if f.key == form_key)
    short_label.update(
        orientation=orientation,
        height_mm=15 if form_key == FORM else 29,
        rows=[{"text": "1234-567-8901\nGRILPLATS 1234", "level": "h2", "alignment": "center"}],
    )
    profile = models.LabelProfileInput.model_validate(short_label)
    if form_key == "62x29" and orientation == "landscape":
        # A fixed label requires the selected orientation to match its feed.
        profile.width_mm, profile.height_mm = 29, 62
    layout = stock.resolve_print_layout(
        profile, stock_width_mm=62, stock_is_continuous=form_key == FORM, stock_length_mm=29,
    )
    layout = printer.layout_on_media(layout, form)
    html = printpage.render_label_html(profile, layout)
    document = HTML(string=html).render()
    assert len(document.pages) == 1
    lines = [b for b in document.pages[0]._page_box.descendants(placeholders=True) if type(b).__name__ == "LineBox"]
    text = "".join(b.text for line in lines for b in line.children if hasattr(b, "text"))
    assert text.replace(" ", "") == "1234-567-8901GRILPLATS1234"
    assert len(lines) >= 2
    px = printpage.rendering.CSS_PIXELS_PER_MM
    assert sum(line.height for line in lines) <= (layout.content_height_mm - 1) * px
    assert max(line.width for line in lines) <= (layout.content_width_mm - 2) * px
    if not layout.auto_switched_orientation:
        assert len(lines) == 2
        assert lines[0].style["font_size"] == pytest.approx((10 if form_key == FORM else 16) * 96 / 72)
    assert document.write_pdf().startswith(b"%PDF")


def test_impossible_border_stops_submission(short_label, monkeypatch):
    short_label["border"] = {"enabled": True, "inset_mm": 5}
    monkeypatch.setattr(printer, "get_queue_ppd", lambda _: REGISTERED_PPD)
    monkeypatch.setattr(printer, "get_queue_choices", lambda _: printer.parse_lpoptions_choices(
        CHOICES.replace("*62X1", f"*62X1 {FORM}")
    ))
    monkeypatch.setattr(printer, "run_command", lambda cmd: pytest.fail(str(cmd)))
    client = TestClient(printpage.app)
    for path in ("/labels.pdf", "/print"):
        assert client.post(path, json=short_label).status_code == 400
