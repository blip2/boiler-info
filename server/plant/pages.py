"""The pages for scans and sheets. All need a login, because they show private notes."""

import hashlib
import json
from pathlib import PurePath

from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import scans
from .models import Asset, EventType, Scan, Sheet
from .sheets import METERS, STAGES, approve, previous_readings, read_sheet, submit

FORM_STAGES = {
    "gas": ["start", "stop"],
    "softened": ["start", "pre_blowdown", "post_blowdown"],
    "feed": ["start", "post_circulating", "pre_blowdown", "post_blowdown"],
}
TEXT = ["date", "end_date", "event_type", "title", "form_version", "comments"]
WHOLE = ["day_number", "treatment_70ml", "treatment_1000ml"]


def staff(view):
    """Signed in, and allowed to work on sheets."""
    return login_required(permission_required("plant.change_sheet", raise_exception=True)(view))


def number(text, kind=float):
    """A number if it is one. Otherwise the text, for read_sheet to complain about."""
    try:
        return kind(text)
    except ValueError:
        return text


def rows(post, prefix, fields):
    """Rows of inputs that share names, leaving out blank ones."""
    columns = [post.getlist(f"{prefix}-{f}") for f in fields]
    for values in zip(*columns):
        row = {f: v.strip() for f, v in zip(fields, values) if v.strip()}
        if set(row) - {"kind", "date"}:
            yield row


def contents_from(post):
    """The form as the same JSON that Claude submits."""
    contents = {k: post.get(k, "").strip() for k in TEXT}
    contents |= {k: number(post.get(k, "").strip(), int) for k in WHOLE}
    readings = {
        meter: {s: number(v) for s in STAGES if (v := post.get(f"reading-{meter}-{s}", "").strip())}
        for meter in METERS
    }
    log = list(rows(post, "log", ["time", "text", "boiler_psi", "line_psi", "date"]))
    for row in log:
        row |= {k: number(row[k]) for k in ("boiler_psi", "line_psi") if k in row}
    contents |= {
        "readings": {k: v for k, v in readings.items() if v},
        "engine_runs": list(rows(post, "run", ["engine", "start", "end", "kind", "date"])),
        "log": log,
        "unclear": [line.strip() for line in post.get("unclear", "").splitlines() if line.strip()],
    }
    return {k: v for k, v in contents.items() if v not in ("", [], {})}


def dictionaries(value):
    return [r for r in value if isinstance(r, dict)] if isinstance(value, list) else []


def show(request, contents, sheet=None, scan=None, pages=(), status=200, note=""):
    """The scan beside the form."""
    reader = read_sheet(contents) if contents.get("date") else None
    around = previous_readings(reader.date) if reader and reader.date else {}
    readings = contents.get("readings")
    readings = readings if isinstance(readings, dict) else {}
    meters = []
    for name, stages in FORM_STAGES.items():
        given = readings.get(name)
        given = given if isinstance(given, dict) else {}
        shown = [s for s in STAGES if s in stages or s in given]
        meters.append({
            "name": name, "label": METERS[name].removesuffix(" meter"),
            "before": (around.get(name) or {}).get("before"), "after": (around.get(name) or {}).get("after"),
            "stages": [(s, s.replace("_", "-").capitalize(), given.get(s)) for s in shown],
        })
    unclear = contents.get("unclear") or []
    found = reader.warnings if reader else []
    engines = list(Asset.objects.filter(type="engine").order_by("pk").values_list("name", flat=True))
    return render(request, "plant/sheet.html", {
        "sheet": sheet, "scan": scan, "pages": pages, "c": contents, "meters": meters, "note": note,
        "errors": reader.errors if reader else [], "warnings": found, "seen": digest(found),
        "unclear": "\n".join(map(str, unclear if isinstance(unclear, list) else [unclear])),
        "runs": dictionaries(contents.get("engine_runs")), "log": dictionaries(contents.get("log")),
        "engines": engines, "event_types": EventType.objects.all(),
        "locked": sheet is not None and sheet.status == Sheet.Status.APPROVED,
    }, status=status)


def digest(warnings):
    return hashlib.sha256(json.dumps(warnings).encode()).hexdigest()


@staff
def home(request):
    all_scans = list(Scan.objects.prefetch_related("sheets")[:30])
    drafts = list(Sheet.objects.filter(status=Sheet.Status.DRAFT).select_related("scan"))
    for sheet in drafts:
        reader = read_sheet(sheet.contents)
        sheet.to_check = len(reader.errors) + len(reader.warnings)
    return render(request, "plant/home.html", {
        "drafts": drafts, "scans": all_scans,
        "approved": Sheet.objects.filter(status=Sheet.Status.APPROVED).select_related("approved_by")[:15],
    })


