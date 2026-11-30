"""Codec naming shared by the source model, the probe and device profiles.

One scheme everywhere: video avc/hevc/av1/vp9, audio aac/eac3/ac3/opus/mp3, as device profiles list
them (DeviceProfile.vcodecs/acodecs). Display names come from codec_label.
"""


def codec_family(codecs: str) -> str:
    """Video codec family from an HLS/DASH CODECS string or an fMP4 init segment's box names, named as
    device profiles name them: 'avc', 'hevc', 'av1', 'vp9' ('vp8', 'other' for anything else that isn't
    audio, '' for audio-only or unknown). The one codec namer; display labels come from codec_label."""
    c = (codecs or "").lower()
    # AV1/HEVC/VP9 first: an init segment of those can still carry an 'avc1' compatible brand in ftyp
    if "av01" in c or "av1c" in c:
        return "av1"
    if "hvc1" in c or "hev1" in c or "hvcc" in c or "hevc" in c or "h265" in c:
        return "hevc"
    if "vp09" in c or "vpcc" in c or "vp9" in c:
        return "vp9"
    if "avc1" in c or "avc3" in c or "avcc" in c or "h264" in c:
        return "avc"
    if "vp08" in c or "vp8" in c:
        return "vp8"
    return "other" if any(
        t and not t.startswith("mp4a") and not t.startswith("ec-3") and not t.startswith("ac-3")
        for t in c.split(",")
    ) else ""


def audio_family(codecs: str) -> str:
    """Audio codec family from a CODECS string: 'aac', 'eac3', 'ac3', 'opus', 'mp3', or ''."""
    c = (codecs or "").lower()
    if "mp4a.40.34" in c or "mp4a.6b" in c:
        return "mp3"
    if "mp4a" in c:
        return "aac"
    if "ec-3" in c:
        return "eac3"
    if "ac-3" in c:
        return "ac3"
    if "opus" in c:
        return "opus"
    return ""


def codec_label(family: str) -> str:
    """Display name for a codec family: 'avc' -> 'H.264'."""
    return {"avc": "H.264", "hevc": "HEVC", "av1": "AV1", "vp9": "VP9", "vp8": "VP8"}.get(family, (family or "?").upper())
