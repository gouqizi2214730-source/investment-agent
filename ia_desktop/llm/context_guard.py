"""Pure-Python LLM context-window overflow guard and tiered in-memory prompt compactor.

Zero third-party dependencies (no ``requests``, ``openai``, or ``PySide6``) so it can be
shared across:
- ``ia_desktop.core.compat.apply_openai_compat`` (upstream ``scripts/*.py`` using ``openai`` SDK)
- ``ia_desktop.llm.client`` (desktop ``chat_completion`` and ``stream_chat_completion``)
- Headless offline unit tests.

Design invariants:
- Never modifies files on disk (``data_pack_*.md``, ``anchor_prompt_*.md`` remain untouched).
- Never alters or rounds numeric values; compaction works on whole sections or whole lines.
- Never modifies requests that already fit inside the model's context window (only triggers
  reactively on an actual HTTP 400/413/422 context-overflow or unsupported-parameter error).
- Never caches ``context_limit`` across separate top-level calls so raising Context Length in
  LM Studio / Ollama takes effect immediately without restarting the GUI.
"""
from __future__ import annotations

import copy
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Any, Callable

MIN_REPORT_CONTEXT_TOKENS: int = 2048
MIN_GENERIC_CONTEXT_TOKENS: int = 512
MIN_OUTPUT_TOKENS: int = 256
_DEFAULT_CHARS_PER_TOKEN: float = 1.6
_MIN_CHARS_PER_TOKEN: float = 0.35
_MAX_CHARS_PER_TOKEN: float = 6.0

_CONTEXT_HTTP_STATUSES: frozenset[int] = frozenset({400, 413, 422})
_PARAM_HTTP_STATUSES: frozenset[int] = frozenset({400, 422})

_OVERFLOW_KEYWORDS: tuple[str, ...] = (
    "exceed_context_size",
    "context_length_exceeded",
    "context_window_exceeded",
    "prompt is too long",
    "maximum context length",
    "exceeds the available context",
    "exceeds context limit",
    "exceeds context size",
    "exceeds the context window",
    "context length of only",
    "too many tokens",
    "input is too long",
    "reduce the length of the messages",
)

_RE_LLAMACPP = re.compile(
    r"request\s*\(\s*(\d+)\s*tokens?\s*\)\s*exceeds\s+(?:the\s+)?available\s+context\s+(?:size|length|window|limit)\s*\(\s*(\d+)\s*tokens?\s*\)",
    re.IGNORECASE,
)
_RE_OPENAI_BOTH = re.compile(
    r"maximum\s+context\s+(?:length|size)\s+is\s+(\d+)\s*tokens?.*?requested\s+(\d+)\s*tokens?"
    r"(?:\s*\(\s*(\d+)\s+in\s+the\s+messages?,\s*(\d+)\s+in\s+the\s+completion\s*\))?",
    re.IGNORECASE | re.DOTALL,
)
_RE_VLLM_MSGS = re.compile(
    r"maximum\s+context\s+(?:length|size)\s+is\s+(\d+)\s*tokens?.*?"
    r"(?:messages?\s+resulted\s+in|your\s+request\s+has)\s+(\d+)\s*(?:input\s+)?tokens?",
    re.IGNORECASE | re.DOTALL,
)
_RE_MAX_TOKENS_TOO_LARGE = re.compile(r"max_tokens\s+is\s+too\s+large\s*:\s*(\d+)", re.IGNORECASE)
_RE_SUM_EXCEEDS = re.compile(
    r"input\s+length\s+and\s+max_tokens\s+exceed\s+context\s+(?:limit|size|length|window)\s*:\s*(\d+)\s*\+\s*(\d+)\s*>\s*(\d+)",
    re.IGNORECASE,
)
_RE_ANTHROPIC = re.compile(r"prompt\s+is\s+too\s+long\s*:\s*(\d+)\s*tokens?\s*>\s*(\d+)", re.IGNORECASE)
_RE_LMSTUDIO_KEEP = re.compile(
    r"(?:keep\s+the\s+first|number\s+of\s+tokens)\s*[:(]?\s*(\d+)\s*tokens?.*?context\s+(?:length|size|window)\s+of\s+(?:only\s+)?(\d+)\s*tokens?",
    re.IGNORECASE | re.DOTALL,
)
_RE_GENERIC_PAIR = re.compile(
    r"(\d+)\s*tokens?\s*(?:exceeds?|greater\s+than|>)\s*(?:the\s+)?(?:max(?:imum)?|available|model(?:'s)?)?\s*context\s*(?:length|size|window|limit)?\s*\(?\s*(\d+)",
    re.IGNORECASE,
)
_RE_MAX_OUTPUT_CAP = re.compile(
    r"max_tokens.*?(?:(?:must\s+be\s+)?(?:at\s+most|<=)\s*(\d+)|>\s*(\d+)\s*,?\s*which\s+is\s+the\s+maximum\s+allowed\s+(?:number\s+of\s+)?output\s+tokens)",
    re.IGNORECASE,
)

# Known outer section headings in scripts/report_generator.py & scripts/data_assembler.py.
# Stopping only at known outer boundaries prevents injected correlation/scorecard/news sub-headings
# (e.g. "## 口径披露", "## 增长维度", "## 本周新闻摘要") from leaving orphan blocks behind.
_REPORT_OUTER_BOUNDARIES: tuple[str, ...] = (
    "## 分析框架",
    "## 上期报告摘要",
    "## 用户技术面观察",
    "## 本周重要新闻",
    "## 本周市场数据",
    "## 输出要求",
)
_DATA_PACK_BOUNDARIES: tuple[str, ...] = _REPORT_OUTER_BOUNDARIES + (
    "## 数据锚点清单",
    "# 投资数据包",
    "## 数据源状态",
    "## ⚠️ 数据质量降级披露",
    "## 全球市场",
    "## 汇率与商品",
    "## 利率与信用",
    "## 宏观指标",
    "## 中国市场",
    "## 经济体观察",
    "## 联邦基金期货",
    "## 对账与跨指标核验",
    "## 跨资产相关性",
    "## 宏观体制评分卡",
    "## ⚠️ 本期宏观体制评分卡缺失",
    "## 新闻摘要",
)
_NEWS_APPENDIX_BOUNDARIES: tuple[str, ...] = _REPORT_OUTER_BOUNDARIES + ("#### 来源索引",)

_COMPACT_OUTPUT_REQUIREMENTS: str = (
    "## 输出要求\n"
    "请严格按以下七节结构输出，仅使用保留的精确数字（保留两位小数，不得编造或推算），"
    "不输出资产配置建议、评级或价格预测，缺失项如实写明：\n"
    "### 一、本周全球宏观概览（四经济体：美国/中国/欧元区/日本，每节末写「数据缺口: ...」）\n"
    "### 二、全球资产概览（表格：资产名称、收盘价/水平、周涨跌幅、关键信号）\n"
    "### 三、本周重要变化（按重要性排序，区分已证实变化与方向性小幅变化）\n"
    "### 四、跨经济体/跨资产比较（至少1个真实比较，标注观测日口径，相关≠因果）\n"
    "### 五、研究性解释（主解释+竞争性解释，显式标注【事实】/【推断】/【假设】）\n"
    "### 六、后续观察（跟踪变量/事件与关键阈值）\n"
    "### 七、数据与来源说明（研究时点、各通道状态、缺口清单）\n"
    "书写规范：现值写在前、前值括号注明（例：失业率4.0%（前值4.1%）），勿以「从X降至Y」句式让前值抢先；"
    "A股成交额须标注口径（沪深两市/沪市/深市）；全文控制在约5000字以内，优先写完七节再展开细节。\n"
)

_TRUNC_NOTE_GENERIC: str = "\n\n... [因模型上下文窗口受限，中间部分内容已省略] ...\n\n"


@dataclass(frozen=True)
class ContextOverflowInfo:
    """Parsed token counts from a provider context-window overflow error."""

    requested_tokens: int | None
    context_limit: int | None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    raw_message: str = ""

    @property
    def effective_prompt_tokens(self) -> int | None:
        if self.prompt_tokens is not None and self.prompt_tokens > 0:
            return self.prompt_tokens
        if (
            self.requested_tokens is not None
            and self.completion_tokens is not None
            and self.requested_tokens > self.completion_tokens
        ):
            return self.requested_tokens - self.completion_tokens
        if self.requested_tokens is not None and self.requested_tokens > 0:
            return self.requested_tokens
        return None


@dataclass
class CompactionResult:
    """Result of compacting chat ``messages`` to fit a target character budget."""

    messages: list[dict[str, Any]]
    changed: bool
    tier: int
    dropped_labels: list[str] = field(default_factory=list)
    before_chars: int = 0
    after_chars: int = 0


class UnrecoverableContextError(RuntimeError):
    """Raised when the model context window cannot fit even the minimum compacted prompt."""

    def __init__(self, message: str, *, info: ContextOverflowInfo | None = None) -> None:
        super().__init__(message)
        self.info = info


def safe_log(msg: str) -> None:
    """Print diagnostic text safely across Windows GBK / redirected stdio."""
    try:
        print(msg, flush=True)
    except Exception:
        try:
            print(msg.encode("ascii", "replace").decode("ascii"), flush=True)
        except Exception:
            pass


