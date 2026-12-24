"""Edition planning, procedural rendering, package verification and replay."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import uuid
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import policy

FMT_WIDTH = 1080
FMT_HEIGHT = 1920
FMT_FPS = 30
FMT_SECONDS = 18.0
BEATS = 4

CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SLOT_RE = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")

COLORS = [
    (80, 220, 255),
    (255, 150, 80),
    (150, 255, 130),
    (235, 130, 255),
]
BG = (11, 16, 32)
FG = (236, 241, 255)
MUTED = (145, 160, 190)


class ValidationError(Exception):
    """The brief or plan is malformed."""


class PolicyStop(Exception):
    """A plan must hold or is denied."""

    def __init__(self, decision: str, reasons: list[str]):
        super().__init__(f"{decision}: {'; '.join(reasons)}")
        self.decision = decision
        self.reasons = reasons


class VerifyError(Exception):
    """A package or replay failed verification."""


class RenderError(Exception):
    """Rendering could not produce a valid package."""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_text(text: str) -> str:
    return _sha256_bytes(text.encode("utf-8"))


def validate_identity(ident: dict) -> None:
    channel = ident.get("channel")
    date = ident.get("date")
    slot = ident.get("slot")
    timezone = ident.get("timezone")
    if not isinstance(channel, str) or not CHANNEL_RE.match(channel):
        raise ValidationError(f"invalid channel id: {channel!r}")
    if not isinstance(date, str) or not DATE_RE.match(date):
        raise ValidationError(f"invalid date: {date!r}")
    try:
        dt.date.fromisoformat(date)
    except ValueError as exc:
        raise ValidationError(f"invalid date: {date!r}") from exc
    if not isinstance(slot, str) or not SLOT_RE.match(slot):
        raise ValidationError(f"invalid slot: {slot!r}")
    if not isinstance(timezone, str) or not timezone:
        raise ValidationError("timezone is required")


def validate_brief(brief: dict) -> None:
    if not isinstance(brief, dict) or brief.get("schema_version") != 1:
        raise ValidationError("brief must be an object with schema_version 1")
    validate_identity(brief)
    if brief.get("format") != "vertical_video":
        raise ValidationError("P0 supports format vertical_video only")
    if brief.get("profile") != "general":
        raise ValidationError("P0 supports the general profile only")
    if brief.get("purpose") not in {"local_evaluation", "commercial"}:
        raise ValidationError("purpose must be local_evaluation or commercial")
    if (brief.get("width"), brief.get("height"), brief.get("fps")) != (
        FMT_WIDTH,
        FMT_HEIGHT,
        FMT_FPS,
    ):
        raise ValidationError("P0 requires 1080x1920 at 30 fps")
    if brief.get("length_seconds") != FMT_SECONDS:
        raise ValidationError("P0 requires an 18 second episode")
    if not brief.get("promise"):
        raise ValidationError("promise is required")

    story = brief.get("story")
    if not isinstance(story, dict):
        raise ValidationError("story is required")
    for key in ("title", "premise", "caption"):
        if not isinstance(story.get(key), str) or not story[key].strip():
            raise ValidationError(f"story.{key} is required")

    beats = story.get("beats")
    if not isinstance(beats, list) or len(beats) != BEATS:
        raise ValidationError(f"story must have exactly {BEATS} beats")
    cursor = 0.0
    seen: set[str] = set()
    for index, beat in enumerate(beats, start=1):
        if not isinstance(beat, dict):
            raise ValidationError(f"beat {index} must be an object")
        beat_id = beat.get("id")
        if not isinstance(beat_id, str) or not beat_id or beat_id in seen:
            raise ValidationError(f"beat {index} needs a unique id")
        seen.add(beat_id)
        start, end = beat.get("start"), beat.get("end")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            raise ValidationError(f"beat {beat_id} needs numeric start and end")
        if abs(start - cursor) > 1e-6 or end <= start:
            raise ValidationError(f"beat {beat_id} must be contiguous and nonempty")
        cursor = float(end)
        if not isinstance(beat.get("text"), str) or not beat["text"].strip():
            raise ValidationError(f"beat {beat_id} needs text")
        if beat.get("template") != "lissajous":
            raise ValidationError(f"beat {beat_id} uses unsupported template")
        params = beat.get("params")
        if not isinstance(params, dict):
            raise ValidationError(f"beat {beat_id} needs params")
        for key in ("a", "b"):
            if not isinstance(params.get(key), int) or not 1 <= params[key] <= 8:
                raise ValidationError(f"beat {beat_id} params.{key} must be 1..8")
        delta = params.get("delta", 0.0)
        if not isinstance(delta, (int, float)) or not math.isfinite(delta):
            raise ValidationError(f"beat {beat_id} params.delta must be finite")
        if not isinstance(params.get("label"), str) or not params["label"].strip():
            raise ValidationError(f"beat {beat_id} needs params.label")
        refs = beat.get("evidence_ids")
        if not isinstance(refs, list) or not refs or not all(isinstance(r, str) for r in refs):
            raise ValidationError(f"beat {beat_id} needs evidence_ids")
    if abs(cursor - FMT_SECONDS) > 1e-6:
        raise ValidationError("beats must cover the full 18 seconds")

    evidence = brief.get("evidence")
    if not isinstance(evidence, list) or not evidence:
        raise ValidationError("evidence is required")
    ev_ids: set[str] = set()
    for item in evidence:
        if not isinstance(item, dict):
            raise ValidationError("evidence entries must be objects")
        ev_id = item.get("id")
        if not isinstance(ev_id, str) or not ev_id or ev_id in ev_ids:
            raise ValidationError("evidence needs unique ids")
        ev_ids.add(ev_id)
        for key in (
            "fact",
            "source",
            "source_url",
            "retrieved_at",
            "digest",
            "credit",
            "rights_ref",
        ):
            if not isinstance(item.get(key), str) or not item[key].strip():
                raise ValidationError(f"evidence {ev_id} needs {key}")
        if "expires" not in item:
            raise ValidationError(f"evidence {ev_id} must state expires (null or ISO date)")
        if item["expires"] is not None:
            try:
                dt.date.fromisoformat(item["expires"])
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"evidence {ev_id} has invalid expires") from exc

    dependencies = brief.get("dependencies")
    if not isinstance(dependencies, list) or not dependencies:
        raise ValidationError("dependencies are required")
    for dep in dependencies:
        if not isinstance(dep, dict) or not isinstance(dep.get("id"), str) or not dep["id"]:
            raise ValidationError("each dependency needs an id")
        if not isinstance(dep.get("profile"), str) or not dep["profile"]:
            raise ValidationError(f"dependency {dep['id']} needs profile")
        permissions = dep.get("permissions")
        if not isinstance(permissions, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in permissions.items()
        ):
            raise ValidationError(f"dependency {dep['id']} needs string permissions")
        terms = dep.get("terms")
        if not isinstance(terms, dict):
            raise ValidationError(f"dependency {dep['id']} needs terms")
        for key in ("name", "version", "digest"):
            if not isinstance(terms.get(key), str) or not terms[key].strip():
                raise ValidationError(f"dependency {dep['id']} terms.{key} is required")
        if "expires" not in dep:
            raise ValidationError(f"dependency {dep['id']} must state expires (null or ISO date)")
        if dep["expires"] is not None:
            try:
                dt.date.fromisoformat(dep["expires"])
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"dependency {dep['id']} has invalid expires") from exc


def validate_evidence(brief: dict, as_of: str) -> list[str]:
    holds: list[str] = []
    by_id = {item["id"]: item for item in brief["evidence"]}
    as_of_date = dt.date.fromisoformat(as_of)
    for beat in brief["story"]["beats"]:
        for ref in beat["evidence_ids"]:
            item = by_id.get(ref)
            if item is None:
                holds.append(f"{beat['id']}: evidence {ref!r} is missing")
                continue
            if item["digest"] != _sha256_text(item["fact"]):
                holds.append(f"{item['id']}: digest does not match its fact")
            expires = item.get("expires")
            if expires is not None:
                try:
                    if dt.date.fromisoformat(expires) < as_of_date:
                        holds.append(f"{item['id']}: evidence expired on {expires}")
                except (TypeError, ValueError):
                    holds.append(f"{item['id']}: invalid expiry date {expires!r}")
    return holds


def admit(brief: dict, *, as_of: str | None = None) -> dict:
    """Validate structure, evidence and policy before any rendering."""
    as_of = as_of or dt.date.today().isoformat()
    try:
        validate_brief(brief)
    except ValidationError as exc:
        raise PolicyStop("HOLD", [f"invalid plan: {exc}"]) from exc
    holds = validate_evidence(brief, as_of)
    decision = policy.evaluate(
        brief["dependencies"],
        purpose=brief["purpose"],
        profile=brief["profile"],
        as_of=as_of,
    )
    reasons = (["HOLD"] if holds else []) + decision["reasons"]
    final = decision["decision"]
    if holds and final == "ALLOW":
        final = "HOLD"
    if final != "ALLOW":
        raise PolicyStop(final, reasons)
    return {
        "decision": "ALLOW",
        "reasons": [],
        "purpose": brief["purpose"],
        "as_of": as_of,
    }


def _font(size: int) -> ImageFont.ImageFont:
    return ImageFont.load_default(size=size)


def _wrap(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> list[str]:
    lines: list[str] = []
    current = ""
    for word in text.split():
        trial = word if not current else f"{current} {word}"
        if draw.textlength(trial, font=font) <= max_width:
            current = trial
        else:
            if not current:
                raise RenderError(f"word does not fit: {word!r}")
            lines.append(current)
            current = word
    if current:
        lines.append(current)
    return lines


def _draw_block(draw, text, font, box, fill, spacing=14) -> None:
    x, y, w, h = box
    lines = _wrap(draw, text, font, w)
    block = "\n".join(lines)
    bbox = draw.multiline_textbbox((x, y), block, font=font, spacing=spacing, align="left")
    if bbox[2] > x + w or bbox[3] > y + h:
        raise RenderError(f"text does not fit its bounds: {text[:40]!r}")
    draw.multiline_text((x, y), block, font=font, fill=fill, spacing=spacing, align="left")


def _curve(a: int, b: int, delta: float, n: int = 720) -> list[tuple[float, float]]:
    return [
        (math.sin(a * t * 2 * math.pi / n + delta), math.sin(b * t * 2 * math.pi / n)) for t in range(n + 1)
    ]


def _scaled(points, cx: float, cy: float, radius: float) -> list[tuple[float, float]]:
    return [(cx + radius * x, cy + radius * y) for x, y in points]


def _beat_base(brief: dict, beat: dict, index: int) -> Image.Image:
    width, height = brief["width"], brief["height"]
    color = COLORS[index % len(COLORS)]
    img = Image.new("RGB", (width, height), BG)
    draw = ImageDraw.Draw(img)
    margin = 84
    content_w = width - 2 * margin

    _draw_block(draw, brief["story"]["title"], _font(64), (margin, 110, content_w, 230), FG)
    label = f"{index + 1}/{len(brief['story']['beats'])} · {beat['params']['label']}"
    _draw_block(draw, label, _font(44), (margin, 350, content_w, 80), color)

    cx, cy, radius = width / 2, 900, 355
    params = beat["params"]
    pts = _scaled(_curve(params["a"], params["b"], params["delta"]), cx, cy, radius)
    dim = tuple(int(c * 0.35) for c in color)
    draw.line(pts, fill=dim, width=10, joint="curve")

    _draw_block(draw, beat["text"], _font(54), (margin, 1330, content_w, 420), FG)
    footer = f"{brief['channel']} · {brief['date']} · 18s visual experiment"
    _draw_block(draw, footer, _font(28), (margin, 1810, content_w, 50), MUTED)
    return img


def _render_frame(base: Image.Image, beat: dict, progress: float, index: int) -> Image.Image:
    img = base.copy()
    draw = ImageDraw.Draw(img)
    width, height = img.size
    cx, cy, radius = width / 2, 900, 355
    color = COLORS[index % len(COLORS)]
    params = beat["params"]
    pts = _scaled(_curve(params["a"], params["b"], params["delta"]), cx, cy, radius)
    end = max(2, int((len(pts) - 1) * max(0.0, min(1.0, progress))) + 1)
    trace = pts[:end]
    if len(trace) >= 2:
        draw.line(trace, fill=color, width=13, joint="curve")
    x, y = trace[-1]
    draw.ellipse((x - 20, y - 20, x + 20, y + 20), fill=(255, 255, 255))
    draw.ellipse((x - 11, y - 11, x + 11, y + 11), fill=color)
    return img


def _encode_video(brief: dict, bases: list[Image.Image], dest: Path) -> None:
    width, height, fps = brief["width"], brief["height"], brief["fps"]
    beats = brief["story"]["beats"]
    total_frames = int(round(brief["length_seconds"] * fps))
    cmd = [
        "ffmpeg",
        "-v",
        "error",
        "-y",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        "-an",
        "-c:v",
        "libx264",
        "-preset",
        "veryfast",
        "-crf",
        "22",
        "-pix_fmt",
        "yuv420p",
        "-movflags",
        "+faststart",
        "-fflags",
        "+bitexact",
        "-flags:v",
        "+bitexact",
        "-map_metadata",
        "-1",
        str(dest),
    ]
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    assert proc.stdin is not None
    try:
        for frame_index in range(total_frames):
            t = frame_index / fps
            beat_index = next(
                (i for i, b in enumerate(beats) if b["start"] <= t < b["end"]),
                len(beats) - 1,
            )
            beat = beats[beat_index]
            progress = (t - beat["start"]) / (beat["end"] - beat["start"])
            frame = _render_frame(bases[beat_index], beat, progress, beat_index)
            proc.stdin.write(frame.tobytes())
    finally:
        proc.stdin.close()
    if proc.wait() != 0:
        raise RenderError("ffmpeg failed to encode the episode")


def _srt_time(seconds: float) -> str:
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3_600_000)
    m, ms = divmod(ms, 60_000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def _build_srt(beats: list[dict]) -> str:
    cues = []
    for i, beat in enumerate(beats, start=1):
        text = " ".join(beat["text"].split())
        cues.append(f"{i}\n{_srt_time(beat['start'])} --> {_srt_time(beat['end'])}\n{text}\n")
    return "\n".join(cues)


def _build_credits(brief: dict) -> str:
    by_id = {item["id"]: item for item in brief["evidence"]}
    used = []
    for beat in brief["story"]["beats"]:
        for ref in beat["evidence_ids"]:
            if ref not in used:
                used.append(ref)
    lines = ["Credits", ""]
    for ref in used:
        item = by_id[ref]
        lines.append(f"- {item['credit']} — {item['source']} ({item['source_url']})")
    lines += [
        "",
        "Disclosure",
        "Visuals are procedurally generated from equations; "
        "no generative model or third-party imagery was used.",
        "",
    ]
    return "\n".join(lines)


def expected_files(beat_count: int) -> set[str]:
    files = {
        "episode.mp4",
        "cover.png",
        "caption.txt",
        "episode.srt",
        "credits.txt",
    }
    files.update(f"frames/scene-{i}.png" for i in range(1, beat_count + 1))
    return files


def render_package(brief: dict, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=False)
    frames_dir = dest / "frames"
    frames_dir.mkdir()
    beats = brief["story"]["beats"]
    bases: list[Image.Image] = []
    for index, beat in enumerate(beats):
        base = _beat_base(brief, beat, index)
        bases.append(base)
        card = _render_frame(base, beat, 1.0, index)
        card.save(frames_dir / f"scene-{index + 1}.png")
    _render_frame(bases[0], beats[0], 1.0, 0).save(dest / "cover.png")
    (dest / "caption.txt").write_text(brief["story"]["caption"].strip() + "\n", encoding="utf-8")
    (dest / "episode.srt").write_text(_build_srt(beats), encoding="utf-8")
    (dest / "credits.txt").write_text(_build_credits(brief), encoding="utf-8")
    _encode_video(brief, bases, dest / "episode.mp4")


def _ffmpeg_version() -> str:
    try:
        result = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return result.stdout.splitlines()[0] if result.stdout else "unknown"


def build_manifest(brief: dict, package_dir: Path, admission: dict) -> dict:
    files: dict[str, dict] = {}
    for rel in sorted(expected_files(len(brief["story"]["beats"]))):
        path = package_dir / rel
        files[rel] = {"sha256": _sha256_file(path), "bytes": path.stat().st_size}
    import PIL

    return {
        "schema_version": 1,
        "edition": {k: brief[k] for k in ("channel", "date", "slot", "timezone")},
        "revision": 1,
        "plan": brief,
        "policy": admission,
        "renderer": {
            "python": platform.python_version(),
            "pillow": PIL.__version__,
            "ffmpeg": _ffmpeg_version(),
            "platform": platform.platform(),
        },
        "files": files,
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
    }


def verify_package(package_dir: Path, manifest: dict) -> None:
    if not package_dir.is_dir():
        raise VerifyError(f"package directory is missing: {package_dir}")
    plan = manifest.get("plan")
    if not isinstance(plan, dict) or "story" not in plan:
        raise VerifyError("manifest plan is missing")
    expected = expected_files(len(plan["story"]["beats"]))
    expected_dirs = {rel.rsplit("/", 1)[0] for rel in expected if "/" in rel}
    manifest_files = manifest.get("files")
    if not isinstance(manifest_files, dict) or set(manifest_files) != expected:
        raise VerifyError("manifest file list does not match the format layout")

    actual: set[str] = set()
    for path in package_dir.rglob("*"):
        rel = path.relative_to(package_dir).as_posix()
        if path.is_symlink():
            raise VerifyError(f"symlink is not allowed: {rel}")
        if path.is_file():
            actual.add(rel)
        elif path.is_dir():
            if rel not in expected_dirs:
                raise VerifyError(f"unexpected directory: {rel}")
        else:
            raise VerifyError(f"unexpected entry: {rel}")
    if actual != expected:
        extra = sorted(actual - expected)
        missing = sorted(expected - actual)
        raise VerifyError(f"package layout mismatch; extra={extra}, missing={missing}")

    for rel in sorted(expected):
        path = package_dir / rel
        if not path.is_file() or path.is_symlink():
            raise VerifyError(f"not a regular file: {rel}")
        size = path.stat().st_size
        if size == 0:
            raise VerifyError(f"empty file: {rel}")
        record = manifest_files[rel]
        if record.get("bytes") != size:
            raise VerifyError(f"size mismatch: {rel}")
        if record.get("sha256") != _sha256_file(path):
            raise VerifyError(f"digest mismatch: {rel}")

    try:
        expected_text = {
            "caption.txt": plan["story"]["caption"].strip() + "\n",
            "episode.srt": _build_srt(plan["story"]["beats"]),
            "credits.txt": _build_credits(plan),
        }
    except (KeyError, TypeError, ValueError) as exc:
        raise VerifyError(f"manifest plan cannot regenerate text sidecars: {exc}") from exc
    for rel, text in expected_text.items():
        if (package_dir / rel).read_text(encoding="utf-8") != text:
            raise VerifyError(f"text sidecar does not match the plan: {rel}")

    _verify_media(package_dir / "episode.mp4", plan)


def _verify_media(path: Path, plan: dict) -> None:
    try:
        probe = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-print_format",
                "json",
                "-show_format",
                "-show_streams",
                str(path),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except (OSError, subprocess.CalledProcessError) as exc:
        raise VerifyError(f"ffprobe failed: {exc}") from exc
    data = json.loads(probe.stdout)
    streams = [s for s in data.get("streams", []) if s.get("codec_type") == "video"]
    if len(streams) != 1:
        raise VerifyError("expected exactly one video stream")
    stream = streams[0]
    if stream.get("codec_name") != "h264" or stream.get("pix_fmt") != "yuv420p":
        raise VerifyError("video must be h264 yuv420p")
    if (stream.get("width"), stream.get("height")) != (plan["width"], plan["height"]):
        raise VerifyError("video dimensions do not match the format")
    if stream.get("avg_frame_rate") != f"{plan['fps']}/1":
        raise VerifyError("video frame rate does not match the format")
    try:
        duration = float(data["format"]["duration"])
    except (KeyError, ValueError) as exc:
        raise VerifyError("video duration is missing") from exc
    if abs(duration - plan["length_seconds"]) > 0.2:
        raise VerifyError(f"video duration {duration} does not match {plan['length_seconds']}")
    decode = subprocess.run(
        ["ffmpeg", "-v", "error", "-i", str(path), "-f", "null", "-"],
        capture_output=True,
        text=True,
    )
    if decode.returncode != 0 or decode.stderr.strip():
        raise VerifyError(f"video failed full decode: {decode.stderr.strip()}")


def paths(out_root: Path, channel: str, date: str) -> dict[str, Path]:
    validate_identity({"channel": channel, "date": date, "slot": "00:00", "timezone": "UTC"})
    base = out_root / "state" / "private" / channel
    return {
        "package": out_root / "packages" / channel / date,
        "manifest": base / f"{date}.json",
        "lock": out_root / "state" / "locks" / channel / f"{date}.lock",
        "tmp": out_root / "state" / "tmp",
    }


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _load_manifest(out_root: Path, channel: str, date: str) -> dict:
    p = paths(out_root, channel, date)["manifest"]
    if not p.is_file():
        raise VerifyError(f"no manifest for {channel}/{date}")
    try:
        manifest = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise VerifyError(f"manifest is unreadable: {exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
        raise VerifyError("manifest schema_version must be 1")
    edition = manifest.get("edition")
    if not isinstance(edition, dict) or (edition.get("channel"), edition.get("date")) != (
        channel,
        date,
    ):
        raise VerifyError("manifest edition does not match the requested channel/date")
    return manifest


def _lock_is_stale(lock: Path) -> bool:
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _acquire_lock(lock: Path) -> int:
    lock.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(2):
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode())
            return fd
        except FileExistsError as exc:
            if attempt == 0 and _lock_is_stale(lock):
                try:
                    lock.unlink()
                except FileNotFoundError:
                    pass
                continue
            raise PolicyStop("HOLD", ["slot is locked by another run"]) from exc
    raise PolicyStop("HOLD", ["could not acquire slot lock"])


def _quarantine_orphan(out_root: Path, channel: str, date: str, package: Path) -> Path:
    dest = out_root / "state" / "quarantine" / channel / date / uuid.uuid4().hex
    dest.parent.mkdir(parents=True, exist_ok=True)
    os.rename(package, dest)
    return dest


def _reuse(out_root: Path, brief: dict, p: dict) -> dict:
    manifest = _load_manifest(out_root, brief["channel"], brief["date"])
    if manifest.get("plan") != brief:
        raise PolicyStop("HOLD", ["slot is already occupied by a different plan"])
    admit(manifest["plan"])
    verify_package(p["package"], manifest)
    return {"status": "reused", "package": str(p["package"]), "decision": "ALLOW"}


def run_edition(brief_path: Path, out_root: Path, *, render=render_package) -> dict:
    brief = json.loads(Path(brief_path).read_text(encoding="utf-8"))
    try:
        validate_identity(brief)
    except ValidationError as exc:
        raise PolicyStop("HOLD", [f"invalid plan: {exc}"]) from exc
    p = paths(out_root, brief["channel"], brief["date"])

    if p["manifest"].is_file():
        return _reuse(out_root, brief, p)

    lock_fd = _acquire_lock(p["lock"])
    try:
        if p["manifest"].is_file():
            return _reuse(out_root, brief, p)
        if p["package"].exists():
            _quarantine_orphan(out_root, brief["channel"], brief["date"], p["package"])

        admission = admit(brief)
        p["tmp"].mkdir(parents=True, exist_ok=True)
        work = p["tmp"] / f"{brief['channel']}-{brief['date']}-{uuid.uuid4().hex}"
        work.mkdir(parents=True)
        try:
            staged = work / "package"
            render(brief, staged)
            manifest = build_manifest(brief, staged, admission)
            verify_package(staged, manifest)
            p["package"].parent.mkdir(parents=True, exist_ok=True)
            if p["package"].exists():
                raise VerifyError("slot appeared during rendering")
            os.rename(staged, p["package"])
            _write_json_atomic(p["manifest"], manifest)
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"status": "created", "package": str(p["package"]), "decision": "ALLOW"}
    finally:
        os.close(lock_fd)
        p["lock"].unlink(missing_ok=True)


def verify_edition(out_root: Path, channel: str, date: str) -> dict:
    manifest = _load_manifest(out_root, channel, date)
    verify_package(paths(out_root, channel, date)["package"], manifest)
    return {
        "status": "verified",
        "package": str(paths(out_root, channel, date)["package"]),
    }


def replay_edition(out_root: Path, channel: str, date: str, *, render=render_package) -> dict:
    manifest = _load_manifest(out_root, channel, date)
    plan = manifest["plan"]
    admit(plan)
    p = paths(out_root, channel, date)
    verify_package(p["package"], manifest)
    p["tmp"].mkdir(parents=True, exist_ok=True)
    work = p["tmp"] / f"replay-{channel}-{date}-{uuid.uuid4().hex}"
    work.mkdir(parents=True)
    try:
        staged = work / "package"
        render(plan, staged)
        rebuilt = build_manifest(plan, staged, manifest["policy"])
        mismatches = [rel for rel, record in manifest["files"].items() if rebuilt["files"].get(rel) != record]
        if set(rebuilt["files"]) != set(manifest["files"]):
            mismatches.append("<file list>")
        if mismatches:
            raise VerifyError(f"replay digests differ for: {', '.join(sorted(mismatches))}")
        verify_package(staged, manifest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return {"status": "replayed", "match": True, "files": len(manifest["files"])}


def inspect_edition(out_root: Path, channel: str, date: str) -> dict:
    manifest = _load_manifest(out_root, channel, date)
    plan = manifest["plan"]
    return {
        "edition": manifest["edition"],
        "revision": manifest["revision"],
        "title": plan["story"]["title"],
        "promise": plan["promise"],
        "policy": manifest["policy"],
        "renderer": manifest["renderer"],
        "files": {rel: rec["bytes"] for rel, rec in sorted(manifest["files"].items())},
        "created_at": manifest["created_at"],
    }
