"""Local, reviewed terms shared by chat classification and news matching."""

import re
import unicodedata

# Only canonical labels leave the classifier. Keep product names distinct from
# broad topics so a Gemini discussion does not promote every AI headline.
ALIASES = {
    "Gemini": ("双子座模型", "谷歌双子星", "Google DeepMind", "Gemini"),
    "Claude": ("Anthropic", "Claude"),
    "OpenAI": ("OpenAI", "ChatGPT", "GPT-4", "GPT-5"),
    "NVIDIA": ("英伟达", "NVIDIA", "GeForce"),
    "显卡": ("显卡", "GPU"),
    "编程助手": ("编程助手", "Codex", "Copilot", "Cursor"),
    "模型工具调用": ("模型工具调用", "函数调用", "function calling", "tool calling"),
    "软件开发": ("软件开发", "编译", "调试", "代码", "Python", "Rust", "JavaScript"),
    "开源工具": ("开源工具", "开源项目", "GitHub", "GitLab"),
    "人工智能": ("人工智能", "大模型", "机器学习", "模型推理"),
    "游戏": ("游戏", "联机", "通关"),
    "影视": ("影视", "电影", "电视剧", "票房"),
    "火锅": ("火锅",),
    "出行": ("出行", "旅游", "机票"),
    "地震": ("地震", "余震"),
    "利率": ("利率", "加息", "降息"),
}


def _pattern(term):
    escaped = re.escape(term).replace(r"\ ", r"[\s-]*")
    if term.isascii():
        # Allow model version suffixes such as Gemini3, but not 'rust' in 'trust'.
        return rf"(?<![a-z]){escaped}(?![a-z])"
    return escaped


_PATTERNS = {
    name: re.compile("|".join(map(_pattern, terms)), re.I | re.ASCII)
    for name, terms in ALIASES.items()
}


def topic_matches(text: str) -> tuple[str, ...]:
    text = unicodedata.normalize("NFKC", text)
    return tuple(name for name, pattern in _PATTERNS.items() if pattern.search(text))
