"""How an investigation looks in Slack: a short card, with the details in its thread.

Pure functions, no I/O. The card answers three questions (what is wrong, why, what to do); the
full analysis goes into the thread, converted from Markdown to Slack's own markup.

The three answers come from a `summary` block that the prompt asks Holmes to put first. An
analysis without a usable one still gets a card, with whatever salvage() can find in the text.

Analyses and alert texts are untrusted: `&`, `<` and `>` are always escaped, so nothing in them
can become a link or mention a channel.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Slack: 3000 characters per section, 150 per header.
SECTION_CHARS = 2900
HEADER_CHARS = 150
# An analysis longer than this many thread messages is cut; Alerta has all of it.
MAX_THREAD_PARTS = 8

ENVIRONMENTS = {"k8s-home": "Home", "k8s-infra": "Production"}
CERTAINTY = {"confirmed": "confirmed", "likely": "likely", "unknown": "not proven"}

SUMMARY_INSTRUCTIONS = """\
Start your answer with a fenced block tagged `summary`: a JSON list with one entry per distinct \
cause, before anything else. The operator reads this block on a phone, so write plain, short \
English without Markdown, label selectors or PromQL:
```summary
[{"problems": [1], "what": "...", "why": "...", "certainty": "confirmed", "action": "..."}]
```
- problems: the problem numbers from the list above that share this cause.
- what: what is broken and what still works, one sentence, at most 180 characters.
- why: the root cause, one or two sentences, at most 280 characters.
- certainty: "confirmed" (evidence shows it), "likely" or "unknown".
- action: the ONE next step for the operator, naming the file, app or command, at most 280 \
characters. "Nothing to do" plus the reason if it needs no action.
After the block, give the full analysis."""


@dataclass
class Summary:
    what: str = ""
    why: str = ""
    certainty: str = ""
    action: str = ""
    problems: list[int] = field(default_factory=list)


def clip(text: str, limit: int) -> str:
    """One line of at most `limit` characters, cut between words."""
    text = " ".join(str(text or "").split())
    if len(text) <= limit:
        return text
    cut = text[: limit - 1]
    if " " in cut[limit // 2 :]:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.-") + "…"


def escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --- the summary ------------------------------------------------------------------------

_SUMMARY_BLOCK = re.compile(r"```(summary|json)[ \t]*\n(.*?)\n?[ \t]*```[ \t]*\n?", re.S)
# Holmes' own references to graphs, which only its web UI can show.
_TOOL_REFERENCE = re.compile(r"^[ \t]*<<\s*\{.*?\}\s*>>[ \t]*\n?", re.M)
_HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*$")
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+(.*)$")
_BOLD_SENTENCE = re.compile(r"\*\*(.{40,}?)\*\*", re.S)


def _entry(row: Any) -> Summary | None:
    if not isinstance(row, dict):
        return None
    numbers = row.get("problems")
    certainty = str(row.get("certainty") or "").strip().lower()
    summary = Summary(
        what=clip(row.get("what", ""), 220),
        why=clip(row.get("why", ""), 340),
        certainty=certainty if certainty in CERTAINTY else "",
        action=clip(row.get("action", ""), 340),
        problems=[n for n in numbers if isinstance(n, int)] if isinstance(numbers, list) else [],
    )
    return summary if summary.why or summary.action else None


def split_summary(analysis: str) -> tuple[list[Summary], str]:
    """(entries of the summary block, the analysis without it). No usable block: ([], analysis)."""
    for match in _SUMMARY_BLOCK.finditer(analysis):
        rest = (analysis[: match.start()] + analysis[match.end() :]).strip()
        try:
            rows = json.loads(match.group(2))
        except ValueError:
            rows = []
        found = [_entry(row) for row in (rows if isinstance(rows, list) else [rows])]
        entries = [e for e in found if e]
        # Any other JSON in the text is evidence and stays where it is.
        if entries or match.group(1) == "summary":
            return entries, rest
    return [], analysis


def plain(text: str) -> str:
    """Markdown emphasis and code marks removed, for text that stands on its own."""
    return re.sub(r"\*\*|`", "", text).strip()


# A cause is a statement: it has a verb, it is complete, and it is not a table or a list.
_STATEMENT = re.compile(
    r"\b(is|are|was|were|has|have|had|can't|cannot|does|did|fails?|failed|failing|expired|exceeds?"
    r"|caused|causes|stalled|runs?|ran|needs?|points?|keeps?)\b",
    re.I,
)


def _statement(text: str) -> str:
    """`text` as a one-line cause, or "" if it does not read as one."""
    text = " ".join(plain(text).split())
    # A bold fragment from the middle of a sentence starts in lower case.
    if len(text) < 35 or not (text[0].isupper() or text[0] in "/~") or text[-1] in ":,(-":
        return ""
    if " | " in text or " - " in text[:200] or not _STATEMENT.search(text):
        return ""
    return clip(text, 340)


def salvage(analysis: str) -> Summary:
    """What an analysis without a summary block says about cause and next step.

    Only text under a heading that announces it is used. Finding nothing is fine: the card then
    says so, which is better than presenting a random sentence as the cause.
    """
    result, section = Summary(), ""
    buffer: list[str] = []

    def cause(lines: list[str]) -> str:
        text = "\n".join(lines).strip()
        bold = [m.group(1) for m in _BOLD_SENTENCE.finditer(text)]
        candidates = [*bold[:2], *text.split("\n\n")[:2]]
        return next((c for c in map(_statement, candidates) if c), "")

    def close() -> None:
        if section == "cause" and not result.why:
            result.why = cause(buffer)
        buffer.clear()

    for line in analysis.splitlines():
        heading = _HEADING.match(line)
        if heading:
            close()
            title = heading.group(1).lower()
            section = (
                "action"
                if re.search(r"remediat|next step|\bfix", title)
                else "cause"
                if re.search(r"root cause|verdict|summary", title)
                else ""
            )
            # "## (a) Root cause: the agent is stalled": the heading is the answer.
            named = re.search(r"root cause[^:—–-]*[:—–-]+\s*(.{25,})", heading.group(1), re.I)
            if named and not result.why:
                text = plain(named.group(1))
                result.why = _statement(text[:1].upper() + text[1:])
            continue
        if section == "action" and not result.action:
            item = _LIST_ITEM.match(line)
            if item:
                # "Run this as root:" is not a step without what follows, and a later item
                # would present step two as the first one.
                section = ""
                step = plain(item.group(1))
                result.action = "" if step.endswith(":") else clip(step, 340)
        buffer.append(line)
    close()
    return result


# --- Markdown -> Slack ------------------------------------------------------------------

_INLINE_CODE = re.compile(r"(`+)(.+?)\1")
_LINK = re.compile(r"\[([^\]\n]+)\]\((https?://[^\s)]+)\)")


def _inline(text: str, in_heading: bool = False) -> str:
    """One line of Markdown as Slack markup; code spans are only escaped."""
    parts, last = [], 0
    for code in _INLINE_CODE.finditer(text):
        parts += [(False, text[last : code.start()]), (True, code.group(2))]
        last = code.end()
    parts.append((False, text[last:]))
    # Emphasis can span code (`**set `x` first**`), so code is put back at the very end.
    spans: list[str] = []
    joined = ""
    for is_code, part in parts:
        if is_code:
            joined += f"\x00{len(spans)}\x00"
            spans.append(f"`{escape(part)}`")
        else:
            joined += escape(part)
    joined = _LINK.sub(lambda m: f"<{m.group(2)}|{m.group(1)}>", joined)
    if in_heading:
        joined = f"*{joined.replace('**', '').strip()}*"
    else:
        joined = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"*\1*", joined).replace("**", "")
    return re.sub(r"\x00(\d+)\x00", lambda m: spans[int(m.group(1))], joined)


def _cells(row: str) -> list[str]:
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", row.strip().strip("|"))]


def _table(rows: list[str]) -> list[str]:
    """A Markdown table as one bullet per row: Slack has no tables, and phones no room."""
    head, body = _cells(rows[0]), [_cells(r) for r in rows[2:]]
    lines = []
    for row in body:
        name = f"*{_inline(row[0]).replace('*', '')}*" if row and row[0] else ""
        rest = [
            f"{_inline(title)}: {_inline(cell)}" if title else _inline(cell)
            for title, cell in zip(head[1:], row[1:])
            if cell
        ]
        lines.append("• " + " · ".join([p for p in [name, *rest] if p]))
    return lines


def to_mrkdwn(markdown: str) -> str:
    lines = _TOOL_REFERENCE.sub("", markdown).splitlines()
    out: list[str] = []
    i, fenced = 0, False
    while i < len(lines):
        line = lines[i]
        if line.lstrip().startswith("```"):
            fenced = not fenced
            out.append("```")
        elif fenced:
            out.append(escape(line))
        elif (
            line.lstrip().startswith("|")
            and i + 1 < len(lines)
            and re.fullmatch(r"\s*\|?[\s:|-]*-[\s:|-]*", lines[i + 1])
            and "|" in lines[i + 1]
        ):
            end = i
            while end < len(lines) and lines[end].lstrip().startswith("|"):
                end += 1
            out += _table(lines[i:end])
            i = end
            continue
        elif re.fullmatch(r"\s*([-*_])(\s*\1){2,}\s*", line):
            pass  # A rule; the headings already separate the parts.
        elif heading := _HEADING.match(line):
            out += ["", _inline(heading.group(1), in_heading=True)]
        elif bullet := re.match(r"^(\s*)[-*]\s+(.*)$", line):
            out.append(f"{bullet.group(1)}• {_inline(bullet.group(2))}")
        else:
            out.append(_inline(line))
        i += 1
    if fenced:
        out.append("```")
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def chunks(text: str, limit: int = SECTION_CHARS) -> list[str]:
    """Pieces of at most `limit` characters, cut at a blank line if possible, else at a line end.

    A code block that has to be cut is closed and opened again.
    """
    result: list[str] = []
    current: list[str] = []
    size, fenced = 0, False

    def flush() -> None:
        nonlocal current, size
        piece = "\n".join(current).strip("\n")
        if piece.strip() and piece.strip() != "```":
            result.append(piece)
        current, size = [], 0

    room = limit - 8  # For the fences added below.
    lines = [
        line[k : k + room] for line in text.split("\n") for k in range(0, max(len(line), 1), room)
    ]
    for line in lines:
        if size + len(line) + 1 > room:
            blank = max((k for k, row in enumerate(current) if not row.strip()), default=0)
            if fenced:
                current.append("```")
                flush()
                current, size = ["```"], 4
            elif blank > len(current) // 2:
                tail = current[blank + 1 :]
                current = current[:blank]
                flush()
                current, size = tail, sum(len(row) + 1 for row in tail)
                if size + len(line) + 1 > room:
                    flush()
            else:
                flush()
        if line.strip() == "```":
            fenced = not fenced
        current.append(line)
        size += len(line) + 1
    flush()
    return result


# --- Block Kit --------------------------------------------------------------------------


def section(text: str) -> dict[str, Any]:
    # verbatim: Slack does not turn names such as app.kubernetes.io/name into links.
    return {"type": "section", "text": {"type": "mrkdwn", "text": text, "verbatim": True}}


def context(text: str) -> dict[str, Any]:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text, "verbatim": True}]}


def header(text: str) -> dict[str, Any]:
    return {
        "type": "header",
        "text": {"type": "plain_text", "text": clip(text, HEADER_CHARS), "emoji": True},
    }


def local_time(moment: datetime | None, pattern: str = "{date_short_pretty}, {time}") -> str:
    """A time that Slack shows in the reader's own time zone."""
    if moment is None:
        return ""
    moment = moment.astimezone(timezone.utc)
    return f"<!date^{int(moment.timestamp())}^{pattern}|{moment:%Y-%m-%d %H:%M} UTC>"


