"""Media descriptions from mpv, with clearly separate release-name hints.

Only decoded source properties are used: display/output settings and filename
claims must never turn into verified HDR or bit-depth information.
"""

import re
from collections import Counter
from pathlib import Path
from typing import Any

_CODEC_NAMES = {
    "h264": "H.264", "avc": "H.264", "hevc": "HEVC", "h265": "HEVC",
    "av1": "AV1", "vp9": "VP9", "mpeg2video": "MPEG-2", "aac": "AAC",
    "ac3": "Dolby Digital", "eac3": "Dolby Digital Plus", "truehd": "Dolby TrueHD",
    "dts": "DTS", "flac": "FLAC", "opus": "Opus", "mp3": "MP3",
}
_LANGUAGES = {
    "eng": "English", "en": "English", "ces": "Czech", "cze": "Czech", "cs": "Czech",
    "slk": "Slovak", "slo": "Slovak", "sk": "Slovak", "deu": "German", "ger": "German",
    "de": "German", "fra": "French", "fre": "French", "fr": "French", "spa": "Spanish",
    "es": "Spanish", "ita": "Italian", "it": "Italian", "jpn": "Japanese", "ja": "Japanese",
}


def _codec(value: str) -> str:
    return _CODEC_NAMES.get(value.lower(), value.upper())


def _bit_depth(pixel_format: str) -> str:
    # Component depth, not average bits per pixel (12 bpp YUV420 is 8-bit).
    if match := re.search(r"(?:p|gbrap?)(9|10|12|14|16)(?:le|be)?$", pixel_format):
        return f"{match.group(1)}-bit"
    if match := re.fullmatch(r"p0(10|12|16)(?:le|be)?", pixel_format):
        return f"{match.group(1)}-bit"
    if re.fullmatch(r"(?:yuvj?\d+p|nv12|nv21|rgb24|bgr24|rgba|bgra|argb|abgr|gbrp|gray)", pixel_format):
        return "8-bit"
    return ""


def _track_label(track: dict[str, Any]) -> str:
    language = track.get("lang", "")
    parts = [_LANGUAGES.get(language.lower(), language) if language else "Unknown language"]
    if track.get("codec"):
        parts.append(_codec(track["codec"]))
    channels = track.get("demux-channels")
    if channels and not channels.startswith("unknown"):
        parts.append({"stereo": "Stereo", "mono": "Mono"}.get(channels, channels))
    elif count := track.get("demux-channel-count"):
        parts.append(f"{count} channel{'s' if count != 1 else ''}")
    if rate := track.get("demux-samplerate"):
        parts.append(f"{rate / 1000:g} kHz")
    if title := track.get("title"):
        parts.append(title)
    if track.get("external"):
        parts.append("External")
    return " · ".join(parts)


def from_mpv(video: dict, tracks: list[dict], container: str) -> dict[str, Any]:
    """A serializable snapshot of the file's source video and track inventory."""
    videos = [t for t in tracks if t.get("type") == "video" and not t.get("albumart")]
    selected = next((t for t in videos if t.get("selected")), videos[0] if videos else {})
    result: dict[str, Any] = {}
    width, height = video.get("w"), video.get("h")
    if width and height:
        result["resolution"] = f"{width} × {height}"
    if codec := selected.get("codec"):
        result["video_codec"] = _codec(codec)
    if fps := selected.get("demux-fps"):
        result["frame_rate"] = f"{fps:.3f}".rstrip("0").rstrip(".") + " fps"
    pixel = video.get("hw-pixelformat") or video.get("pixelformat", "")
    if depth := _bit_depth(pixel):
        result["bit_depth"] = depth
    if pixel:
        result["pixel_format"] = pixel
    gamma = video.get("gamma", "")
    if video.get("colormatrix") == "dolbyvision":
        result["dynamic_range"] = "Dolby Vision"
    elif gamma in {"pq", "st2084"}:
        result["dynamic_range"] = "HDR (PQ)"
    elif gamma in {"hlg", "arib-std-b67"}:
        result["dynamic_range"] = "HDR (HLG)"
    elif gamma in {"bt.1886", "srgb", "bt.709", "gamma2.2", "gamma2.8"}:
        result["dynamic_range"] = "SDR"
    if (primaries := video.get("primaries")) and primaries != "auto":
        result["color_primaries"] = primaries.upper()
    if container:
        result["container"] = {"matroska,webm": "Matroska / WebM", "matroska": "Matroska", "mkv": "Matroska (MKV)", "mp4": "MP4", "mov,mp4,m4a,3gp,3g2,mj2": "MP4 / QuickTime"}.get(container, container)
    result["audio"] = [_track_label(t) for t in tracks if t.get("type") == "audio"]
    result["subtitles"] = [_track_label(t) for t in tracks if t.get("type") == "sub"]
    return result