def should_fast_fail_exit() -> bool:
    """Return True when running upstream ``report_generator.py`` as ``__main__`` CLI."""
    if os.environ.get("IA_CONTEXT_GUARD_NO_EXIT") == "1":
        return False
    argv0 = sys.argv[0] if sys.argv else ""
    return os.path.basename(str(argv0).replace("\\", "/")) == "report_generator.py"


def extract_error_text_and_status(exc: BaseException) -> tuple[int | None, str]:
    """Extract ``(http_status_code, combined_error_text)`` from OpenAI / requests / generic errors."""
    status = getattr(exc, "status_code", None)
    resp = getattr(exc, "response", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    try:
        status_int = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_int = None

    parts: list[str] = []
    s = str(exc or "").strip()
    if s:
        parts.append(s[:2000])
    body = getattr(exc, "body", None)
    if body is not None:
        try:
            bs = str(body).strip()
            if bs and bs not in s:
                parts.append(bs[:2000])
        except Exception:
            pass
    if resp is not None:
        try:
            rt = getattr(resp, "text", None)
            if isinstance(rt, str) and rt.strip() and rt.strip()[:200] not in s:
                parts.append(rt.strip()[:2000])
        except Exception:
            pass
    return status_int, " | ".join(parts)


def parse_context_overflow(
    error_text: str,
    status_code: int | None = None,
    *,
    allow_ok_status: bool = False,
) -> ContextOverflowInfo | None:
    """Parse provider error text into :class:`ContextOverflowInfo`, or ``None`` if unrelated."""
    allowed = _CONTEXT_HTTP_STATUSES | {200} if allow_ok_status else _CONTEXT_HTTP_STATUSES
    if status_code is not None and status_code not in allowed:
        return None
    text = str(error_text or "")
    if not text.strip():
        return None

    m = _RE_LLAMACPP.search(text)
    if m:
        req, ctx = int(m.group(1)), int(m.group(2))
        return ContextOverflowInfo(requested_tokens=req, context_limit=ctx, prompt_tokens=req, raw_message=text[:400])

    m = _RE_SUM_EXCEEDS.search(text)
    if m:
        pt, ct, ctx = int(m.group(1)), int(m.group(2)), int(m.group(3))
        return ContextOverflowInfo(
            requested_tokens=pt + ct,
            context_limit=ctx,
            prompt_tokens=pt,
            completion_tokens=ct,
            raw_message=text[:400],
        )

    m = _RE_OPENAI_BOTH.search(text)
    if m:
        ctx, req = int(m.group(1)), int(m.group(2))
        pt = int(m.group(3)) if m.group(3) else None
        ct = int(m.group(4)) if m.group(4) else None
        return ContextOverflowInfo(
            requested_tokens=req,
            context_limit=ctx,
            prompt_tokens=pt,
            completion_tokens=ct,
            raw_message=text[:400],
        )

    m = _RE_VLLM_MSGS.search(text)
    if m:
        ctx, pt = int(m.group(1)), int(m.group(2))
        mt = _RE_MAX_TOKENS_TOO_LARGE.search(text)
        ct = int(mt.group(1)) if mt else None
        req = pt + ct if ct is not None else pt
        return ContextOverflowInfo(
            requested_tokens=req,
            context_limit=ctx,
            prompt_tokens=pt,
            completion_tokens=ct,
            raw_message=text[:400],
        )

    m = _RE_ANTHROPIC.search(text)
    if m:
        pt, ctx = int(m.group(1)), int(m.group(2))
        return ContextOverflowInfo(requested_tokens=pt, context_limit=ctx, prompt_tokens=pt, raw_message=text[:400])

    m = _RE_LMSTUDIO_KEEP.search(text)
    if m:
        pt, ctx = int(m.group(1)), int(m.group(2))
        return ContextOverflowInfo(requested_tokens=pt, context_limit=ctx, prompt_tokens=pt, raw_message=text[:400])

    low = text.lower()
    if any(kw in low for kw in _OVERFLOW_KEYWORDS):
        mg = _RE_GENERIC_PAIR.search(text)
        if mg:
            req, ctx = int(mg.group(1)), int(mg.group(2))
            if req > ctx > 0:
                return ContextOverflowInfo(requested_tokens=req, context_limit=ctx, raw_message=text[:400])
        return ContextOverflowInfo(requested_tokens=None, context_limit=None, raw_message=text[:400])
    return None


def parse_max_output_limit(
    error_text: str,
    status_code: int | None = None,
    *,
    allow_ok_status: bool = False,
) -> int | None:
    """Parse a pure output-token cap error (e.g. ``max_tokens: 32000 > 8192``)."""
    allowed = _PARAM_HTTP_STATUSES | {200} if allow_ok_status else _PARAM_HTTP_STATUSES
    if status_code is not None and status_code not in allowed:
        return None
    m = _RE_MAX_OUTPUT_CAP.search(str(error_text or ""))
    if not m:
        return None
    raw = m.group(1) or m.group(2)
    try:
        val = int(raw)
        return val if val >= MIN_OUTPUT_TOKENS else None
    except (TypeError, ValueError):
        return None


def detect_unsupported_params(
    error_text: str,
    status_code: int | None = None,
    *,
    allow_ok_status: bool = False,
) -> set[str]:
    """Identify rejected optional OpenAI parameters on HTTP 400/422 (non-overflow errors only)."""
    allowed = _PARAM_HTTP_STATUSES | {200} if allow_ok_status else _PARAM_HTTP_STATUSES
    if status_code is not None and status_code not in allowed:
        return set()
    low = str(error_text or "").lower()
    if not low or parse_context_overflow(low, status_code, allow_ok_status=allow_ok_status) is not None:
        return set()
    markers = ("unsupported", "unrecognized", "unknown", "unexpected", "not allowed", "not supported", "invalid", "extra inputs are not permitted", "extra_forbidden")
    if not any(mk in low for mk in markers):
        return set()
    found: set[str] = set()
    for param in ("reasoning_effort", "chat_template_kwargs", "stream_options", "max_tokens", "temperature"):
        if param in low:
            found.add(param)
    return found


def count_messages_chars(messages: list[dict[str, Any]]) -> int:
    """Count total string characters across chat messages."""
    total = 0
    for m in messages:
        if not isinstance(m, dict):
            continue
        content = m.get("content")
        if isinstance(content, str):
            total += len(content)
    return total


def is_weekly_report_prompt(messages: list[dict[str, Any]]) -> bool:
    """Detect the upstream ``report_generator.py`` prompt structure."""
    for m in messages:
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str) and ("## 本周市场数据" in c or "## 数据锚点清单" in c or "## 本周重要新闻" in c):
            return True
    return False


def compute_output_reserve(context_limit: int, requested_max_tokens: int | None = None) -> int:
    """Compute minimum output tokens to keep available when shrinking an overflowing prompt."""
    if context_limit <= 2048:
        reserve = max(MIN_OUTPUT_TOKENS, context_limit // 4)
    elif context_limit <= 6144:
        reserve = min(1536, max(512, int(context_limit * 0.25)))
    elif context_limit <= 10240:
        reserve = min(2400, max(1600, int(context_limit * 0.28)))
    elif context_limit <= 20480:
        reserve = min(5120, max(2560, int(context_limit * 0.32)))
    else:
        reserve = min(8192, max(4096, int(context_limit * 0.22)))
    if requested_max_tokens is not None and requested_max_tokens > 0:
        reserve = min(reserve, requested_max_tokens)
    return max(MIN_OUTPUT_TOKENS, reserve)


def compute_prompt_budget(
    before_chars: int,
    info: ContextOverflowInfo,
    requested_max_tokens: int | None = None,
    *,
    tighten_factor: float = 1.0,
) -> tuple[int, int | None, int | None]:
    """Return ``(target_prompt_chars, clamped_max_tokens, target_prompt_tokens)``.

    When the server reports that the prompt itself already fits and only ``max_tokens`` overflowed,
    returns ``target_prompt_chars == before_chars`` so zero prompt text is removed.
    """
    ctx = info.context_limit
    if ctx is None or ctx <= 0:
        # Unknown numeric limit: shrink proportionally and cap max_tokens conservatively.
        target_chars = max(512, int(before_chars * 0.55 * tighten_factor))
        clamped_max = min(requested_max_tokens, 4096) if requested_max_tokens else None
        return target_chars, clamped_max, None

    safety = max(128, min(1024, int(ctx * 0.06)))
    reserve = compute_output_reserve(ctx, requested_max_tokens)
    avail_prompt_tok = ctx - reserve - safety
    pt = info.effective_prompt_tokens

    # If the prompt alone fits with full output reserve and max_tokens caused the overflow, only clamp max_tokens.
    if pt is not None and info.completion_tokens is not None and pt <= avail_prompt_tok:
        headroom = max(MIN_OUTPUT_TOKENS, ctx - pt - safety)
        if requested_max_tokens is None or headroom < requested_max_tokens:
            return before_chars, headroom, pt

    if avail_prompt_tok <= 0:
        return 0, MIN_OUTPUT_TOKENS, 0

    if pt is not None and pt > 0 and before_chars > 0:
        cpt = max(_MIN_CHARS_PER_TOKEN, min(_MAX_CHARS_PER_TOKEN, before_chars / pt))
    else:
        cpt = _DEFAULT_CHARS_PER_TOKEN

    target_tok = max(128, int(avail_prompt_tok * tighten_factor))
    target_chars = max(0, int(target_tok * cpt))
    # Cap max_tokens to the actual remaining headroom after reserving target_tok + safety.
    headroom = max(MIN_OUTPUT_TOKENS, ctx - target_tok - safety)
    clamped_max = min(requested_max_tokens, headroom) if requested_max_tokens else headroom
    return target_chars, max(MIN_OUTPUT_TOKENS, clamped_max), target_tok


def _find_section_span(
    text: str,
    heading_prefix: str,
    boundaries: tuple[str, ...],
) -> tuple[int, int] | None:
    """Locate ``(start_idx, end_idx)`` of a section starting with ``heading_prefix`` up to next known boundary."""
    lines = text.splitlines(keepends=True)
    offsets: list[int] = []
    pos = 0
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)

    start_line: int | None = None
    for i, ln in enumerate(lines):
        stripped = ln.lstrip()
        if stripped.startswith(heading_prefix):
            start_line = i
            break
    if start_line is None:
        return None

    end_line = len(lines)
    for j in range(start_line + 1, len(lines)):
        stripped = lines[j].lstrip()
        if any(stripped.startswith(b) for b in boundaries):
            end_line = j
            break

    start_idx = offsets[start_line]
    end_idx = offsets[end_line] if end_line < len(offsets) else len(text)
    return start_idx, end_idx


