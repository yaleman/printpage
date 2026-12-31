import re
import shlex
import subprocess
from dataclasses import dataclass, replace
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import urlopen

from fastapi import HTTPException

from .models import LabelProfileInput, QueueStatus
from .stock import ResolvedPrintLayout

DEFAULT_QUEUE_NAME = "Brother_QL700"
REGISTER_MEDIA = "/usr/local/sbin/printpage-register-media"
SUPPORTED_TAPE_WIDTHS = (12, 29, 38, 50, 54, 62)


def run_command(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def parse_lpstat_destinations(output: str) -> tuple[list[str], str | None]:
    queues: list[str] = []
    default_queue: str | None = None

    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("printer "):
            parts = stripped.split()
            if len(parts) >= 2:
                queues.append(parts[1])
        elif stripped.startswith("system default destination:"):
            default_queue = stripped.split(":", 1)[1].strip() or None

    return queues, default_queue


def parse_lpstat_jobs(output: str) -> list[str]:
    job_ids: list[str] = []

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        job_id = line.split(None, 1)[0]
        if job_id:
            job_ids.append(job_id)

    return job_ids


def parse_lpstat_printer_status(
    output: str,
) -> tuple[bool, bool, str, str | None]:
    status_line = next(
        (line.strip() for line in output.splitlines() if line.strip()), ""
    )
    if not status_line:
        return False, False, "unknown", None

    lowered = status_line.lower()
    if " disabled since " in lowered:
        return True, False, "disabled", status_line
    if " now printing " in lowered or " is printing " in lowered:
        return True, True, "printing", status_line
    if " is idle." in lowered:
        return True, True, "idle", status_line
    if " enabled since " in lowered:
        return True, True, "enabled", status_line

    return True, False, "unknown", status_line


def parse_lpoptions_choices(
    output: str,
) -> dict[str, dict[str, str | list[str] | None]]:
    parsed: dict[str, dict[str, str | list[str] | None]] = {}

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line or ":" not in line:
            continue

        name_part, values_part = line.split(":", 1)
        option_name, _, display_name = name_part.partition("/")

        choices: list[str] = []
        default_choice: str | None = None
        for token in shlex.split(values_part.strip()):
            choice = token.lstrip("*")
            choices.append(choice)
            if token.startswith("*"):
                default_choice = choice

        parsed[option_name] = {
            "display_name": display_name or option_name,
            "default": default_choice,
            "choices": choices,
        }

    return parsed


def parse_lpoptions_defaults(output: str) -> dict[str, str]:
    defaults: dict[str, str] = {}

    for token in shlex.split(output.strip()):
        name, separator, value = token.partition("=")
        if not name:
            continue
        defaults[name] = value if separator else "true"

    return defaults


def get_available_queues() -> tuple[list[str], str | None]:
    proc = run_command(["lpstat", "-p", "-d"])
    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to list printers: {proc.stderr.strip() or proc.stdout.strip()}",
        )

    return parse_lpstat_destinations(proc.stdout)


def get_default_queue_name() -> str:
    queues, default_queue = get_available_queues()
    if default_queue:
        return default_queue
    if queues:
        return queues[0]
    return DEFAULT_QUEUE_NAME


def get_queue_choices(queue_name: str) -> dict[str, dict[str, str | list[str] | None]]:
    proc = run_command(["lpoptions", "-p", queue_name, "-l"])
    if proc.returncode != 0:
        raise HTTPException(
            status_code=404,
            detail=f"Failed to read advertised printer options for {queue_name}: {proc.stderr.strip() or proc.stdout.strip()}",
        )

    return parse_lpoptions_choices(proc.stdout)


def get_queue_defaults(queue_name: str) -> dict[str, str]:
    proc = run_command(["lpoptions", "-p", queue_name])
    if proc.returncode != 0:
        raise HTTPException(
            status_code=404,
            detail=f"Failed to read saved printer defaults for {queue_name}: {proc.stderr.strip() or proc.stdout.strip()}",
        )

    return parse_lpoptions_defaults(proc.stdout)


