"""Bounded, request-local QQ attachments. Only transport-issued resources are accepted."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import io
import math
from pathlib import PurePosixPath
from urllib.parse import urljoin, urlsplit
import wave
from zipfile import ZipFile

from pydantic_ai import BinaryContent

from .media import ImageSourcePolicy, MediaUnavailable, httpx_download

QQ_HOSTS = (
    "nt.qq.com.cn",
    "qpic.cn",
    "ftn.qq.com",
    "grouptalk.c2c.qq.com",
    "groupfile.qq.com",
    "multimedia.nt.qq.com",
)
OFFICE = {
    "word/document.xml": "wordprocessingml.document",
    "xl/workbook.xml": "spreadsheetml.sheet",
    "ppt/presentation.xml": "presentationml.presentation",
}


class AttachmentContent(BinaryContent):
    """Keep the reservation local. Google maps vendor_metadata to videoMetadata."""

    __slots__ = ("token_bound",)
    token_bound: int


@dataclass(frozen=True)
class Attachment:
    content: bytes
    mime: str
    tokens: int

    def binary(self) -> AttachmentContent:
        part = AttachmentContent(self.content, media_type=self.mime)
        part.token_bound = self.tokens
        return part


async def download_qq(url, cap, hosts=QQ_HOSTS):
    policy = ImageSourcePolicy(hosts)
    for _ in range(3):
        await policy.check_url(url)
        if hosts != QQ_HOSTS and urlsplit(url).scheme != "https":
            raise MediaUnavailable("unsafe_url")
        status, data, location = await httpx_download(url, cap, 12)
        if location:
            url = urljoin(url, location)
            continue
        if status == 200 and 0 < len(data) <= cap:
            return data
        raise MediaUnavailable("download_failed")
    raise MediaUnavailable("too_many_redirects")


def attachment_flag(segment):
    kind = segment.get("type")
    if kind == "file":
        data = segment.get("data") or {}
        name = data.get("file_name") or data.get("file") or data.get("name") or ""
        ext = PurePosixPath(str(name)).suffix.lower()
        if ext in {".mp4", ".mov", ".webm", ".mkv"}:
            return "media_video"
        if ext in {".wav", ".mp3", ".ogg", ".flac", ".silk", ".m4a"}:
            return "media_audio"
        return "media_documents"
    return {"video": "media_video", "record": "media_audio"}.get(kind)


async def fetch_attachment(api, group, kind, data, cap):
    size = data.get("file_size") or data.get("size") or 0
    if int(size) > cap:
        raise MediaUnavailable("oversize")
    url = data.get("url") or data.get("temp_url")
    if url:
        try:
            return await download_qq(url, cap)
        except (MediaUnavailable, OSError):
            pass
    if api is None:
        raise MediaUnavailable("no_source")
    if kind == "file" and data.get("file_id"):
        url = await api.group_file_url(group, data["file_id"])
    elif data.get("resource_id"):
        url = (await api.get_image(data["resource_id"])).url
    elif kind == "record" and data.get("file"):
        url, local = await api.record_source(data["file"])
        # Only the gateway's own get_record response may name a local WAV cache.
        # Never open a path supplied in the incoming message.
        if not url and local and local != data["file"] and not local.startswith(("\\", "//")):
            from .media import _read_capped

            path = ImageSourcePolicy.check_local(local)
            if path.suffix.lower() == ".wav":
                raw = await asyncio.to_thread(_read_capped, path, cap)
                if raw.startswith(b"RIFF") and raw[8:12] == b"WAVE":
                    return raw
    else:
        raise MediaUnavailable("no_source")
    return await download_qq(url, cap)


def _document(data):
    if data.startswith(b"%PDF-"):
        from pypdf import PdfReader

        pdf = PdfReader(io.BytesIO(data), strict=True)
        pages = len(pdf.pages)
        if not 1 <= pages <= 100:
            raise MediaUnavailable("pages")
        return Attachment(data, "application/pdf", pages * 1600)
    if data.startswith(b"PK\x03\x04"):
        with ZipFile(io.BytesIO(data)) as package:
            entries = package.infolist()
            if len(entries) > 4096 or sum(x.file_size for x in entries) > 64 << 20:
                raise MediaUnavailable("oversize")
            names = set(package.namelist())
            if "[Content_Types].xml" not in names or any(
                "vbaproject" in n.lower() or ".." in PurePosixPath(n).parts for n in names
            ):
                raise MediaUnavailable("invalid_document")
            for filename, subtype in OFFICE.items():
                if filename in names:
                    mime = "application/vnd.openxmlformats-officedocument." + subtype
                    xml = sum(x.file_size for x in entries if x.filename.endswith(".xml"))
                    slides = sum(
                        n.startswith("ppt/slides/slide") and n.endswith(".xml") for n in names
                    )
                    return Attachment(data, mime, max(2000, slides * 1600, xml // 4))
    if data.startswith(bytes.fromhex("d0cf11e0a1b11ae1")):
        import olefile

        with olefile.OleFileIO(io.BytesIO(data)) as doc:
            for name, mime in (
                ("WordDocument", "msword"),
                ("Workbook", "vnd.ms-excel"),
                ("PowerPoint Document", "vnd.ms-powerpoint"),
            ):
                if doc.exists(name):
                    return Attachment(data, "application/" + mime, max(2000, len(data) // 2))
    raise MediaUnavailable("unsupported_document")


def _silk(data, seconds):
    import pysilk

    # QQ prefixes the SILK header with 0x02. Bound packet count before decoding.
    start = data.index(b"#!SILK_V3") + 9
    packets = 0
    while start < len(data):
        size = int.from_bytes(data[start : start + 2], "little", signed=True)
        start += 2
        if size == -1 and start == len(data):
            break
        if not 0 < size <= 1250 or start + size > len(data):
            raise MediaUnavailable("invalid_silk")
        start += size
        packets += 1
        if packets > seconds * 50:
            raise MediaUnavailable("duration")
    pcm = io.BytesIO()
    pysilk.decode(io.BytesIO(data), pcm, 24000)
    if not 0 < pcm.tell() <= seconds * 48000:
        raise MediaUnavailable("duration")
    output = io.BytesIO()
    with wave.open(output, "wb") as f:
        f.setparams((1, 2, 24000, 0, "NONE", ""))
        f.writeframes(pcm.getvalue())
    return output.getvalue()


def parse_attachment(data, kind, limits):
    """Inspect content, not extensions. Restrict libav to in-memory media containers."""
    if not data or len(data) > limits.media_max_mb << 20:
        raise MediaUnavailable("oversize")
    if kind == "file" and data.startswith((b"%PDF-", b"PK\x03\x04", b"\xd0\xcf\x11\xe0")):
        if not limits.media_documents:
            raise MediaUnavailable("disabled")
        return _document(data)
    if data.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")):
        if not limits.media_audio:
            raise MediaUnavailable("disabled")
        data = _silk(data, limits.media_audio_seconds)
    if data[4:8] == b"ftyp":
        fmt = "mov"
    elif data.startswith(b"\x1aE\xdf\xa3"):
        fmt = "matroska"
    elif data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        fmt = "wav"
    elif data.startswith(b"OggS"):
        fmt = "ogg"
    elif data.startswith(b"fLaC"):
        fmt = "flac"
    elif data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        fmt = "mp3"
    else:
        raise MediaUnavailable("unsupported_format")
    import av

    with av.open(io.BytesIO(data), format=fmt, options={"protocol_whitelist": "pipe"}) as f:
        video = bool(f.streams.video)
        if not video and not f.streams.audio:
            raise MediaUnavailable("empty_media")
        if (video and not limits.media_video) or (not video and not limits.media_audio):
            raise MediaUnavailable("disabled")
        cap = limits.media_video_seconds if video else limits.media_audio_seconds
        duration = (f.duration or 0) / av.time_base
        for packet in f.demux():
            if packet.pts is not None and packet.time_base:
                duration = max(
                    duration, float((packet.pts + (packet.duration or 0)) * packet.time_base)
                )
            if duration > cap:
                raise MediaUnavailable("duration")
        if duration <= 0:
            raise MediaUnavailable("unknown_duration")
    if video:
        mime = {"mov": "video/mp4", "matroska": "video/webm"}.get(fmt)
    else:
        mime = {"mov": "audio/mp4", "matroska": "audio/webm", "mp3": "audio/mpeg"}.get(
            fmt, "audio/" + fmt
        )
    if not mime:
        raise MediaUnavailable("unsupported_format")
    return Attachment(data, mime, 1024 + math.ceil(duration * (480 if video else 40)))


def gif_frames(data, limits):
    from PIL import Image

    with Image.open(io.BytesIO(data)) as gif:
        if gif.format != "GIF" or not gif.is_animated or gif.width * gif.height > 4_000_000:
            raise MediaUnavailable("not_animation")
        times, elapsed = [], 0
        for i in range(301):
            try:
                gif.seek(i)
            except EOFError:
                break
            if i >= 300 or (i + 1) * gif.width * gif.height > 100_000_000:
                raise MediaUnavailable("oversize")
            times.append(elapsed)
            elapsed += max(20, int(gif.info.get("duration", 100)))
            if elapsed > limits.media_video_seconds * 1000:
                raise MediaUnavailable("duration")
        indices = {0, len(times) - 1}
        for n in range(1, 5):
            indices.add(min(range(len(times)), key=lambda i: abs(times[i] - elapsed * n / 5)))
        out = []
        for i in sorted(indices):
            gif.seek(i)
            frame = gif.convert("RGB")
            frame.thumbnail((768, 768))
            buf = io.BytesIO()
            frame.save(buf, "JPEG", quality=85)
            out.append((times[i], Attachment(buf.getvalue(), "image/jpeg", 1500)))
        return out