def _replace_section(
    text: str,
    heading_prefix: str,
    replacement: str,
    boundaries: tuple[str, ...],
) -> tuple[str, bool]:
    span = _find_section_span(text, heading_prefix, boundaries)
    if span is None:
        return text, False
    s, e = span
    old = text[s:e]
    rep = replacement
    if rep and not rep.endswith("\n") and old.endswith("\n"):
        rep += "\n"
    if len(rep) >= len(old) and rep.strip() == old.strip():
        return text, False
    return text[:s] + rep + text[e:], True


def _strip_news_appendix_urls(text: str) -> tuple[str, bool]:
    """Strip long ``http(s)://`` URLs inside ``#### 来源索引`` while keeping ``[art_xxx]`` and metadata."""
    span = _find_section_span(text, "#### 来源索引", _NEWS_APPENDIX_BOUNDARIES)
    if span is None:
        return text, False
    s, e = span
    block = text[s:e]
    new_block = re.sub(r"https?://\S+", "[链接略]", block)
    if len(new_block) >= len(block):
        return text, False
    return text[:s] + new_block + text[e:], True


def _compact_scorecard_section(text: str) -> tuple[str, bool]:
    """Keep scorecard totals and regime judgment; drop sensitivity/detail tables."""
    span = _find_section_span(text, "## 宏观体制评分卡", _DATA_PACK_BOUNDARIES)
    if span is None:
        return text, False
    s, e = span
    block = text[s:e]
    lines = block.splitlines()
    if not lines:
        return text, False
    kept: list[str] = [lines[0]]
    in_regime = False
    for ln in lines[1:]:
        st = ln.strip()
        if st.startswith("## 体制判断"):
            in_regime = True
            kept.append(ln)
            continue
        if st.startswith("## "):
            in_regime = False
            continue
        if in_regime and st:
            kept.append(ln)
        elif st.startswith("**增长总分") or st.startswith("**通胀总分"):
            kept.append(ln)
    new_block = "\n".join(kept) + "\n"
    if len(new_block) >= len(block) - 40:
        return text, False
    return text[:s] + new_block + text[e:], True


def _shrink_news_section(text: str, overshoot: int) -> tuple[str, bool, bool]:
    """Trim oldest lines inside ``## 本周重要新闻`` to reclaim ``overshoot`` chars.

    Returns ``(new_text, changed, dropped_entirely)``.
    """
    span = _find_section_span(text, "## 本周重要新闻", _REPORT_OUTER_BOUNDARIES)
    if span is None:
        return text, False, False
    s, e = span
    block = text[s:e]
    lines = block.splitlines(keepends=True)
    if len(lines) <= 2:
        return text, False, False
    header = lines[0]
    body_lines = lines[1:]
    body_len = sum(len(x) for x in body_lines)
    keep_budget = max(0, body_len - overshoot - 120)
    if keep_budget < 260:
        rep = header + "（因模型上下文窗口受限，本周新闻详情已省略）\n\n"
        if len(rep) < len(block):
            return text[:s] + rep + text[e:], True, True
        return text, False, False

    # Retain newest items from the tail (load_news_summary orders old -> new).
    kept_rev: list[str] = []
    acc = 0
    for ln in reversed(body_lines):
        if acc + len(ln) > keep_budget:
            break
        kept_rev.append(ln)
        acc += len(ln)
    kept_rev.reverse()
    note = "（因模型上下文窗口受限，仅保留最新部分新闻条目）\n"
    rep = header + note + "".join(kept_rev)
    if not rep.endswith("\n\n"):
        rep = rep.rstrip("\n") + "\n\n"
    if len(rep) >= len(block) - 40:
        return text, False, False
    return text[:s] + rep + text[e:], True, False


def _compact_data_pack_whitespace(text: str) -> tuple[str, bool]:
    """Tighten markdown table padding, separators, and explanatory blockquotes inside ``## 本周市场数据``."""
    span = _find_section_span(text, "## 本周市场数据", _REPORT_OUTER_BOUNDARIES)
    if span is None:
        return text, False
    s, e = span
    block = text[s:e]
    out_lines: list[str] = []
    for ln in block.splitlines():
        st = ln.strip()
        if not st:
            continue
        if st.startswith("> ") and "数据源" not in st and "Gate A" not in st:
            continue
        if st.startswith("|") and st.endswith("|"):
            cells = [c.strip() for c in st.split("|")[1:-1]]
            if all(c and set(c) <= {"-", ":"} for c in cells):
                out_lines.append("|" + "|".join("-" for _ in cells) + "|")
            else:
                out_lines.append("|" + "|".join(cells) + "|")
            continue
        out_lines.append(ln.rstrip())
    new_block = "\n".join(out_lines) + "\n\n"
    if len(new_block) >= len(block) - 40:
        return text, False
    return text[:s] + new_block + text[e:], True


def _head_tail_lines(text: str, max_chars: int, marker: str = _TRUNC_NOTE_GENERIC, head_ratio: float = 0.65) -> str:
    """Truncate ``text`` to ``<= max_chars`` snapping to newline boundaries (never splits numbers mid-line)."""
    if len(text) <= max_chars:
        return text
    if max_chars <= len(marker) + 40:
        return text[: max(0, max_chars)]
    budget = max_chars - len(marker)
    head_budget = int(budget * head_ratio)
    tail_budget = budget - head_budget
    lines = text.splitlines(keepends=True)

    head_parts: list[str] = []
    h_acc = 0
    for ln in lines:
        if h_acc + len(ln) > head_budget:
            break
        head_parts.append(ln)
        h_acc += len(ln)

    tail_parts: list[str] = []
    t_acc = 0
    for ln in reversed(lines[len(head_parts):]):
        if t_acc + len(ln) > tail_budget:
            break
        tail_parts.append(ln)
        t_acc += len(ln)
    tail_parts.reverse()

    if not head_parts and not tail_parts:
        return text[:head_budget] + marker + (text[-tail_budget:] if tail_budget > 0 else "")
    return "".join(head_parts).rstrip("\n") + marker + "".join(tail_parts).lstrip("\n")


def _trim_section_lines(text: str, heading_prefix: str, boundaries: tuple[str, ...], overshoot: int) -> tuple[str, bool]:
    """Keep the leading whole lines of a section, trimming tail lines to reclaim ``overshoot`` chars."""
    span = _find_section_span(text, heading_prefix, boundaries)
    if span is None:
        return text, False
    s, e = span
    block = text[s:e]
    lines = block.splitlines(keepends=True)
    if len(lines) <= 4:
        return text, False
    marker = "\n- ... [因模型上下文窗口受限，其余次要条目已省略]\n"
    keep_budget = max(len(lines[0]) + 160, len(block) - overshoot - len(marker) - 40)
    if keep_budget >= len(block) - len(marker):
        return text, False
    kept: list[str] = [lines[0]]
    acc = len(lines[0])
    for ln in lines[1:]:
        if acc + len(ln) > keep_budget:
            break
        kept.append(ln)
        acc += len(ln)
    new_block = "".join(kept).rstrip("\n") + marker
    if len(new_block) >= len(block) - 20:
        return text, False
    return text[:s] + new_block + text[e:], True


def _collapse_blank_lines(text: str) -> str:
    return re.sub(r"\n{3,}", "\n\n", text)