def get_queue_job_ids(queue_name: str) -> list[str]:
    proc = run_command(["lpstat", "-o", queue_name])
    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to read queue status for {queue_name}: {proc.stderr.strip() or proc.stdout.strip()}",
        )

    return parse_lpstat_jobs(proc.stdout)


def read_queue_status(queue_name: str) -> QueueStatus:
    printer_proc = run_command(["lpstat", "-l", "-p", queue_name])
    if printer_proc.returncode != 0:
        detail = printer_proc.stderr.strip() or printer_proc.stdout.strip() or None
        return QueueStatus(
            queue_name=queue_name,
            is_detected=False,
            is_online=False,
            status="missing",
            detail=detail,
            job_ids=[],
        )

    is_detected, is_online, status, detail = parse_lpstat_printer_status(
        printer_proc.stdout
    )
    jobs_proc = run_command(["lpstat", "-o", queue_name])
    job_ids: list[str] = []
    if jobs_proc.returncode == 0:
        job_ids = parse_lpstat_jobs(jobs_proc.stdout)
    elif detail is None:
        detail = jobs_proc.stderr.strip() or jobs_proc.stdout.strip() or None

    return QueueStatus(
        queue_name=queue_name,
        is_detected=is_detected,
        is_online=is_online,
        status=status,
        detail=detail,
        job_ids=job_ids,
    )


def validate_profile_options(
    queue_name: str,
    profile: LabelProfileInput,
    choices: dict[str, dict[str, str | list[str] | None]],
) -> tuple[str, str]:
    cut_choices = choices.get("BrCutLabel", {}).get("choices")
    cut_value = str(profile.cut_every)
    if not isinstance(cut_choices, list) or cut_value not in cut_choices:
        raise HTTPException(
            status_code=400,
            detail=f"Queue {queue_name} does not support BrCutLabel={cut_value}",
        )

    quality_key = None
    if "BrPriority" in choices:
        quality_key = "BrPriority"
    elif "Quality" in choices:
        quality_key = "Quality"

    if quality_key is None:
        raise HTTPException(
            status_code=400,
            detail=f"Queue {queue_name} does not advertise a supported quality option",
        )

    quality_choices = choices.get(quality_key, {}).get("choices")
    if not isinstance(quality_choices, list) or profile.quality not in quality_choices:
        raise HTTPException(
            status_code=400,
            detail=f"Queue {queue_name} does not support {quality_key}={profile.quality}",
        )

    return cut_value, quality_key


@dataclass(frozen=True)
class MediaForm:
    key: str
    width_mm: float
    length_mm: float
    imageable_width_mm: float
    imageable_length_mm: float
    imageable_left_mm: float
    imageable_bottom_mm: float


def get_queue_ppd(queue_name: str) -> str:
    # The service runs on the same Linux host as CUPS. Fetch only its public
    # PPD endpoint rather than requiring access to root-owned spool files.
    try:
        with urlopen(
            f"http://localhost:631/printers/{quote(queue_name, safe='')}.ppd",
            timeout=5,
        ) as response:
            return response.read(1024 * 1024).decode("latin-1")
    except (OSError, URLError) as error:
        raise HTTPException(
            status_code=503,
            detail=f"Cannot read the printer's media definitions for {queue_name}. No print submitted.",
        ) from error