def environment_name(env: str) -> str:
    return ENVIRONMENTS.get(env, env)


def severity_icon(severity: str) -> str:
    severity = severity.lower()
    if severity in {"security", "critical", "major"}:
        return ":red_circle:"
    return ":large_orange_circle:" if severity in {"minor", "warning"} else ":white_circle:"


def answer_lines(summary: Summary, fallback_what: str = "") -> str:
    """The three answers of a card."""
    lines = []
    what = summary.what or clip(fallback_what, 220)
    if what:
        lines.append(f"*What:* {escape(what)}")
    if summary.why:
        certainty = f" _({CERTAINTY[summary.certainty]})_" if summary.certainty else ""
        lines.append(f"*Why:* {escape(summary.why)}{certainty}")
    if summary.action:
        lines.append(f"*Do:* {escape(summary.action)}")
    if not summary.why and not summary.action:
        lines.append("*Why:* the analysis has no short summary, see the thread")
    return "\n".join(lines)


def thread_messages(analysis: str) -> list[str]:
    """The full analysis as Slack messages, without its summary block."""
    parts = chunks(to_mrkdwn(split_summary(analysis)[1]))
    if len(parts) > MAX_THREAD_PARTS:
        parts = parts[:MAX_THREAD_PARTS]
        parts[-1] = clip_block(parts[-1]) + "\n\n_The rest is in the note on the alert in Alerta._"
    return parts


def clip_block(text: str, limit: int = SECTION_CHARS - 80) -> str:
    if len(text) > limit:
        text = text[:limit].rsplit("\n", 1)[0]
    return text + "\n```" if text.count("```") % 2 else text