def _compact_weekly_report_user_prompt(
    user_text: str,
    target_user_chars: int,
) -> tuple[str, int, list[str]]:
    """Apply progressive Tier 1 -> 2 -> 3 compaction to a weekly report user prompt."""
    text = re.sub(r"\n*> \[上下文自适应提示\][^\n]*\n*", "\n", user_text).rstrip("\n") + "\n"
    tier = 0
    dropped: list[str] = []
    # Reserve space for the 1-line disclosure footer appended when any compaction happens.
    disclosure_reserve = 140
    eff_target = max(200, target_user_chars - disclosure_reserve)

    def _done() -> bool:
        return len(text) <= eff_target

    def _record(t_level: int, label: str) -> None:
        nonlocal tier
        tier = max(tier, t_level)
        if label not in dropped:
            dropped.append(label)

    # ── Tier 1: Near-lossless (deduplicate news & drop huge source redirect URLs) ──
    if not _done() and "## 本周重要新闻" in text:
        text, ch = _replace_section(text, "## 新闻摘要(", "", _DATA_PACK_BOUNDARIES)
        if not ch:
            text, ch = _replace_section(text, "## 新闻摘要", "", _DATA_PACK_BOUNDARIES)
        if ch:
            _record(1, "重复新闻摘要(data_pack)")

    if not _done():
        text, ch = _strip_news_appendix_urls(text)
        if ch:
            _record(1, "新闻来源索引长URL")

    if not _done():
        text, ch = _replace_section(text, "#### 来源索引", "", _NEWS_APPENDIX_BOUNDARIES)
        if ch:
            if "新闻来源索引长URL" in dropped:
                dropped.remove("新闻来源索引长URL")
            _record(1, "新闻来源索引附录")

    # ── Tier 2: Auxiliary research context ──
    if not _done():
        span = _find_section_span(text, "## 用户技术面观察", _REPORT_OUTER_BOUNDARIES)
        if span is not None:
            blk = text[span[0] : span[1]]
            if any(mk in blk for mk in ("[你填写]", "[你的判断]", "用户未提供技术面笔记")):
                text, ch = _replace_section(text, "## 用户技术面观察", "## 用户技术面观察\n无\n\n", _REPORT_OUTER_BOUNDARIES)
                if ch:
                    _record(2, "空白技术面模板")

    for heading, label in (
        ("## 跨资产相关性", "跨资产相关性"),
        ("## 对账与跨指标核验", "对账与跨指标核验"),
        ("## 上期报告摘要", "上期报告摘要"),
    ):
        if _done():
            break
        text, ch = _replace_section(text, heading, "", _DATA_PACK_BOUNDARIES)
        if ch:
            _record(2, label)

    if not _done():
        text, ch = _compact_scorecard_section(text)
        if ch:
            _record(2, "评分卡明细(保留总分与体制判断)")

    if not _done():
        text, ch, all_dropped = _shrink_news_section(text, len(text) - eff_target)
        if ch:
            _record(2, "本周重要新闻" if all_dropped else "本周重要新闻(精简)")

    if not _done():
        span = _find_section_span(text, "## 分析框架", _REPORT_OUTER_BOUNDARIES)
        if span is not None and (span[1] - span[0]) > 400:
            text, ch = _replace_section(text, "## 分析框架", "## 分析框架\n见系统提示词\n\n", _REPORT_OUTER_BOUNDARIES)
            if ch:
                _record(2, "分析框架")

    if not _done():
        text, ch = _replace_section(text, "## 用户技术面观察", "", _REPORT_OUTER_BOUNDARIES)
        if ch:
            _record(2, "用户技术面观察")

    # ── Tier 3: Tight budget (e.g. 8K context) — preserve anchors, source status & 4-economy summary ──
    if not _done():
        text, ch = _replace_section(text, "## 宏观体制评分卡", "", _DATA_PACK_BOUNDARIES)
        if ch:
            if "评分卡明细(保留总分与体制判断)" in dropped:
                dropped.remove("评分卡明细(保留总分与体制判断)")
            _record(3, "宏观体制评分卡")

    if not _done():
        text, ch = _replace_section(text, "## 本周重要新闻", "## 本周重要新闻\n（已省略以适配上下文）\n\n", _REPORT_OUTER_BOUNDARIES)
        if ch:
            if "本周重要新闻(精简)" in dropped:
                dropped.remove("本周重要新闻(精简)")
            _record(3, "本周重要新闻")

    if not _done():
        text, ch = _replace_section(text, "## 联邦基金期货", "", _DATA_PACK_BOUNDARIES)
        if ch:
            _record(3, "联邦基金期货明细")

    if not _done():
        text, ch = _compact_data_pack_whitespace(text)
        if ch:
            _record(3, "数据包排版空白与注释行")

    if not _done():
        text, ch = _replace_section(text, "## 输出要求", _COMPACT_OUTPUT_REQUIREMENTS, _REPORT_OUTER_BOUNDARIES)
        if ch:
            _record(3, "输出要求模板精简")

    has_anchors = "## 数据锚点清单" in text
    if has_anchors:
        # Anchors already carry the exact Gate B numbers; drop overlapping tables only if still over budget.
        for heading, label in (
            ("## 宏观指标", "宏观指标详表(锚点已保留)"),
            ("## 汇率与商品", "汇率与商品详表(锚点已保留)"),
            ("## 利率与信用", "利率与信用详表(锚点已保留)"),
            ("## 中国市场", "中国市场详表(锚点已保留)"),
            ("## 全球市场", "全球市场详表(锚点已保留)"),
        ):
            if _done():
                break
            text, ch = _replace_section(text, heading, "", _DATA_PACK_BOUNDARIES)
            if ch:
                _record(3, label)

    if not _done() and has_anchors:
        text, ch = _trim_section_lines(text, "## 数据锚点清单", _DATA_PACK_BOUNDARIES, len(text) - eff_target)
        if ch:
            _record(3, "次要数据锚点")

    text = _collapse_blank_lines(text)

    if not _done():
        text = _head_tail_lines(text, eff_target, head_ratio=0.72)
        _record(3, "剩余长文本行级裁剪")

    if dropped:
        summary = "、".join(dropped[:6]) + (f"等{len(dropped)}项" if len(dropped) > 6 else "")
        footer = f"\n\n> [上下文自适应提示] 模型窗口受限，已在内存中省略: {summary}。请仅基于保留数据作答，勿凭记忆补全被省略内容；现值在前、前值括号注明，A股成交额标注沪深两市/沪市/深市，全文约5000字以内。\n"
        text = text.rstrip("\n") + footer
    return text, tier, dropped


def compact_messages_to_budget(
    messages: list[dict[str, Any]],
    target_chars: int,
) -> CompactionResult:
    """Return a deep-copied ``messages`` list compacted to fit ``<= target_chars``."""
    before_chars = count_messages_chars(messages)
    cloned = copy.deepcopy(messages)
    if before_chars <= target_chars or not cloned:
        return CompactionResult(messages=cloned, changed=False, tier=0, before_chars=before_chars, after_chars=before_chars)

    # Weekly report prompt: section-aware tiered compaction on the largest user message.
    if is_weekly_report_prompt(cloned):
        user_indices = [i for i, m in enumerate(cloned) if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str)]
        if user_indices:
            target_idx = max(user_indices, key=lambda i: len(cloned[i]["content"]))
            other_chars = before_chars - len(cloned[target_idx]["content"])
            user_budget = target_chars - other_chars
            tier = 0
            dropped: list[str] = []
            if user_budget < 600:
                # System prompt alone dominates the tiny window; trim system prompt lines first.
                sys_cap = max(250, int(target_chars * 0.25))
                for m in cloned:
                    if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str) and len(m["content"]) > sys_cap:
                        m["content"] = _head_tail_lines(m["content"], sys_cap, head_ratio=0.8)
                        tier = 3
                        dropped.append("系统提示词精简")
                other_chars = count_messages_chars(cloned) - len(cloned[target_idx]["content"])
                user_budget = max(250, target_chars - other_chars)

            new_user, u_tier, u_dropped = _compact_weekly_report_user_prompt(cloned[target_idx]["content"], user_budget)
            cloned[target_idx]["content"] = new_user
            tier = max(tier, u_tier)
            for lbl in u_dropped:
                if lbl not in dropped:
                    dropped.append(lbl)
            after_chars = count_messages_chars(cloned)
            return CompactionResult(
                messages=cloned,
                changed=after_chars < before_chars,
                tier=tier,
                dropped_labels=dropped,
                before_chars=before_chars,
                after_chars=after_chars,
            )

    # Generic prompt (e.g. AI streaming interpretation, daily report, chat):
    tier = 0
    dropped = []
    # Tier 1: collapse excess whitespace
    for m in cloned:
        if isinstance(m, dict) and isinstance(m.get("content"), str):
            collapsed = _collapse_blank_lines(m["content"])
            if len(collapsed) < len(m["content"]):
                m["content"] = collapsed
                tier = max(tier, 1)
    if count_messages_chars(cloned) <= target_chars:
        if tier == 1:
            dropped.append("多余空行")
        after_chars = count_messages_chars(cloned)
        return CompactionResult(cloned, after_chars < before_chars, tier, dropped, before_chars, after_chars)

    # Tier 2: drop oldest non-system history turns while keeping the latest user message
    while count_messages_chars(cloned) > target_chars:
        removable = [
            i for i, m in enumerate(cloned[:-1])
            if isinstance(m, dict) and m.get("role") in ("user", "assistant")
        ]
        if not removable:
            break
        cloned.pop(removable[0])
        tier = max(tier, 2)
        if "较早对话历史" not in dropped:
            dropped.append("较早对话历史")

    # Tier 3: line-boundary head+tail on the longest remaining user message
    if count_messages_chars(cloned) > target_chars:
        user_indices = [i for i, m in enumerate(cloned) if isinstance(m, dict) and m.get("role") == "user" and isinstance(m.get("content"), str)]
        if user_indices:
            idx = max(user_indices, key=lambda i: len(cloned[i]["content"]))
            cur_total = count_messages_chars(cloned)
            other = cur_total - len(cloned[idx]["content"])
            if target_chars - other < 200:
                sys_cap = max(160, int(target_chars * 0.3))
                for m in cloned:
                    if isinstance(m, dict) and m.get("role") == "system" and isinstance(m.get("content"), str) and len(m["content"]) > sys_cap:
                        m["content"] = _head_tail_lines(m["content"], sys_cap, head_ratio=0.8)
                        if "系统提示词精简" not in dropped:
                            dropped.append("系统提示词精简")
                other = count_messages_chars(cloned) - len(cloned[idx]["content"])
            u_budget = max(120, target_chars - other)
            cloned[idx]["content"] = _head_tail_lines(cloned[idx]["content"], u_budget)
            tier = 3
            dropped.append("输入正文中间段落")

    after_chars = count_messages_chars(cloned)
    return CompactionResult(cloned, after_chars < before_chars, tier, dropped, before_chars, after_chars)