def from_filename(name: str) -> dict[str, Any]:
    """Hints only. Absence of an HDR/audio tag says nothing about the file."""
    name = name.replace("_", ".")
    result: dict[str, Any] = {}
    if match := re.search(r"(?<!\w)(480|576|720|1080|1440|2160|4320)[pi](?!\w)", name, re.IGNORECASE):
        result["resolution"] = match.group().lower()
    elif re.search(r"\b(?:4k|uhd)\b", name, re.IGNORECASE):
        result["resolution"] = "4K"
    for pattern, codec in ((r"\b(?:hevc|[xh][ .]?265)\b", "HEVC"), (r"\b(?:avc|[xh][ .]?264)\b", "H.264"), (r"\bav1\b", "AV1"), (r"\bvp9\b", "VP9")):
        if re.search(pattern, name, re.IGNORECASE):
            result["video_codec"] = codec
            break
    for pattern, value in ((r"\b(?:dolby[ .]?vision|dovi)\b", "Dolby Vision"), (r"\bhdr10\+", "HDR10+"), (r"\bhdr10\b", "HDR10"), (r"\bhlg\b", "HDR (HLG)"), (r"\bhdr\b", "HDR"), (r"\bsdr\b", "SDR")):
        if re.search(pattern, name, re.IGNORECASE):
            result["dynamic_range"] = value
            break
    if match := re.search(r"\b(8|10|12)[ .-]?bit\b", name, re.IGNORECASE):
        result["bit_depth"] = f"{match.group(1)}-bit"
    suffix = Path(name).suffix.lower()
    if suffix in {".mkv", ".mp4", ".webm", ".avi", ".mov", ".m4v", ".ts"}:
        result["container"] = suffix[1:].upper()
    return result


def summary(info: dict[str, Any]) -> str:
    return " · ".join(info[key] for key in ("resolution", "video_codec", "dynamic_range", "bit_depth") if info.get(key))


def _quality_fields(filename: str, measured: dict | None) -> dict[str, str]:
    """Comparable quality tiers; exact dimensions remain in file details."""
    info = from_filename(filename)
    if measured:
        info.update(measured)
    resolution = info.get("resolution", "")
    if match := re.fullmatch(r"(\d+) × (\d+)", resolution):
        width = int(match.group(1))
        tier = {7680: "4320p", 3840: "2160p", 4096: "2160p", 2560: "1440p",
                1920: "1080p", 1280: "720p"}.get(width)
        if tier:
            info["resolution"] = tier
    elif resolution == "4K":
        info["resolution"] = "2160p"
    # PQ alone does not establish HDR10. Use a broad HDR category for the
    # overview; the details retain the precise tag or reported transfer.
    if info.get("dynamic_range") in {"HDR (PQ)", "HDR10"}:
        info["dynamic_range"] = "HDR"
    return {key: info[key] for key in ("resolution", "video_codec", "dynamic_range", "bit_depth") if info.get(key)}


_TIER_NAMES = {"4320p": "8K", "2160p": "4K"}
# Cropped or odd-width encodes still belong to the tier they were mastered for.
_WIDTH_TIERS = ((7000, "8K"), (3200, "4K"), (2200, "1440p"), (1700, "1080p"), (1100, "720p"))


def quality_tag(filename: str, measured: dict | None) -> str:
    """The copy's quality at a glance — `4K HDR`, `1080p` — for a crowded shelf."""
    fields = _quality_fields(filename, measured)
    resolution = fields.get("resolution", "")
    if match := re.fullmatch(r"(\d+) × \d+", resolution):
        width = int(match.group(1))
        resolution = next((tier for floor, tier in _WIDTH_TIERS if width >= floor), "SD")
    parts = [_TIER_NAMES.get(resolution, resolution)]
    if fields.get("dynamic_range", "SDR") != "SDR":
        parts.append("HDR")
    return " ".join(part for part in parts if part)


def group_quality(files: list[tuple[str, dict | None]]) -> tuple[str, list[str]]:
    """Typical quality and only the differing properties for each file.

    A value must occur in at least half the files (and at least two files
    in a group) to become a baseline. Missing metadata is not a difference.
    """
    descriptions = [_quality_fields(filename, measured) for filename, measured in files]
    baseline = {}
    variants = {}
    minimum = max(2, (len(files) + 1) // 2) if len(files) > 1 else 1
    for key in ("resolution", "video_codec", "dynamic_range", "bit_depth"):
        counts = Counter(info[key] for info in descriptions if key in info)
        variants[key] = len(counts)
        if counts:
            value, count = counts.most_common(1)[0]
            if count >= minimum:
                baseline[key] = value
    differences = [summary({key: value for key, value in info.items()
                            if (key in baseline and value != baseline[key])
                            or (key not in baseline and variants[key] > 1)})
                   for info in descriptions]
    return summary(baseline), differences