@staff
@require_POST
def upload(request):
    added = None
    for file in request.FILES.getlist("files"):
        try:
            count = scans.count_pages(file)
        except ValidationError as e:
            messages.error(request, f"{file.name}: {' '.join(e.messages)}")
            continue
        added = Scan.objects.create(
            name=PurePath(file.name).stem[:200], file=file, page_count=count, uploaded_by=request.user
        )
    if not added:
        if not request.FILES:
            messages.error(request, "Choose a file to upload.")
        return redirect("home")
    return redirect("scan", added.pk)


@staff
@require_GET
def scan(request, pk):
    found = get_object_or_404(Scan, pk=pk)
    unread = found.unread_pages()
    return render(request, "plant/scan.html", {
        "scan": found, "pages": [(p, p in unread) for p in range(1, found.page_count + 1)],
        "sheets": found.sheets.order_by("date"), "unread": unread,
    })


@staff
@require_POST
def delete_scan(request, pk):
    found = get_object_or_404(Scan, pk=pk)
    if found.sheets.exists():
        messages.error(request, "This scan has sheets, so it can't be deleted.")
        return redirect("scan", pk)
    scans.delete(found)
    messages.success(request, f"Deleted {found}.")
    return redirect("home")


@staff
@require_GET
def scan_page(request, pk, page):
    found = get_object_or_404(Scan, pk=pk)
    if not 1 <= page <= found.page_count:
        raise Http404
    response = HttpResponse(scans.page_image(found, page), content_type="image/jpeg")
    response["Cache-Control"] = "private, max-age=86400"
    return response


def chosen_pages(request, source):
    """The scan and its pages, from the address of a new sheet."""
    if not source.get("scan", "").isdigit():
        return None, []
    found = get_object_or_404(Scan, pk=source["scan"])
    return found, sorted({int(p) for p in source.getlist("page") if p.isdigit() and 1 <= int(p) <= found.page_count})


@staff
def new_sheet(request):
    if request.method != "POST":
        found, pages = chosen_pages(request, request.GET)
        return show(request, {}, scan=found, pages=pages)
    found, pages = chosen_pages(request, request.POST)
    contents = contents_from(request.POST)
    try:
        sheet, _ = submit(contents, found, pages)
    except ValidationError as e:
        return show(request, contents, scan=found, pages=pages, status=400, note=" ".join(e.messages))
    mark_edited(sheet)
    return finish(request, sheet)


def mark_edited(sheet):
    sheet.edited_at = timezone.now()
    sheet.save(update_fields=["edited_at"])


def finish(request, sheet):
    """After saving: approve if that was asked and there is nothing new to look at."""
    if request.POST.get("do") != "approve":
        messages.success(request, "Saved. It is not in the records until you approve it.")
        return redirect("sheet", sheet.pk)
    if digest(read_sheet(sheet.contents).warnings) != request.POST.get("seen"):
        messages.warning(request, "Saved, but not approved yet. Look at the points to check, then approve.")
        return redirect("sheet", sheet.pk)
    try:
        approve(sheet, request.user)
    except ValidationError as e:
        messages.error(request, " ".join(e.messages))
        return redirect("sheet", sheet.pk)
    messages.success(request, f"{sheet} is approved and in the records.")
    return redirect("home")


@staff
def sheet(request, pk):
    if request.method != "POST":
        found = get_object_or_404(Sheet, pk=pk)
        return show(request, found.contents, found, found.scan, found.pages)
    with transaction.atomic():
        found = get_object_or_404(Sheet.objects.select_for_update(of=("self",)), pk=pk)
        if found.status == Sheet.Status.APPROVED:
            messages.error(request, "This sheet is already approved.")
            return redirect("sheet", pk)
        contents = contents_from(request.POST)
        try:
            submit(contents, old=found)
        except ValidationError as e:
            return show(request, contents, found, found.scan, found.pages, 400, " ".join(e.messages))
        mark_edited(found)
    return finish(request, found)


@staff
@require_POST
def discard_sheet(request, pk):
    with transaction.atomic():
        found = get_object_or_404(Sheet.objects.select_for_update(of=("self",)), pk=pk)
        if found.status == Sheet.Status.APPROVED:
            messages.error(request, "An approved sheet can't be discarded. Correct it instead.")
            return redirect("sheet", pk)
        found.delete()
    messages.success(request, f"Discarded the draft for {found.date:%d %b %Y}.")
    return redirect("home")


@staff
@require_POST
def correct_sheet(request, pk):
    """Start a new draft from an approved sheet. Approving it replaces the first."""
    found = get_object_or_404(Sheet, pk=pk, status=Sheet.Status.APPROVED)
    waiting = Sheet.objects.filter(date=found.date, status=Sheet.Status.DRAFT).first()
    if waiting is None:
        waiting = Sheet.objects.create(
            date=found.date, contents=found.contents, scan=found.scan, pages=found.pages, edited_at=timezone.now()
        )
    return redirect("sheet", waiting.pk)