def format_unrecoverable_message(
    info: ContextOverflowInfo,
    *,
    last_chars: int,
    dropped_labels: list[str],
    report_mode: bool,
) -> str:
    """Build a concise, actionable Chinese error message for unrecoverable context overflow."""
    ctx_s = f"{info.context_limit} tokens" if info.context_limit else "未知上限"
    req_s = f"{info.effective_prompt_tokens or info.requested_tokens} tokens" if (info.effective_prompt_tokens or info.requested_tokens) else f"约 {last_chars} 字符"
    rec = "16384–65536" if report_mode else "8192–32768"
    trimmed = f"（已尝试省略: {'、'.join(dropped_labels[:6])}，仍剩 {last_chars} 字符）" if dropped_labels else ""
    return (
        f"模型上下文窗口不足（当前可用 {ctx_s}，请求需要 {req_s}）{trimmed}。"
        f"请在本地推理引擎（LM Studio / Ollama / llama-server）中将 Context Length 至少调至 {rec}，"
        f"或在设置页切换更大上下文的云端模型后重试。"
    )


def strip_unsupported_from_kwargs(kwargs: dict[str, Any], bad_params: set[str]) -> list[str]:
    """Remove rejected optional parameters from an OpenAI SDK ``kwargs`` dict (mutates ``kwargs``)."""
    removed: list[str] = []
    extra = kwargs.get("extra_body")
    if isinstance(extra, dict):
        new_extra = dict(extra)
        extra_changed = False
        for ep in ("reasoning_effort", "chat_template_kwargs"):
            if ep in bad_params and ep in new_extra:
                new_extra.pop(ep, None)
                removed.append(f"extra_body.{ep}")
                extra_changed = True
        if extra_changed:
            if new_extra:
                kwargs["extra_body"] = new_extra
            else:
                kwargs.pop("extra_body", None)
    for p in ("reasoning_effort", "chat_template_kwargs", "stream_options", "max_tokens", "temperature"):
        if p in bad_params and p in kwargs:
            kwargs.pop(p, None)
            removed.append(p)
    return removed


_LOCAL_PROVIDERS: frozenset[str] = frozenset({"lmstudio", "ollama", "vllm", "local_openai"})
_VALID_REASONING_EFFORTS: frozenset[str] = frozenset(
    {"off", "none", "minimal", "low", "medium", "high", "xhigh", "on"}
)
_KNOWN_EFFORT_TOKENS: frozenset[str] = _VALID_REASONING_EFFORTS | {"default"}
_OPENAI_WIRE_EFFORT_MAP: dict[str, str] = {"off": "none", "on": "medium"}
_DISABLE_REASONING_WIRE: str = "none"
_EFFORT_FALLBACK_ORDER: dict[str, tuple[str, ...]] = {
    "none": ("none", "off"),
    "off": ("none", "off"),
    "minimal": ("minimal", "low", "none", "default"),
    "low": ("low", "minimal", "none", "default"),
    "medium": ("medium", "high", "low", "on", "default"),
    "high": ("high", "medium", "xhigh", "on", "default"),
    "xhigh": ("xhigh", "high", "medium", "on", "default"),
    "on": ("medium", "high", "low", "on", "default"),
    "default": ("default", "medium", "low"),
}
_EFFORT_STRICT_SYNONYMS: dict[str, tuple[str, ...]] = {
    "off": ("none",),
    "none": ("off",),
    "on": ("medium",),
}
_RE_SUPPORTED_EFFORTS = re.compile(
    r"(?:supported|allowed|valid)\s+(?:values?|settings?|options?)\s*(?:are)?\s*[:\-]?\s*([^\n.;}\]]+)"
    r"|(?:must\s+be\s+one\s+of|expected\s+one\s+of|input\s+should\s+be)\s*[:\-]?\s*([^\n.;}\]]+)",
    re.IGNORECASE,
)
_VALUE_REJECTION_MARKERS: tuple[str, ...] = (
    "invalid_value",
    "invalid value",
    "invalid 'reasoning_effort'",
    'invalid "reasoning_effort"',
    "invalid reasoning_effort",
    "must be one of",
    "expected one of",
    "input should be",
    "enum",
)
_REASONING_EXHAUSTED_KEYS: set[tuple[str, str]] = set()
_REASONING_TEMPLATE_DISABLE_KEYS: set[tuple[str, str]] = set()
_TIGHT_LOCAL_MAX_TOKENS: int = 5120


def reset_reasoning_guard_state() -> None:
    """Clear in-process reasoning-exhaustion markers and local context-probe cache (intended for tests)."""
    _REASONING_EXHAUSTED_KEYS.clear()
    _REASONING_TEMPLATE_DISABLE_KEYS.clear()
    try:
        from ia_desktop.llm.local_probe import reset_local_probe_cache

        reset_local_probe_cache()
    except Exception:
        pass


def to_openai_wire_reasoning_effort(raw: str) -> str:
    """Map legacy/UI binary tokens (``off``/``on``) to canonical OpenAI ``/chat/completions`` values (``none``/``medium``).

    LM Studio 0.4.x, Ollama ``/v1``, OpenAI, llama-server, and Gemini reject literal ``off``/``on`` on
    ``/v1/chat/completions`` with HTTP 400 (``Supported values: none, minimal, low, medium, high, xhigh``)
    even when internal warnings mention ``on``/``off``.
    """
    val = str(raw or "").strip().lower()
    if not val:
        return ""
    return _OPENAI_WIRE_EFFORT_MAP.get(val, val)


def parse_supported_reasoning_efforts(error_text: str) -> list[str]:
    """Extract ordered, deduplicated ``reasoning_effort`` tokens advertised in a 400/422 error message."""
    out: list[str] = []
    seen: set[str] = set()
    for match in _RE_SUPPORTED_EFFORTS.finditer(str(error_text or "")):
        chunk = match.group(1) or match.group(2) or ""
        for tok in re.findall(r"[a-z]+", chunk.lower()):
            if tok in _KNOWN_EFFORT_TOKENS and tok not in seen:
                seen.add(tok)
                out.append(tok)
    return out


def next_reasoning_effort_fallback(
    current: str,
    error_text: str,
    tried: set[str] | frozenset[str] = frozenset(),
) -> str | None:
    """Return an alternate ``reasoning_effort`` wire value on an invalid-value rejection, or ``None`` to strip.

    Returns ``None`` immediately when the server rejects the ``reasoning_effort`` parameter itself (e.g.
    ``Unsupported parameter: reasoning_effort``) rather than its value, and never escalates a disable
    request (``none``/``off``) into an enabled reasoning level.
    """
    cur = str(current or "").strip().lower()
    if not cur:
        return None
    blocked = {str(t).strip().lower() for t in tried} | {cur}
    supported = parse_supported_reasoning_efforts(error_text)
    if supported:
        sup_set = set(supported)
        for cand in _EFFORT_FALLBACK_ORDER.get(cur, ()):
            if cand in sup_set and cand not in blocked:
                return cand
        return None
    low = str(error_text or "").lower()
    if any(mk in low for mk in _VALUE_REJECTION_MARKERS):
        for cand in _EFFORT_STRICT_SYNONYMS.get(cur, ()):
            if cand not in blocked:
                return cand
    return None


def _short_err_snippet(error_text: str, limit: int = 160) -> str:
    flat = " ".join(str(error_text or "").split())
    return flat[:limit] + ("..." if len(flat) > limit else "")


def _configured_reasoning_effort() -> str:
    raw = str(os.environ.get("MODEL_REASONING_EFFORT") or "").strip().lower()
    if raw in ("", "auto", "default"):
        return ""
    return raw if raw in _VALID_REASONING_EFFORTS else ""


def _resolve_call_base_url(call_args: tuple[Any, ...]) -> str:
    if call_args:
        client = getattr(call_args[0], "_client", None)
        bu = getattr(client, "base_url", None)
        if bu:
            return str(bu).strip()
    return str(os.environ.get("MODEL_BASE_URL") or "").strip()


def _is_local_openai_target(base_url: str) -> bool:
    prov = str(os.environ.get("MODEL_PROVIDER") or "").strip().lower()
    if prov in _LOCAL_PROVIDERS:
        return True
    if not base_url:
        return False
    try:
        from ia_desktop.net.proxy import is_local_url

        return bool(is_local_url(base_url))
    except Exception:
        return False


def _get_reasoning_effort(kwargs: dict[str, Any]) -> str:
    extra = kwargs.get("extra_body")
    if isinstance(extra, dict) and extra.get("reasoning_effort"):
        return str(extra["reasoning_effort"]).strip().lower()
    if kwargs.get("reasoning_effort"):
        return str(kwargs["reasoning_effort"]).strip().lower()
    return ""


