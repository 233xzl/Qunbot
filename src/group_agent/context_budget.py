"""Per-turn transcript budget. One rendered character is one estimated text token."""

import re

from .context_strategies import DYNAMIC_MESSAGES, RELATION_PRIORITY

DYNAMIC_TOKENS = 5000
BACKGROUND_TOKENS = 1500
GAP_SECONDS = 300
OMISSION = "…［原文有删节］…"


def allocate(
    events: list[dict],
    sizes: dict[str, int],
    reasons: dict[str, str],
    quoted: str | None,
    limit: int,
) -> dict[str, int]:
    """Reserve room for linked sources before spending the rest on nearby chat.

    sizes includes the rendered speaker, number and time, or just an earlier-turn
    reference. Only the returned ids may be committed as visible session messages.
    """
    ranked = []
    for i, event in enumerate(events):
        mid = str(event["message_id"])
        if mid not in sizes:
            continue
        relation, _, method = reasons.get(mid, "").partition("/")
        if mid == quoted:
            rank = -1
        elif relation == "group_continues" or method == "group_followup_chain":
            rank = 1
        elif event.get("_carried"):
            rank = 2
        elif event.get("_session_only"):
            rank = RELATION_PRIORITY["recent_chat"]
        else:
            rank = RELATION_PRIORITY.get(relation, 4)
        ranked.append((rank, -i, mid))

    ranked.sort()
    ranked = ranked[: min(limit, DYNAMIC_MESSAGES)]
    reserved = sum(min(160, sizes[mid]) for rank, _, mid in ranked if rank <= 3)
    remaining, background = DYNAMIC_TOKENS, BACKGROUND_TOKENS
    selected = {}
    for rank, _, mid in ranked:
        size = sizes[mid]
        if rank <= 3:
            reserved -= min(160, size)
        available = remaining - min(reserved, remaining // 2)
        recent = rank == RELATION_PRIORITY["recent_chat"]
        if recent:
            available = min(available, background)
        # Skip fragments too short to keep both a source header and useful content.
        if size > available and available < 160:
            continue
        used = min(available, size)
        selected[mid] = used
        remaining -= used
        if recent:
            background -= used
    return selected


def excerpt(text: str, limit: int, question: str) -> str:
    """Keep the beginning, conclusion and a literal match in an oversized source."""
    if len(text) <= limit:
        return text
    room = limit - 2 * len(OMISSION)
    if room <= 0:
        return OMISSION[: max(limit, 0)]
    edge = room // 3
    width = room - 2 * edge
    # Prefer a longer literal phrase over a common two-character coincidence.
    # Work on neutralized text, without another retrieval or model call.
    middle = text[edge : len(text) - edge]
    words = re.findall(r"\w{2,}", question[:256])
    for n in (12, 8, 5, 3, 2):
        for word in words:
            for i in range(len(word) - n + 1):
                pos = middle.find(word[i : i + n])
                if pos >= 0:
                    start = min(max(0, pos - width // 2), len(middle) - width)
                    return OMISSION.join((text[:edge], middle[start : start + width], text[-edge:]))
    head = (limit - len(OMISSION)) // 2
    return text[:head] + OMISSION + text[-(limit - head - len(OMISSION)) :]
