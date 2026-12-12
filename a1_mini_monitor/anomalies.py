"""Read the stored inspection JPEGs, including findings from older monitor versions."""
import html
import json
import re
from datetime import datetime
from pathlib import Path
from contextlib import suppress

from .private_files import save_bytes


PHOTO_NAME = re.compile(r"[0-9]{8}-[0-9]{6}-[0-9]{6}\.jpg")
DETAIL_EVENTS = frozenset(("anomaly", "inspection_ok", "inspection_unclear", "inspection_error", "recheck_ok",
                           "recheck_suspect", "recheck_unclear", "recheck_pending", "auto_resume", "auto_resume_unconfirmed"))


def check_reports(output):
    try:
        log = (output / "checks.jsonl").open("rb")
    except FileNotFoundError:
        return
    with log:
        for line in log:
            try:
                report = json.loads(line)
            except (UnicodeError, ValueError):
                continue
            if isinstance(report, dict):
                yield report


def inspection_photo_name(report):
    relative = report.get("photo")
    if not isinstance(relative, str):
        return None
    name = relative.removeprefix("anomalies/")
    return name if PHOTO_NAME.fullmatch(name) else None


def android_photo_path(builtin):
    photo = Path(builtin)
    return photo.with_stem(photo.stem + "-android")


def archive_photos(output, record, android_jpeg):
    """Preserve the built-in image even if the archive or second camera fails."""
    if record.get("verdict") == "suspect":
        archive = output / "anomalies"
        photo = output / record["photo"]
        with suppress(OSError):
            archive.mkdir(mode=0o700, exist_ok=True)
            if not archive.is_symlink():
                record["photo"] = photo.rename(archive / photo.name).relative_to(output).as_posix()
    if record["event"] == "inspection" and android_jpeg is not None:
        relative = android_photo_path(record["photo"])
        with suppress(OSError):
            save_bytes(output / relative, android_jpeg)
            record["android_photo"] = relative.as_posix()


def inspection_file(output, report, *, android=False):
    if not inspection_photo_name(report):
        return None
    path = output / report["photo"]
    if android:
        relative = android_photo_path(report["photo"])
        if report.get("android_photo") != relative.as_posix() or "android" not in inspection_views(report):
            return None
        path = output / relative
    if not path.parent.is_symlink() and path.is_file() and not path.is_symlink() and path.resolve().is_relative_to(output.resolve()):
        return path
    return None


def inspection_views(report):
    views = report.get("camera_views")
    return [view for view in ("builtin", "android") if view in views] if isinstance(views, list) else []


def inspection_kinds(report):
    verdict = report.get("verdict")
    if report.get("event") == "inspection" and verdict in ("ok", "suspect", "unclear"):
        if not report.get("recheck"):
            return ("anomaly" if verdict == "suspect" else "inspection_" + verdict,)
        kinds = ["recheck_" + verdict]
        if "resume_confirmed" in report:
            kinds.append("auto_resume" if report["resume_confirmed"] else "auto_resume_unconfirmed")
        return kinds
    if report.get("recheck") and report.get("event") not in ("cancelled", "recheck_ended"):
        return ("recheck_pending",)
    return ("inspection_error",) if report.get("event") == "analysis_error" else ()


def find_inspection(output, event):
    kind, stamp = event["kind"], event["time"]
    key = event.get("inspection")
    if key:
        return next((report for report in check_reports(output)
                     if inspection_photo_name(report) == key and kind in inspection_kinds(report)), None)
    # Earlier event rows did not store a photo ID. Use the check covering the
    # event time only when its result and capture time agree unambiguously.
    latest_start = None
    candidates = []
    checks_at_start = 0
    for report in check_reports(output):
        try:
            started = datetime.fromisoformat(report["time"])
            start = started.timestamp()
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if start > stamp or (latest_start is not None and start < latest_start):
            continue
        if start != latest_start:
            latest_start, candidates, checks_at_start = start, [], 0
        checks_at_start += 1
        name = inspection_photo_name(report)
        if not name or kind not in inspection_kinds(report):
            continue
        try:
            captured = datetime.strptime(name, "%Y%m%d-%H%M%S-%f.jpg").replace(tzinfo=started.tzinfo).timestamp()
        except (ValueError, OverflowError):
            continue
        if start <= captured and 0 <= stamp - int(captured) <= 180:
            candidates.append(report)
    return candidates[0] if checks_at_start == 1 and len(candidates) == 1 else None


def evidence(output):
    archive = output / "anomalies"
    photos = {p.name: (p, "") for p in archive.glob("*.jpg")
              if PHOTO_NAME.fullmatch(p.name) and not p.is_symlink() and p.is_file()} if not archive.is_symlink() else {}
    for report in check_reports(output):
        if report.get("event") != "inspection" or report.get("verdict") != "suspect":
            continue
        path = inspection_file(output, report)
        if path:
            photos[path.name] = (path, str(report.get("reason") or ""))
    return photos


def gallery(output):
    cards = []
    for name, (_, reason) in sorted(evidence(output).items(), reverse=True):
        date = f"{name[:4]}/{name[4:6]}/{name[6:8]} {name[9:11]}:{name[11:13]}:{name[13:15]}"
        cards.append(f'<figure><a href="/anomalies/{name}"><img loading="lazy" src="/anomalies/{name}" '
                     f'alt="{date}の判定写真"></a><figcaption><strong>{date}</strong><br>'
                     f'{html.escape(reason)}</figcaption></figure>')
    content = '<div class="photo-grid">' + "".join(cards) + '</div>' if cards else (
        '<p class="gallery-empty">異常の疑いを検知した写真はまだありません。</p>'
    )
    return '<main class="gallery-page"><h1>異常検知の写真</h1>' + content + '</main><script>poll(showPhase);</script>'