def _set_reasoning_effort(kwargs: dict[str, Any], value: str) -> bool:
    """Set ``reasoning_effort`` in ``extra_body`` (or top-level if already present); return True if changed."""
    cur = _get_reasoning_effort(kwargs)
    if cur == value:
        return False
    if "reasoning_effort" in kwargs and not (isinstance(kwargs.get("extra_body"), dict) and "reasoning_effort" in kwargs["extra_body"]):
        kwargs["reasoning_effort"] = value
        return True
    extra = dict(kwargs["extra_body"]) if isinstance(kwargs.get("extra_body"), dict) else {}
    extra["reasoning_effort"] = value
    kwargs["extra_body"] = extra
    return True


def _event_output_flags(ev: Any) -> tuple[bool, bool, str | None]:
    """Return ``(has_nonempty_content, has_reasoning, finish_reason)`` for a dict or SDK chunk."""
    choices = ev.get("choices") if isinstance(ev, dict) else getattr(ev, "choices", None)
    if not choices or not isinstance(choices, (list, tuple)):
        return False, False, None
    c0 = choices[0]
    if isinstance(c0, dict):
        finish = str(c0["finish_reason"]) if c0.get("finish_reason") else None
        delta = c0.get("delta") or c0.get("message") or {}
        if not isinstance(delta, dict):
            return False, False, finish
        content = delta.get("content")
        reasoning = delta.get("reasoning_content") or delta.get("reasoning")
        return bool(content and str(content).strip()), bool(reasoning), finish
    raw_finish = getattr(c0, "finish_reason", None)
    finish = str(raw_finish) if raw_finish else None
    delta = getattr(c0, "delta", None) or getattr(c0, "message", None)
    if delta is None:
        return False, False, finish
    content = getattr(delta, "content", None)
    reasoning = getattr(delta, "reasoning_content", None) or getattr(delta, "reasoning", None)
    if not reasoning:
        extra = getattr(delta, "model_extra", None)
        if isinstance(extra, dict):
            reasoning = extra.get("reasoning_content") or extra.get("reasoning")
    return bool(content and str(content).strip()), bool(reasoning), finish


def _event_content_text(ev: Any) -> str:
    """Extract raw string ``delta.content`` from a dict or OpenAI SDK streaming chunk."""
    choices = ev.get("choices") if isinstance(ev, dict) else getattr(ev, "choices", None)
    if not choices or not isinstance(choices, (list, tuple)):
        return ""
    c0 = choices[0]
    if isinstance(c0, dict):
        delta = c0.get("delta") or c0.get("message") or {}
        val = delta.get("content") if isinstance(delta, dict) else None
        return str(val) if isinstance(val, str) else ""
    delta = getattr(c0, "delta", None) or getattr(c0, "message", None)
    val = getattr(delta, "content", None) if delta is not None else None
    return str(val) if isinstance(val, str) else ""


_SECTION_7_HEADING_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?(?:七|7)[、.\s）)]\s*[^\n]*(?:数据|来源|说明)",
    re.M,
)
_ABRUPT_TAIL_RE = re.compile(
    r"(?:[,，、:：；;+\-*/=<>（(\[「『“]|[A-Za-z\u4e00-\u9fff][0-9]+(?:\.[0-9]*)?)$"
)


def _needs_weekly_report_continuation(content_so_far: str) -> bool:
    """Return True when a ``finish_reason=='length'`` weekly report output is missing Section 七 or cut mid-line."""
    txt = (content_so_far or "").strip()
    if not txt:
        return False
    if not _SECTION_7_HEADING_RE.search(txt):
        return True
    non_empty = [ln.strip() for ln in txt.splitlines() if ln.strip() and ln.strip() != "---"]
    if not non_empty:
        return True
    last_ln = non_empty[-1]
    return last_ln.startswith("#") or bool(_ABRUPT_TAIL_RE.search(last_ln))


class _PrefetchedStream:
    """Replay already-peeked leading SSE events, detect reasoning-only exhaustion, and seamlessly continue length-truncated streams."""

    def __init__(
        self,
        buffered: list[Any],
        remainder: Any,
        raw: Any,
        *,
        on_reasoning_exhausted: Callable[[str | None], None] | None = None,
        on_length_continue: Callable[[str], Any] | None = None,
        max_continuations: int = 1,
    ) -> None:
        self._buffered = buffered
        self._idx = 0
        self._iter = remainder
        self._raw = raw
        self._on_reasoning_exhausted = on_reasoning_exhausted
        self._on_length_continue = on_length_continue
        self._max_continuations = max(0, int(max_continuations))
        self._continuations_used = 0
        self._content_parts: list[str] = []
        self._saw_content = False
        self._saw_reasoning = False
        self._finish_reason: str | None = None
        self._reported = False
        for ev in buffered:
            self._observe(ev)

    def _observe(self, ev: Any) -> None:
        has_content, has_reasoning, finish = _event_output_flags(ev)
        piece = _event_content_text(ev)
        if piece:
            self._content_parts.append(piece)
        if has_content:
            self._saw_content = True
        if has_reasoning:
            self._saw_reasoning = True
        if finish:
            self._finish_reason = finish

    def _finalize(self) -> None:
        if self._reported:
            return
        self._reported = True
        if (
            self._on_reasoning_exhausted is not None
            and self._saw_reasoning
            and not self._saw_content
            and self._finish_reason not in ("content_filter", "tool_calls")
        ):
            try:
                self._on_reasoning_exhausted(self._finish_reason)
            except Exception:
                pass

    def __iter__(self) -> "_PrefetchedStream":
        return self

    def __next__(self) -> Any:
        if self._idx < len(self._buffered):
            item = self._buffered[self._idx]
            self._idx += 1
            return item
        try:
            item = next(self._iter)
        except StopIteration:
            if (
                self._finish_reason == "length"
                and self._saw_content
                and self._on_length_continue is not None
                and self._continuations_used < self._max_continuations
            ):
                self._continuations_used += 1
                next_raw = None
                try:
                    next_raw = self._on_length_continue("".join(self._content_parts))
                except Exception:
                    next_raw = None
                if next_raw is not None:
                    self._finish_reason = None
                    _close_quietly(self._raw)
                    self._raw = next_raw
                    self._iter = iter(next_raw)
                    return self.__next__()
            self._finalize()
            raise
        self._observe(item)
        return item

    def close(self) -> None:
        close_fn = getattr(self._raw, "close", None)
        if callable(close_fn):
            close_fn()

    def __enter__(self) -> "_PrefetchedStream":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.close()
        return False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._raw, name)


def _close_quietly(obj: Any) -> None:
    try:
        close_fn = getattr(obj, "close", None)
        if callable(close_fn):
            close_fn()
    except Exception:
        pass


def _event_error_message(ev: Any) -> str | None:
    err = ev.get("error") if isinstance(ev, dict) else getattr(ev, "error", None)
    if not err:
        return None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("detail") or err.get("msg")
        if msg:
            return str(msg)
    return str(err)


def _event_has_output(ev: Any) -> bool:
    has_content, has_reasoning, finish = _event_output_flags(ev)
    return has_content or has_reasoning or bool(finish)


def _prime_stream(
    res: Any,
    max_peek: int = 6,
    *,
    on_reasoning_exhausted: Callable[[str | None], None] | None = None,
    on_length_continue: Callable[[str], Any] | None = None,
) -> Any:
    """Peek leading SSE frames so HTTP 200 SSE-embedded ``APIError`` triggers retry before returning."""
    it = iter(res)
    buffered: list[Any] = []
    try:
        while len(buffered) < max_peek:
            try:
                ev = next(it)
            except StopIteration:
                _close_quietly(res)
                return _PrefetchedStream(
                    buffered,
                    iter(()),
                    res,
                    on_reasoning_exhausted=on_reasoning_exhausted,
                    on_length_continue=on_length_continue,
                )
            err_msg = _event_error_message(ev)
            if err_msg:
                raise RuntimeError(err_msg)
            buffered.append(ev)
            if _event_has_output(ev):
                break
        return _PrefetchedStream(
            buffered,
            it,
            res,
            on_reasoning_exhausted=on_reasoning_exhausted,
            on_length_continue=on_length_continue,
        )
    except BaseException:
        _close_quietly(res)
        raise


