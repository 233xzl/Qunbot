"""LINK-01: turn QQ json/xml card segments into material (title, summary, source, link, preview)."""

import json
import re
from typing import Any
from urllib.parse import urlsplit
import xml.etree.ElementTree as ET

# ASCII only: chat text often glues full-width punctuation to links.
URL = re.compile(r"https?://[^\s\"'<>\u0080-\uffff]+")
_GENERIC_PREVIEW_FRAGMENTS = ("tiqq/remind/img/link.png",)
_XML_MAX_BYTES = 65536
_XML_FORBIDDEN = re.compile(r"<!\s*(?:DOCTYPE|ENTITY)\b", re.I)


def _clean_preview(url: Any) -> str | None:
    if not isinstance(url, str):
        return None
    s = url.strip()
    if not s.startswith(("http://", "https://")):
        return None
    if any(frag in s for frag in _GENERIC_PREVIEW_FRAGMENTS):
        return None
    return s


def _first_str(mapping: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _first_http_url(mapping: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        val = mapping.get(key)
        if isinstance(val, str) and val.strip().startswith(("http://", "https://")):
            return val.strip()
    return None


def _parse_json_card(raw: Any) -> dict | None:
    try:
        card = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    if not isinstance(card, dict):
        return None
    meta = card.get("meta") if isinstance(card.get("meta"), dict) else {}
    app = str(card.get("app") or "")
    preview = None
    if isinstance(meta.get("detail_1"), dict):  # mini program (e.g. bilibili)
        d = meta["detail_1"]
        title, desc, url, source = d.get("desc"), None, d.get("qqdocurl"), d.get("title")
        if not url:
            url = _first_http_url(d, ("url", "jumpUrl"))
        preview = _clean_preview(d.get("preview") or d.get("icon"))
        kind = "miniapp"
    elif isinstance(meta.get("news"), dict):  # tuwen share
        d = meta["news"]
        title, desc, url, source = d.get("title"), d.get("desc"), d.get("jumpUrl"), d.get("tag")
        preview = _clean_preview(d.get("preview") or d.get("icon"))
        kind = "news"
    else:
        title = desc = url = source = None
        for val in meta.values():
            if not isinstance(val, dict):
                continue
            title = title or _first_str(val, ("title", "name", "desc"))
            cand_desc = _first_str(val, ("desc", "summary", "content"))
            if cand_desc and cand_desc != title:
                desc = desc or cand_desc
            url = url or _first_http_url(
                val, ("jumpUrl", "qqdocurl", "musicUrl", "targetUrl", "url", "link")
            )
            source = source or _first_str(val, ("tag", "source", "app_name", "sourceName"))
            preview = preview or _clean_preview(val.get("preview") or val.get("cover") or val.get("pic"))
        if not title:
            title = card.get("prompt")
        kind = "rich" if (url or desc or source or preview) else "other"
        if kind == "other" and not title:
            return None
    out = {
        "app": app,
        "kind": kind,
        "title": str(title) if title else None,
        "desc": str(desc) if desc else None,
        "url": str(url) if url else None,
        "source": str(source) if source else None,
    }
    if preview:
        out["preview"] = preview
    return out


def _parse_xml_card(raw: Any) -> dict | None:
    if not isinstance(raw, str) or not raw.strip() or len(raw) > _XML_MAX_BYTES:
        return None
    if _XML_FORBIDDEN.search(raw):
        return None
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        return None
    url = _first_http_url(root.attrib, ("url",))
    if not url:
        for elem in root.iter("url"):
            if elem.text and elem.text.strip().startswith(("http://", "https://")):
                url = elem.text.strip()
                break
    title = None
    for elem in root.iter("title"):
        if elem.text and elem.text.strip():
            title = elem.text.strip()
            break
    if not title:
        brief = root.attrib.get("brief")
        title = brief.strip() if isinstance(brief, str) and brief.strip() else None
    desc = None
    for tag in ("summary", "des"):
        for elem in root.iter(tag):
            if elem.text and elem.text.strip() and elem.text.strip() != title:
                desc = elem.text.strip()
                break
        if desc:
            break
    source = None
    for elem in root.iter("source"):
        name = elem.attrib.get("name")
        if isinstance(name, str) and name.strip():
            source = name.strip()
            break
    preview = None
    for elem in root.iter("picture"):
        preview = _clean_preview(elem.attrib.get("cover"))
        if preview:
            break
    if not (title or desc or url):
        return None
    out = {
        "app": "xml",
        "kind": "xml",
        "title": title,
        "desc": desc,
        "url": url,
        "source": source,
    }
    if preview:
        out["preview"] = preview
    return out


def forward_card(segment: dict) -> dict | None:
    """Only the two recognized merged-chat envelopes may identify a resource."""
    raw = (segment.get("data") or {}).get("data")
    if not isinstance(raw, str) or not raw or len(raw) > _XML_MAX_BYTES:
        return None
    if segment.get("type") == "json":
        try:
            card = json.loads(raw)
        except (ValueError, RecursionError):
            return None
        if not isinstance(card, dict) or card.get("app") != "com.tencent.multimsg":
            return None
        meta = card.get("meta")
        detail = meta.get("detail") if isinstance(meta, dict) else None
        if not isinstance(detail, dict):
            return None
        news = detail.get("news")
        previews = [
            str(item["text"])[:100] for item in news[:3]
            if isinstance(item, dict) and isinstance(item.get("text"), str)
        ] if isinstance(news, list) else []
        return {"id": detail.get("resid"), "preview": " / ".join(previews)}
    if segment.get("type") == "xml" and not _XML_FORBIDDEN.search(raw):
        try:
            root = ET.fromstring(raw)
        except ET.ParseError:
            return None
        if root.get("serviceID") == "35":
            return {"id": root.get("m_resid"), "preview": (root.get("brief") or "")[:300]}
    return None


def parse_card(segment: Any) -> dict | None:
    """Return card material, or None when the segment is not a readable card."""
    if not isinstance(segment, dict):
        return None
    kind = segment.get("type")
    raw = (segment.get("data") or {}).get("data")
    if kind == "json":
        return _parse_json_card(raw)
    if kind == "xml":
        return _parse_xml_card(raw)
    return None


def message_cards(segments) -> list[dict]:
    return [c for c in (parse_card(s) for s in segments) if c is not None]


def text_urls(text: str) -> list[str]:
    return [u.rstrip(".,;:!?)，。；：！？）】") for u in URL.findall(text)]


BVID = re.compile(r"(?<![0-9A-Za-z])(BV[0-9A-Za-z]{10})(?![0-9A-Za-z])")
AVID = re.compile(r"/video/av(\d{1,12})(?!\d)", re.I)
BILIBILI_HOSTS = ("bilibili.com", "b23.tv", "bili2233.cn")
SHORT_LINK_HOSTS = frozenset({"b23.tv", "bili2233.cn"})


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def is_bilibili(url: str) -> bool:
    host = _host(url)
    return any(host == h or host.endswith("." + h) for h in BILIBILI_HOSTS)


def is_short_link(url: str) -> bool:
    return _host(url) in SHORT_LINK_HOSTS


def bilibili_video_ref(url: str) -> tuple[str, str] | None:
    """("bvid", "BV...") or ("aid", "123") for a bilibili video URL, else None."""
    if not is_bilibili(url) or is_short_link(url):
        return None
    if m := BVID.search(url):
        return "bvid", m.group(1)
    if m := AVID.search(url):
        return "aid", m.group(1)
    return None