def parse_media_forms(ppd: str) -> list[MediaForm]:
    dimensions: dict[str, tuple[float, float]] = {}
    imageable_areas: dict[str, tuple[float, float, float, float]] = {}
    for line in ppd.splitlines():
        match = re.match(r'^\*(PaperDimension|ImageableArea) ([^/\s:]+)[^:]*:\s*"([^"]+)"', line)
        if not match:
            continue
        kind, name, value = match.groups()
        try:
            numbers = [float(part) for part in value.split()]
            if kind == "PaperDimension" and len(numbers) == 2:
                dimensions[name] = (numbers[0], numbers[1])
            elif kind == "ImageableArea" and len(numbers) == 4:
                imageable_areas[name] = (numbers[2] - numbers[0], numbers[3] - numbers[1], numbers[0], numbers[1])
        except ValueError:
            continue
    scale = 25.4 / 72
    return [
        MediaForm(name, width * scale, length * scale, *(value * scale for value in area))
        for name, (width, length) in dimensions.items()
        if (area := imageable_areas.get(name)) is not None
        and min(width, length, area[0], area[1]) > 0
    ]


def resolve_media_form(
    queue_name: str,
    layout: ResolvedPrintLayout,
    choices: dict[str, dict[str, str | list[str] | None]],
    ppd: str,
) -> MediaForm:
    width = layout.media_width_mm
    length = layout.media_length_mm
    if layout.fit_mode == "cannot_fit":
        raise HTTPException(status_code=400, detail=layout.message or "Design does not fit loaded stock.")
    advertised = choices.get("PageSize", {}).get("choices")
    if not isinstance(advertised, list):
        raise HTTPException(status_code=400, detail=f"Queue {queue_name} has no advertised PageSize choices.")
    # Brother distinguishes continuous 62X1 / BrL* from die-cut 62x29.
    # They are never interchangeable, even when their measurements match.
    matches = [
        form for form in parse_media_forms(ppd)
        if form.key in advertised
        and (form.key.startswith("BrL") or bool(re.fullmatch(r"\d+(?:\.\d+)?X1", form.key))) == layout.is_continuous_roll_media
        and abs(form.width_mm - width) <= 0.5
        and abs(form.length_mm - length) <= 0.5
    ]
    if matches:
        return min(matches, key=lambda form: (abs(form.width_mm - width) + abs(form.length_mm - length), form.key))
    if layout.is_continuous_roll_media:
        detail = (
            f"No registered continuous {width:g} × {length:g} mm media form on {queue_name}. "
            "Register that exact size using Brother's paper-size tool, then retry. "
            "No label was printed; a different cut length will not be substituted."
        )
    else:
        detail = f"No registered die-cut {width:g} × {length:g} mm media form on {queue_name}. No label was printed."
    raise HTTPException(status_code=400, detail=detail)


def register_continuous_media(
    queue_name: str, layout: ResolvedPrintLayout, ppd: str
) -> bool:
    # The privileged helper independently validates dimensions, queue identity
    # and filesystem ownership before making any changes.
    if (
        queue_name != DEFAULT_QUEUE_NAME
        or not layout.is_continuous_roll_media
        or layout.fit_mode == "cannot_fit"
        or '*ModelName: "Brother QL-700"' not in ppd
        or '*VariablePaperSize: False' not in ppd
    ):
        return False
    width = next((w for w in SUPPORTED_TAPE_WIDTHS if abs(w - layout.media_width_mm) <= 0.1), None)
    length = round(layout.media_length_mm)
    if width is None or abs(length - layout.media_length_mm) > 0.001 or not 13 <= length <= 1000:
        raise HTTPException(
            status_code=400,
            detail="QL-700 custom lengths must be whole millimetres, 13–1000 mm, on a supported continuous roll. No print submitted.",
        )
    proc = run_command(["sudo", "-n", REGISTER_MEDIA, str(width), str(length)])
    if proc.returncode != 0:
        raise HTTPException(
            status_code=503,
            detail=f"Could not register continuous {width} × {length} mm media. No print submitted. Check the printer service configuration.",
        )
    return True