def run_openai_create_with_guard(
    call_fn: Callable[..., Any],
    call_args: tuple[Any, ...],
    call_kwargs: dict[str, Any],
    *,
    max_retries: int = 3,
    log_fn: Callable[[str], None] = safe_log,
    allow_fast_fail_exit: bool = True,
) -> Any:
    """Execute ``Completions.create`` with adaptive parameter clamping and tiered prompt compaction."""
    kwargs = dict(call_kwargs)
    if "messages" in kwargs and isinstance(kwargs["messages"], list):
        kwargs["messages"] = copy.deepcopy(kwargs["messages"])
    if isinstance(kwargs.get("extra_body"), dict):
        kwargs["extra_body"] = dict(kwargs["extra_body"])

    base_url = _resolve_call_base_url(call_args)
    is_local = _is_local_openai_target(base_url)
    model_key = (base_url.rstrip("/").lower(), str(kwargs.get("model") or "").strip())
    configured_effort = _configured_reasoning_effort()
    if configured_effort:
        wire_effort = to_openai_wire_reasoning_effort(configured_effort)
        prev_eff = _get_reasoning_effort(kwargs)
        if _set_reasoning_effort(kwargs, wire_effort):
            norm_note = f" (由 {configured_effort} 规范化为 OpenAI 接口值)" if wire_effort != configured_effort else ""
            log_fn(f"  ℹ️ [llm-context-guard] 已按设置将 reasoning_effort 设为 {wire_effort}{norm_note}" + (f" (原 {prev_eff})" if prev_eff else ""))
    elif is_local and _get_reasoning_effort(kwargs) == "low":
        # Local GGUF engines (e.g. LM Studio with Qwen/Hermes) reject 'low' internally and silently
        # fall back to full thinking ('on'), burning 6,000+ tokens across 16K/32K/64K windows and
        # truncating content mid-sentence. Always default local 'auto' mode to 'none'.
        if _set_reasoning_effort(kwargs, _DISABLE_REASONING_WIRE):
            log_fn(
                f"  ℹ️ [llm-context-guard] 本地推理端点自动将默认 reasoning_effort 从 low 切换为 {_DISABLE_REASONING_WIRE}，"
                "将输出预算全部留给报告正文（如需开启思考可在设置页显式选择低/中/高）"
            )
    elif model_key in _REASONING_EXHAUSTED_KEYS and _get_reasoning_effort(kwargs) not in ("off", "none", "on"):
        if _set_reasoning_effort(kwargs, _DISABLE_REASONING_WIRE):
            log_fn(f"  ℹ️ [llm-context-guard] 上次调用思考链耗尽正文预算，本次自动切换 reasoning_effort={_DISABLE_REASONING_WIRE}")

    if is_local and model_key in _REASONING_TEMPLATE_DISABLE_KEYS and configured_effort not in ("on", "medium", "high", "xhigh"):
        extra = dict(kwargs["extra_body"]) if isinstance(kwargs.get("extra_body"), dict) else {}
        if "chat_template_kwargs" not in extra:
            extra["chat_template_kwargs"] = {"enable_thinking": False}
            kwargs["extra_body"] = extra
            log_fn("  ℹ️ [llm-context-guard] 上次禁用 reasoning_effort 后仍耗尽思考预算，本次附加 chat_template_kwargs.enable_thinking=false")

    from ia_desktop.llm.local_probe import (
        build_stage1_outline_messages,
        extract_completion_text,
        extract_core_anchor_digest,
        probe_local_context_length,
    )

    orig_messages_for_weekly: list[dict[str, Any]] | None = None
    core_anchor_digest = ""
    if isinstance(kwargs.get("messages"), list) and is_weekly_report_prompt(kwargs["messages"]):
        orig_messages_for_weekly = copy.deepcopy(kwargs["messages"])
        core_anchor_digest = extract_core_anchor_digest(orig_messages_for_weekly)

    dropped_all: list[str] = []
    compact_attempt = 0
    reasoning_stripped = False
    template_kwargs_stripped = False
    stage1_done = False
    stage1_block = ""
    known_ctx: int | None = None
    tried_efforts: set[str] = set()
    last_exc: Exception | None = None

    def _build_weekly_small_window_suffix() -> str:
        nonlocal stage1_done, stage1_block
        if orig_messages_for_weekly is None:
            return ""
        two_stage_on = os.environ.get("IA_SMALL_WINDOW_TWO_STAGE", "").strip() == "1"
        if two_stage_on and not stage1_done:
            stage1_done = True
            try:
                s1_msgs = build_stage1_outline_messages(orig_messages_for_weekly, core_anchor_digest)
                s1_kw: dict[str, Any] = {
                    "model": kwargs.get("model"),
                    "messages": s1_msgs,
                    "max_tokens": 1400,
                    "temperature": 0.1,
                    "stream": False,
                }
                if not reasoning_stripped:
                    s1_kw["extra_body"] = {"reasoning_effort": _DISABLE_REASONING_WIRE}
                log_fn("  🧠 [two-stage] 已启用小窗口双阶段精炼生成：正在执行第 1/2 步（提取四经济体与核心锚点提纲）...")
                s1_res = call_fn(*call_args, **s1_kw)
                outline = extract_completion_text(s1_res)[:2200]
                if len(outline) >= 80:
                    stage1_block = "\n\n## 第一阶段核验提纲（四经济体与核心锚点预提炼，请据此展开七节完整报告）\n" + outline + "\n"
                    log_fn(f"  ✅ [two-stage] 第 1/2 步提纲提取完成 ({len(outline)} 字符)，开始第 2/2 步七节周报统稿...")
            except Exception as s1_exc:
                log_fn(f"  ℹ️ [two-stage] 第 1 步提纲提取跳过 ({type(s1_exc).__name__})，回退单阶段核心锚点速查模式")
        return stage1_block + core_anchor_digest

    def _append_suffix_to_last_user(msgs: list[dict[str, Any]], suffix: str) -> list[dict[str, Any]]:
        if not suffix:
            return msgs
        out = [dict(m) for m in msgs]
        for idx in range(len(out) - 1, -1, -1):
            if out[idx].get("role") == "user" and isinstance(out[idx].get("content"), str):
                if "## 核心必核锚点速查" not in out[idx]["content"]:
                    out[idx]["content"] = out[idx]["content"].rstrip("\n") + suffix
                break
        return out

    # Proactive local context-window probe (LM Studio / llama-server / Ollama): adapt BEFORE request #1
    if is_local and isinstance(kwargs.get("messages"), list):
        probed_ctx = probe_local_context_length(base_url, str(kwargs.get("model") or ""))
        if probed_ctx is not None:
            known_ctx = probed_ctx
            init_msgs = kwargs["messages"]
            init_chars = count_messages_chars(init_msgs)
            est_prompt_tok = max(1, int(init_chars / 1.55))
            init_max = kwargs.get("max_tokens") if isinstance(kwargs.get("max_tokens"), int) else None
            min_needed = MIN_REPORT_CONTEXT_TOKENS if orig_messages_for_weekly is not None else MIN_GENERIC_CONTEXT_TOKENS
            if probed_ctx >= min_needed and (
                (init_max is not None and est_prompt_tok + init_max > probed_ctx)
                or est_prompt_tok > int(probed_ctx * 0.82)
            ):
                p_info = ContextOverflowInfo(
                    context_limit=probed_ctx,
                    prompt_tokens=est_prompt_tok,
                    requested_tokens=est_prompt_tok + (init_max or 0),
                    raw_message="proactive_local_probe",
                )
                p_target_chars, p_clamped_max, _ = compute_prompt_budget(init_chars, p_info, init_max)
                if p_clamped_max is not None and (init_max is None or p_clamped_max < init_max):
                    kwargs["max_tokens"] = p_clamped_max
                if not configured_effort and _get_reasoning_effort(kwargs) == "low":
                    _set_reasoning_effort(kwargs, _DISABLE_REASONING_WIRE)
                if p_target_chars < init_chars:
                    suffix0 = _build_weekly_small_window_suffix() if probed_ctx <= 24576 else ""
                    body_budget0 = max(1600, p_target_chars - len(suffix0))
                    p_comp = compact_messages_to_budget(init_msgs, body_budget0)
                    if p_comp.changed:
                        kwargs["messages"] = _append_suffix_to_last_user(p_comp.messages, suffix0)
                        for lbl in p_comp.dropped_labels:
                            if lbl not in dropped_all:
                                dropped_all.append(lbl)
                tip = "；建议在 LM Studio 将 Context Length 调至 32768+ 以零裁剪保留全部9项数据" if probed_ctx < 32768 else ""
                log_fn(
                    f"  🔎 [context-probe] 探测到本地模型实际已加载上下文窗口={probed_ctx} tokens，"
                    f"已在首次请求前一步到位适配预算 (max_tokens={kwargs.get('max_tokens')}{tip})"
                )

    def _continue_truncated_weekly_stream(content_so_far: str) -> Any | None:
        if orig_messages_for_weekly is None or not _needs_weekly_report_continuation(content_so_far):
            return None
        base_msgs = copy.deepcopy(kwargs["messages"]) if isinstance(kwargs.get("messages"), list) else []
        if not base_msgs:
            return None
        cont_instruction = (
            "上方周报因单次输出长度上限在末尾截断。请紧接截断处最后一个字符直接无缝续写剩余内容"
            "（严禁重复已输出文字，严禁添加任何开场白或说明），仅引用上方数据包与锚点中的精确数字，"
            "完整补齐剩余章节直至「### 七、数据与来源说明」收尾。"
        )
        cur_max_tok = kwargs.get("max_tokens") if isinstance(kwargs.get("max_tokens"), int) else 4096
        cont_max = min(max(1536, cur_max_tok), 6144)
        if known_ctx is not None and known_ctx >= MIN_REPORT_CONTEXT_TOKENS:
            cont_max = min(4096, max(1536, int(known_ctx * 0.22)))
            extra_tok = int((len(content_so_far) + len(cont_instruction)) / 1.45) + 384
            avail_base_tok = max(1200, known_ctx - extra_tok - cont_max)
            base_char_budget = int(avail_base_tok * 1.55)
            if count_messages_chars(base_msgs) > base_char_budget:
                c_res = compact_messages_to_budget(base_msgs, max(1600, base_char_budget - len(core_anchor_digest)))
                base_msgs = _append_suffix_to_last_user(c_res.messages, core_anchor_digest)
        cont_msgs = base_msgs + [
            {"role": "assistant", "content": content_so_far},
            {"role": "user", "content": cont_instruction},
        ]
        cont_kw = dict(kwargs)
        cont_kw["messages"] = cont_msgs
        cont_kw["max_tokens"] = cont_max
        if isinstance(cont_kw.get("extra_body"), dict):
            cont_kw["extra_body"] = dict(cont_kw["extra_body"])
        if not reasoning_stripped and configured_effort not in ("on", "medium", "high", "xhigh"):
            _set_reasoning_effort(cont_kw, _DISABLE_REASONING_WIRE)
        log_fn(
            f"  🔄 [llm-context-guard] 检测到周报输出触及 max_tokens 上限 (finish_reason=length，已生成 {len(content_so_far)} 字符，章节尚未完结)，"
            f"正在自动无缝续写剩余章节 (max_tokens={cont_max})..."
        )
        try:
            cont_res = call_fn(*call_args, **cont_kw)
            return _prime_stream(cont_res)
        except Exception as cont_exc:
            log_fn(f"  ⚠️ [llm-context-guard] 自动续写跳过 ({type(cont_exc).__name__})")
            return None

    def _mark_reasoning_exhausted(finish_reason: str | None) -> None:
        if configured_effort in ("on", "medium", "high", "xhigh"):
            return
        fr = finish_reason or "unknown"
        cur_eff = _get_reasoning_effort(kwargs)
        if not reasoning_stripped and cur_eff not in ("off", "none"):
            _REASONING_EXHAUSTED_KEYS.add(model_key)
            log_fn(
                f"  ⚠️ [llm-context-guard] 检测到思考链耗尽全部输出预算（正文为空，finish_reason={fr}），"
                f"后续重试将自动切换 reasoning_effort={_DISABLE_REASONING_WIRE}（亦可在模型设置中手动设为关闭思考）"
            )
            return
        if is_local and model_key not in _REASONING_TEMPLATE_DISABLE_KEYS and not template_kwargs_stripped:
            _REASONING_TEMPLATE_DISABLE_KEYS.add(model_key)
            log_fn(
                f"  ⚠️ [llm-context-guard] 关闭 reasoning_effort 后思考链仍耗尽输出预算（正文为空，finish_reason={fr}），"
                "下次重试将附加 chat_template_kwargs.enable_thinking=false（兼容 llama-server/vLLM）"
            )
            return
        log_fn(
            f"  ⚠️ [llm-context-guard] 已发送关闭思考参数仍耗尽全部输出预算（正文为空，finish_reason={fr}）。"
            "请在本地推理引擎（LM Studio / Ollama）右侧模型设置中手动关闭 Thinking/Reasoning 开关，"
            "或将 Context Length 调高至 32768–65536 后重试。"
        )

    for _attempt in range(max_retries + 6):
        from_stream = False
        try:
            res = call_fn(*call_args, **kwargs)
            if (
                kwargs.get("stream")
                and res is not None
                and not isinstance(res, (str, bytes, dict, list, tuple))
                and hasattr(res, "__iter__")
            ):
                from_stream = True
                return _prime_stream(
                    res,
                    on_reasoning_exhausted=_mark_reasoning_exhausted,
                    on_length_continue=_continue_truncated_weekly_stream if orig_messages_for_weekly is not None else None,
                )
            return res
        except Exception as exc:
            last_exc = exc
            status, err_text = extract_error_text_and_status(exc)
            overflow = parse_context_overflow(err_text, status, allow_ok_status=from_stream)
            if overflow is None:
                out_cap = parse_max_output_limit(err_text, status, allow_ok_status=from_stream)
                cur_max = kwargs.get("max_tokens")
                if out_cap is not None and isinstance(cur_max, int) and cur_max > out_cap:
                    kwargs["max_tokens"] = out_cap
                    log_fn(f"  [llm-context-guard] 检测到输出上限 {out_cap}，已自动收紧 max_tokens ({cur_max} → {out_cap}) 并重试")
                    continue
                bad_params = detect_unsupported_params(err_text, status, allow_ok_status=from_stream)
                if "reasoning_effort" in bad_params:
                    cur_eff = _get_reasoning_effort(kwargs)
                    if cur_eff:
                        tried_efforts.add(cur_eff)
                        alt_eff = next_reasoning_effort_fallback(cur_eff, err_text, tried_efforts)
                        if alt_eff and _set_reasoning_effort(kwargs, alt_eff):
                            tried_efforts.add(alt_eff)
                            bad_params = bad_params - {"reasoning_effort"}
                            log_fn(
                                f"  [llm-context-guard] 后端拒绝 reasoning_effort={cur_eff!r}，"
                                f"已自动切换为 {alt_eff!r} 并重试（{_short_err_snippet(err_text)}）"
                            )
                            if bad_params:
                                extra_rm = strip_unsupported_from_kwargs(kwargs, bad_params)
                                if extra_rm:
                                    log_fn(f"  [llm-context-guard] 同时剔除不支持参数 {', '.join(extra_rm)}")
                            continue
                removed = strip_unsupported_from_kwargs(kwargs, bad_params) if bad_params else []
                if removed:
                    if any("reasoning_effort" in r for r in removed):
                        reasoning_stripped = True
                    if any("chat_template_kwargs" in r for r in removed):
                        template_kwargs_stripped = True
                        _REASONING_TEMPLATE_DISABLE_KEYS.discard(model_key)
                    log_fn(f"  [llm-context-guard] 后端不支持参数 {', '.join(removed)}，已自动剔除并重试（{_short_err_snippet(err_text)}）")
                    continue
                raise

            if overflow.context_limit is not None:
                known_ctx = overflow.context_limit
            messages = kwargs.get("messages")
            if not isinstance(messages, list):
                raise
            report_mode = is_weekly_report_prompt(messages)
            min_ctx = MIN_REPORT_CONTEXT_TOKENS if report_mode else MIN_GENERIC_CONTEXT_TOKENS
            before_chars = count_messages_chars(messages)
            cur_max = kwargs.get("max_tokens") if isinstance(kwargs.get("max_tokens"), int) else None

            if (overflow.context_limit is not None and overflow.context_limit < min_ctx) or compact_attempt >= max_retries:
                diag = format_unrecoverable_message(
                    overflow, last_chars=before_chars, dropped_labels=dropped_all, report_mode=report_mode
                )
                log_fn(f"❌ [llm-context-guard] {diag}")
                if allow_fast_fail_exit and should_fast_fail_exit():
                    raise SystemExit(1) from exc
                raise UnrecoverableContextError(diag, info=overflow) from exc

            tighten = 0.90 ** compact_attempt
            target_chars, clamped_max, target_tok = compute_prompt_budget(
                before_chars, overflow, cur_max, tighten_factor=tighten
            )
            max_changed = False
            if clamped_max is not None and (cur_max is None or clamped_max < cur_max):
                kwargs["max_tokens"] = clamped_max
                max_changed = True

            eff_max = kwargs.get("max_tokens")
            if (
                is_local
                and not configured_effort
                and not reasoning_stripped
                and _get_reasoning_effort(kwargs) == "low"
            ):
                if _set_reasoning_effort(kwargs, _DISABLE_REASONING_WIRE):
                    log_fn(
                        f"  ℹ️ [llm-context-guard] 本地模型窗口 (max_tokens={eff_max})，"
                        f"已自动将 reasoning_effort 从 low 切换为 {_DISABLE_REASONING_WIRE} 以免思考链耗尽正文预算"
                    )

            suffix_extra = (
                _build_weekly_small_window_suffix()
                if (report_mode and target_chars < before_chars and (overflow.context_limit or 16384) <= 24576)
                else ""
            )
            body_target = max(1600, target_chars - len(suffix_extra)) if suffix_extra else target_chars
            comp = compact_messages_to_budget(messages, body_target) if target_chars < before_chars else CompactionResult(
                messages=messages, changed=False, tier=0, before_chars=before_chars, after_chars=before_chars
            )
            if not comp.changed and not max_changed:
                diag = format_unrecoverable_message(
                    overflow, last_chars=before_chars, dropped_labels=dropped_all, report_mode=report_mode
                )
                log_fn(f"❌ [llm-context-guard] {diag}")
                if allow_fast_fail_exit and should_fast_fail_exit():
                    raise SystemExit(1) from exc
                raise UnrecoverableContextError(diag, info=overflow) from exc

            if comp.changed:
                kwargs["messages"] = _append_suffix_to_last_user(comp.messages, suffix_extra)
                for lbl in comp.dropped_labels:
                    if lbl not in dropped_all:
                        dropped_all.append(lbl)

            compact_attempt += 1
            ctx_lbl = f"{overflow.context_limit}" if overflow.context_limit else "未知"
            req_lbl = f"{overflow.effective_prompt_tokens or overflow.requested_tokens}" if (overflow.effective_prompt_tokens or overflow.requested_tokens) else "?"
            if comp.changed:
                after_len = count_messages_chars(kwargs["messages"])
                est_s = f"≈{target_tok} tokens" if target_tok else f"{after_len} 字符"
                log_fn(
                    f"  ⚠️ [llm-context-guard] 触发第 {comp.tier} 档上下文自适应"
                    f" (窗口 {ctx_lbl}, 原请求 {req_lbl} → {est_s}, {before_chars}→{after_len} 字符"
                    f"{f', max_tokens→{clamped_max}' if max_changed else ''})"
                    f" | 已省略: {'、'.join(comp.dropped_labels) or '空白排版'}"
                )
            else:
                log_fn(
                    f"  ℹ️ [llm-context-guard] 上下文窗口 {ctx_lbl} 可容纳全部输入 ({req_lbl} tokens)，"
                    f"已无损收紧 max_tokens ({cur_max} → {clamped_max}) 并重试"
                )
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("llm-context-guard retry loop exited unexpectedly")