def prepare_print_job(
    queue_name: str,
    profile: LabelProfileInput,
    layout: ResolvedPrintLayout,
) -> tuple[str, str, str, ResolvedPrintLayout]:
    if layout.fit_mode == "cannot_fit":
        raise HTTPException(status_code=400, detail=layout.message)
    choices = get_queue_choices(queue_name)
    cut_value, quality_key = validate_profile_options(queue_name, profile, choices)
    ppd = get_queue_ppd(queue_name)
    try:
        form = resolve_media_form(queue_name, layout, choices, ppd)
    except HTTPException:
        if not register_continuous_media(queue_name, layout, ppd):
            raise
        # Never treat successful exit as successful registration. Verify the
        # public CUPS PPD and advertised options again before submitting a job.
        choices = get_queue_choices(queue_name)
        form = resolve_media_form(queue_name, layout, choices, get_queue_ppd(queue_name))
    return form.key, cut_value, quality_key, layout_on_media(layout, form)


def layout_on_media(layout: ResolvedPrintLayout, form: MediaForm) -> ResolvedPrintLayout:
    # The PDF itself is placed on the physical feed axes. CUPS always receives
    # a portrait request; the artwork rotates exactly once, in the renderer.
    if layout.auto_switched_orientation:
        content_width = min(layout.content_width_mm, form.imageable_length_mm)
        content_height = min(layout.content_height_mm, form.imageable_width_mm)
    else:
        content_width = min(layout.content_width_mm, form.imageable_width_mm)
        content_height = min(layout.content_height_mm, form.imageable_length_mm)
    layout = replace(
        layout,
        page_width_mm=form.width_mm,
        page_height_mm=form.length_mm,
        content_width_mm=content_width,
        content_height_mm=content_height,
        artwork_center_x_mm=form.imageable_left_mm + form.imageable_width_mm / 2,
        artwork_center_y_mm=form.length_mm - form.imageable_bottom_mm - form.imageable_length_mm / 2,
    )
    return layout


def preview_on_stock(
    queue_name: str, layout: ResolvedPrintLayout
) -> tuple[ResolvedPrintLayout, str]:
    # Preview is read-only and never registers forms. Use the exact same
    # geometry as printing whenever a valid registered form is available.
    ppd = get_queue_ppd(queue_name)
    choices = get_queue_choices(queue_name)
    try:
        return layout_on_media(layout, resolve_media_form(queue_name, layout, choices, ppd)), "registered"
    except HTTPException:
        if layout.fit_mode == "cannot_fit" or not layout.is_continuous_roll_media:
            raise
        # Before registration, approximate margins using a continuous form for
        # the same roll width. Label will be cut to the requested feed length.
        template = next(
            (
                form for form in parse_media_forms(ppd)
                if re.fullmatch(r"\d+X1", form.key)
                and abs(form.width_mm - layout.media_width_mm) <= 0.5
            ),
            None,
        )
        if template is None:
            raise
        estimated_imageable_length = (
            layout.media_length_mm - (template.length_mm - template.imageable_length_mm)
        )
        if estimated_imageable_length <= 0:
            raise HTTPException(status_code=400, detail="Requested cut is shorter than the printer margins.")
        estimated = replace(
            template,
            length_mm=layout.media_length_mm,
            imageable_length_mm=estimated_imageable_length,
        )
        return layout_on_media(layout, estimated), "estimated"


def submit_print_job(
    queue_name: str,
    quantity: int,
    pdf_path: str,
    *,
    media_value: str,
    cut_value: str,
    quality_key: str,
    quality_value: str,
) -> dict[str, str | bool]:
    cmd = [
        "lp",
        "-d",
        queue_name,
        "-n",
        str(quantity),
        "-o",
        f"PageSize={media_value}",
        "-o",
        "orientation-requested=3",
        "-o",
        "fit-to-page=false",
        "-o",
        "scaling=100",
        "-o",
        "number-up=1",
        "-o",
        f"BrCutLabel={cut_value}",
        "-o",
        "BrCutAtEnd=ON",
        "-o",
        f"{quality_key}={quality_value}",
        pdf_path,
    ]
    proc = run_command(cmd)

    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"Print failed: {proc.stderr.strip() or proc.stdout.strip()}",
        )

    return {"ok": True, "queue": queue_name, "stdout": proc.stdout.strip()}
