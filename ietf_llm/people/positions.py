"""Heuristic position extraction from mailing-list / issue messages.

Consumer pain point: when characterising "levels of support" in a WG
debate, an LLM has to read N message chunks and tally them by hand,
which is both expensive in context and prone to taking the chair's
characterisation at face value. This module gives the MCP tool surface
a primitive — `tally_positions(wg, file)` — that walks one thread or
issue file and tags each message author's stance.

The extraction is deliberately **heuristic**, not semantic:

  - We match canonical IETF position phrasings near the message start:
    `+1`, `-1`, `I support`, `I object`, `I agree`, `I concur`, `LGTM`,
    `I oppose`, `DISCUSS` (IESG ballot), `Support`, `Oppose`, etc.
  - Conditional support — `I support with…`, `agree but…` — gets its
    own bucket so a tally doesn't conflate "yes" with "yes if".
  - A match followed by a hedge in the same sentence ("I support this,
    but …"), a bare `I agree`, or a poll marker with a qualifier ("my
    second choice") is kept at low confidence; a negated intent ("not in
    favor of option 2") is not a position at all.
  - Anything not matching shows as `no-position`. That's honest: the
    message may be a technical clarification, a question, or a stance
    expressed in non-standard phrasing. The tool reports the unmatched
    count so the consumer can decide whether to dig in.

Quoted lines (anything starting with `>`) are stripped before matching
so we don't read a quote of someone else's `+1` as the current author
agreeing. Bodies are otherwise read as-is from the thread file (which
has already been quote-elided at gather time, leaving inline `>`
citations untouched).

This is intentionally conservative: a high-precision/low-recall counter
beats a high-recall one because the consumer's downstream claim is
*the count*. We'd rather under-count than over-count.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import Collection, Dict, List, Optional, Sequence, Tuple

from ..digest.query import parse_md_tables
from ..formats.mail_threads import THREAD_MSG_HEADER_RE
from ..paths import digest_path
from .poll_choice import (
    HEDGE_RE,
    contrast_follows,
    extract_poll_choice,
    negated,
    rest_of_sentence,
)

# Number of leading non-quoted lines we scan for the strong patterns.
# Long messages bury their position under preamble; a real declaration
# normally lives in the first few lines. 12 is enough for a greeting
# + opening sentence without dragging in detailed argumentation.
_LEADING_LINES = 12
# Window of non-quoted text we scan for the weak (low-confidence)
# patterns. Picked to be generous enough to catch "I support" buried
# below a quoted snippet, while small enough to avoid matching a
# response to someone else's `+1`.
_WEAK_SCAN_CHARS = 800


# --- Pattern catalogues ----------------------------------------------------
#
# Strong patterns are anchored at line start (after quote-strip). High
# confidence: a message that opens "I support X" is virtually never
# expressing the opposite. Weak patterns scan the message body and are
# marked as low confidence — they can land on quoted-out fragments or
# rhetorical phrasing the author then walks back.

#
# `bare` marks the self-contained votes (`+1`, a lone "Support"); every other
# opener is checked by `_support_confidence`: a bare "I agree" is often
# sub-point agreement that the rest of the sentence then qualifies, so only
# `I agree with|that this|to` can be high, and any hedge in the same sentence
# ("LGTM, but …"), or a negative word after an "I agree", drops a match to
# low. "Support" counts as strong only as the whole line — mid-sentence
# "support …" is usually a verb ("support FTP URIs"); see `_SUPPORT_IDIOM`.
_STRONG_SUPPORT = re.compile(
    r"""^\s*(?:
        (?P<bare>\+1\s*[.!]?\s*$)                           # bare +1
      | I\s+(?:
            (?:strongly\s+)?support
          | concur | approve | endorse
          | am\s+in\s+favo[u]?r
          | (?P<agree>agree(?P<agree_ok>\s+(?:with|that\s+this|to)\b)?)
        )\b
      | (?P<bare_support>Support\s*[.!]?\s*$)              # a vote on its own line
      | LGTM\b                                             # looks-good-to-me
      | Ship\s+it\b
      | Yes,?\s+(?:I\s+(?:support|agree)|let'?s|we\s+should)
    )
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

# Capitalised "Support for -04 …" / "Support -" / "support adopting this work"
# are real votes in call-for-adoption and last-call threads, but too close to
# the verb ("Support for X is lacking") to rank with the strong openers: low
# confidence.
_SUPPORT_IDIOM = re.compile(
    r"""^\s*(?:
        (?-i:Support)\s*(?:for\b|[-–—:])
      | support\s+(?:adopt(?:ing|ion)|publication|the\s+draft
                   |this\s+(?:work|draft|document|proposal))\b
    )""",
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)
# "I agree that this is a terrible idea" has no hedge word but is not support:
# agreement with something negative is at best ambiguous.
_NEGATIVE_AGREE_RE = re.compile(
    r"\b(?:terrible|awful|bad|wrong|mistake|worse|harmful|dangerous|broken|flawed"
    r"|unwise|useless|pointless|objections?|concerns?|problems?|issues?)\b",
    re.IGNORECASE,
)

_STRONG_OPPOSE = re.compile(
    r"""^\s*(
        -1\s*[.!]?\s*$                                     # bare -1
      | I\s+(?:object|oppose|disagree|(?:don['’]?t|do\s+not|can\s*not|can['’]?t)\s+support)
      | I\s+am\s+(?:opposed|against)
      | (?:Oppose|Object)d?\.?\s*$                         # standalone Oppose.
      | (?-i:DISCUSS)\b                                    # IESG ballot; upper-case only
      | No,?\s+(?:I\s+(?:object|don'?t|disagree)|this\s+(?:should\s+not|must\s+not))
    )
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

_STRONG_CONDITIONAL = re.compile(
    r"""^\s*(
        I\s+support\s+(?:this\s+)?(?:with|but|if|provided|on\s+condition|only\s+if)
      | I\s+agree\s+(?:with\s+)?(?:but|provided|if|only\s+if|with\s+caveat)
      | (?:Support|Agree)\s+with\s+(?:caveat|reservation|condition|the\s+caveat)
    )
    """,
    re.IGNORECASE | re.MULTILINE | re.VERBOSE,
)

# Weaker patterns — matched against the body proper (not just the first
# few lines) when the strong patterns miss. Conservative wording
# because a body-anywhere match catches rhetorical / hypothetical uses
# that the strong-line-start patterns wouldn't.
# Includes WGLC-review idioms ("ready to progress", "in good shape",
# "looks good", "no objection"): a Working Group Last Call rarely uses
# `+1`/`-1`, so without these a clearly-supportive review thread tallied
# 0% coverage. Low confidence, since a body-anywhere match also catches
# negated ("not ready to progress") or quoted uses.
_WEAK_SUPPORT = re.compile(
    r"""\b(?:
        I\s+(?:do\s+)?support
      | in\s+favo[u]?r\s+of
      | fine\s+with\s+me
      | ready\s+to\s+(?:progress|advance|publish|be\s+published|go\s+forward|ship)
      | ready\s+for\s+(?:publication|last\s+call|wglc|the\s+rfc\s+editor)
      | (?:in\s+)?good\s+shape
      | looks?\s+good(?:\s+to\s+me)?
      | no\s+objection(?:s)?
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)
_WEAK_OPPOSE = re.compile(
    r"\b(?:I\s+(?:do\s+)?(?:oppose|object)|strongly\s+against|cannot\s+support)\b",
    re.IGNORECASE,
)
# A stated refusal to support in the leading text outweighs a support opener:
# "I agree with Alice, and therefore I do not support adoption" is opposition.
# "I" is required so a capability statement ("browsers don't support it",
# "clients that … and do not support this mechanism") is not read as a stance.
_NEGATED_SUPPORT = re.compile(
    r"""\bI\s+(?:(?:really|still|also|therefore|thus)\s+)?
        (?:do\s+not|don['’ʼ]?t|can\s*not|can['’ʼ]?t|could\s+not|couldn['’ʼ]?t
          |would\s+not|wouldn['’ʼ]?t|will\s+not|won['’ʼ]?t|(?:can\s+)?no\s+longer)
        \s+support\b""",
    re.IGNORECASE | re.VERBOSE,
)
# Single quotes double as apostrophes, so only one opening right before the
# phrase counts.
_SINGLE_QUOTE_OPEN_RE = re.compile(r"(?:^|\s)['‘]\s*$")
# A phrase someone else is reported as saying ("the words I support", "Bob
# said: I support") is not the author's own position. A reporting verb counts
# only before a colon or an opening quote, since "as I said, I support" and
# "for the reasons she stated, I support" are the author's own. Each optional
# piece starts with a non-space character so a run of spaces can't backtrack.
_QUOTE_INTRO_RE = re.compile(
    r"""(?:
        \b(?:the\s+(?:words?|phrases?)
            |(?<!I['’]m\s)(?<!\bam\s)saying
            |(?:statements?|messages?|replies)\s+(?:like|such\s+as))
          \s*(?:[:,]\s*)?(?:["“'‘]\s*)?
      | \b(?:says?|said|wr(?:ote|ites?)|stat(?:ed|es))
          \s*(?::\s*(?:["“'‘]\s*)?|(?:,\s*)?["“'‘]\s*)
    )$""",
    re.IGNORECASE | re.VERBOSE,
)


def _quoted(text: str, start: int) -> bool:
    """Whether the phrase at `start` sits inside quotation marks on its line,
    or is introduced as someone else's words."""
    prefix = text[text.rfind("\n", 0, start) + 1 : start]
    if prefix.count('"') % 2 or prefix.count("“") > prefix.count("”"):
        return True
    if _SINGLE_QUOTE_OPEN_RE.search(prefix):
        return True
    return _QUOTE_INTRO_RE.search(prefix) is not None


def _first_stated(pattern: re.Pattern[str], text: str) -> Optional[re.Match[str]]:
    """First match of `pattern` that is neither negated nor quoted."""
    for match in pattern.finditer(text):
        if not negated(text, match.start()) and not _quoted(text, match.start()):
            return match
    return None


def _support_confidence(match: re.Match[str], text: str) -> str:
    """ "high" for an unqualified strong-support opener, else "low"."""
    if match.group("bare") or match.group("bare_support"):
        return "high"
    if match.group("agree") and not match.group("agree_ok"):
        return "low"
    rest = rest_of_sentence(text, match.end())
    if HEDGE_RE.search(rest) or contrast_follows(text, match.end()):
        return "low"
    if match.group("agree") and _NEGATIVE_AGREE_RE.search(rest):
        return "low"
    return "high"


# Chair-decision language. When a chair (role tag carries "Chair")
# posts a message containing one of these phrases, it's likely a
# procedural declaration — consensus call, adoption call, WGLC
# announcement, "no rough consensus" outcome, thread closure. The
# consumer feedback that prompted this surfacing was that a chair's
# "rough consensus" call was at position 40 of 42 in a 42-message
# thread and could easily have been missed in scrolling.
_CHAIR_DECISION_RE = re.compile(
    r"""\b(
        (?:no\s+)?rough\s+consensus
      | consensus\s+call
      | (?:working\s+group\s+)?last\s+call
      | WGLC
      | adoption\s+call
      | adopt(?:ing|ed)\s+as\s+(?:a\s+)?(?:working\s+group|WG)
      | the\s+(?:WG|working\s+group)\s+(?:has\s+)?(?:agreed|decided|adopted)
      | (?:I|we|the\s+chairs?)\s+(?:hereby\s+)?(?:declare|conclude|close|are\s+closing)
      | (?:has\s+been|is\s+(?:now\s+)?)\s+(?:closed|concluded)
      | I'?ll?\s+(?:be\s+)?closing\s+(?:this|the)
    )\b""",
    re.IGNORECASE | re.VERBOSE,
)

_CALLS = (
    r"(?:(?:working\s+group\s+)?last\s+call|WGLC"
    r"|call\s+for\s+adoption|adoption\s+call|consensus\s+call)"
)

# What a chair statement is for, recognised by whichever phrasing comes first:
# a call or a closing message opens by saying what it is, and what follows
# (an IPR reminder, a recap of earlier decisions) does not decide it. Call
# phrasing is present tense, so a recap ("we started a WGLC") is not a call.
_CHAIR_KIND_RES: Dict[str, re.Pattern[str]] = {
    "outcome": re.compile(
        r"""\b(?:
            (?:there\s+(?:is|was|appears\s+to\s+be)|we\s+have|(?:has|have)\s+(?:reached|found)
              |shows?|showed|reached)
            \s+(?:a\s+|no\s+|clear\s+|strong\s+)?(?:\(?rough\)?\s+)?consensus\b(?!\s+call)
          | determined\s+that\b[^.]{0,80}?\bconsensus\b
          | (?:chairs?|we|I)\s+(?:find|believe|judge|see|(?:have\s+)?determined?)\s+
              (?:that\s+)?(?:there\s+is\s+)?(?:a\s+|no\s+|clear\s+|strong\s+)?
              (?:\(?rough\)?\s+)?consensus\b(?!\s+call)
          | no\s+(?:\(?rough\)?\s+)?consensus\b(?!\s+call)
          | consensus\s+(?:is|was)\s+(?:to|that|for|against|in\s+favou?r)\b
          | (?:call|WGLC|period)\b(?:(?!\n\s*\n)[^.]){0,120}?\b(?:has|is)\s+(?:now\s+)?
              (?:concluded|closed|ended|over|complete)\b
          | (?:WG|working\s+group)\s+(?:has\s+)?(?:agreed|decided|adopted)\b
          | (?:is|has\s+been)\s+(?:now\s+)?adopted
              (?:\s+(?:as|by)\s+[\w-]+(?:\s+[\w-]+){0,4})?\s*(?:[.!]|\n\s*\n|\Z)
          | (?:I|we|the\s+chairs?)\s+(?:hereby\s+)?(?:declare|conclude)\b
        )""",
        re.IGNORECASE | re.VERBOSE,
    ),
    "call": re.compile(
        rf"""\b(?:
            (?:this|the\s+following)\s+(?:e-?mail|message|note|mail)\s+
              (?:starts|begins|initiates|kicks\s+off|announces|opens|launches|issues)\b
          | (?:starts?|starting|begins?|beginning|initiates?|initiating|issues?|issuing
              |launch(?:es|ing)?|opens?|opening|kick(?:s|ing)?\s+off)\s+
              (?:a|an|the)\s+(?:[\w-]+\s+){{0,4}}?{_CALLS}
          | this\s+is\s+(?:a|an|the)\s+(?:[\w-]+\s+){{0,4}}?{_CALLS}
          | please\s+(?:respond|reply|indicate|send|state)\b[\s\S]{{0,120}}?
              \b(?:support|object|whether)
        )""",
        re.IGNORECASE | re.VERBOSE,
    ),
    "reminder": re.compile(
        r"""\b(?:
            remind(?:er|ed|ing)?
          | code\s+of\s+conduct
          | (?:let'?s|let\s+us|please)\s+(?:\w+\s+){0,2}?
              (?:stick|keep|stay|limit|restrict|refrain|focus)\b
          | off[-\s]topic
          | personal\s+attacks?
          | (?:un)?civil(?:ity|ly)\b
          | be\s+civil\b
          | moderat(?:or|ion|ing)
        )""",
        re.IGNORECASE | re.VERBOSE,
    ),
}

# An outcome phrase under a condition ("if there is rough consensus, …"), a
# denial ("not a declaration that there is consensus"), a report of what
# someone said, or in a subordinate clause ("after it is adopted") is not one;
# nor is one in a question.
_OUTCOME_LEAD_RE = re.compile(
    r"""\b(?:if|whether|unless|provided|assuming|once|until|after|before
          |although|though|because|said|says|claims?|claimed|asks?|asked
          |not\s+(?:an?\s+)?\w+\s+that)\b[^.,;:?!]{0,30}$""",
    re.IGNORECASE | re.VERBOSE,
)
_SENTENCE_END_RE = re.compile(r"[.!?]|\n\s*\n")


def _declares_outcome(text: str, match: re.Match[str]) -> bool:
    if _OUTCOME_LEAD_RE.search(text[max(0, match.start() - 40) : match.start()]):
        return False
    end = _SENTENCE_END_RE.search(text, match.end() - 1)
    return end is None or end.group(0) != "?"


#: Sort rank: calls and outcomes first, routine moderation last.
CHAIR_KIND_RANK = {"call": 0, "outcome": 0, "other": 1, "reminder": 2}


def _chair_kind(text: str) -> Tuple[str, Optional[re.Match[str]]]:
    """The kind of chair statement `text` is, with the match that decided it
    (None for "other")."""
    best: Optional[Tuple[str, re.Match[str]]] = None
    for kind, pattern in _CHAIR_KIND_RES.items():
        match = next(
            (
                m
                for m in pattern.finditer(text)
                if kind != "outcome" or _declares_outcome(text, m)
            ),
            None,
        )
        if match and (best is None or match.start() < best[1].start()):
            best = (kind, match)
    return best if best is not None else ("other", None)


@dataclass
class ChairStatement:
    """One chair message that looks like a procedural declaration."""

    sender: str
    chunk_idx: int
    excerpt: str  # ~400-char window around the matched phrase
    matched_phrase: str  # the exact substring that triggered the match
    role: str  # the role tag from the registry ("Chair", "Chair/Author")
    # "call" (starts a call), "outcome" (declares a result or closes a call),
    # "reminder" (a deadline nudge, or format or conduct moderation) or "other".
    kind: str = "other"


# Sender display includes a role tag in parens — e.g. "Alice (Chair)".
# Strip that for the tally name; the role is recovered separately from
# the Registry.
_SENDER_ROLE_SUFFIX = re.compile(r"\s*\([^)]+\)\s*$")


@dataclass
class Position:
    """One author's stance on the file's topic, with the matched phrase."""

    sender: str  # canonical name as it appears in the section header
    label: str  # "support" / "oppose" / "conditional" / "poll" / "no-position"
    confidence: str  # "high" / "low" / "" (no-position)
    excerpt: str  # the matching line, trimmed; "" for no-position
    chunk_idx: int  # message index in the file (= chunk_idx)
    message_count_in_file: int  # how many messages this sender posted
    # Only set when label == "poll": the option the author picked,
    # uppercased (so "Option 2", "#2", "2" all normalise to "2";
    # "option B" → "B"). Used by the renderer to group poll responses
    # by choice.
    poll_choice: Optional[str] = None


def _strip_quoted(body: str) -> str:
    """Drop quoted lines (`>` after optional whitespace) so the pattern
    matcher doesn't read a quote of someone else's `+1` as the current
    author agreeing. Run before strong / weak matching.
    """
    out: List[str] = []
    for line in body.splitlines():
        if line.lstrip().startswith(">"):
            continue
        out.append(line)
    return "\n".join(out)


def _strip_metadata_lines(body: str) -> str:
    """Drop the _Subject:_ / _Archived-At:_ italic preamble that
    `mail_threads._render_thread` puts at the top of each section. They
    aren't quoted but they're not part of the author's text either —
    leaving them in would let a strong pattern match a subject like
    `Re: I support adoption` as the body's position.
    """
    out: List[str] = []
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("_Subject:_") or stripped.startswith("_Archived-At:_"):
            continue
        out.append(line)
    return "\n".join(out)


def _excerpt_for(match: re.Match[str], text: str) -> str:
    """Pull the matching line out of `text`, trimmed to 200 chars."""
    start = text.rfind("\n", 0, match.start()) + 1
    end = text.find("\n", match.end())
    if end < 0:
        end = len(text)
    line = text[start:end].strip()
    if len(line) > 200:
        line = line[:199] + "…"
    return line


def extract_position(  # noqa: PLR0911
    body: str, allow_bare_hash: bool = True
) -> Tuple[str, str, str, Optional[str]]:
    """Return (label, confidence, excerpt, poll_choice) for one message
    body. `poll_choice` is only non-None when label == "poll".
    `allow_bare_hash` is forwarded to the poll detector (see
    `poll_choice.extract_poll_choice`); callers pass False for GitHub issue / PR files.

    Order of precedence:
      1. Strong conditional (overrides plain support if both match)
      2. Poll-syntax (option N / #N / I prefer N) — option polls are
         common WG decision mechanisms and the choices are explicit;
         catching them before support/oppose avoids "I'm for 2" being
         miscounted as plain support.
      3. Strong support / oppose at line start in the first N lines; a
         stated refusal to support ("I do not support") anywhere in those
         lines turns any support into low-confidence oppose
      4. Weak support / oppose anywhere in the first window, where a
         refusal counts as weak oppose
      5. no-position
    """
    cleaned = _strip_quoted(_strip_metadata_lines(body))
    leading_text = "\n".join(cleaned.splitlines()[:_LEADING_LINES])
    window = cleaned[:_WEAK_SCAN_CHARS]
    refusal_match = _first_stated(_NEGATED_SUPPORT, leading_text)
    refusal = (
        ("oppose", "low", _excerpt_for(refusal_match, leading_text), None)
        if refusal_match
        else None
    )

    cond_match = _STRONG_CONDITIONAL.search(leading_text)
    if cond_match:
        return (
            "conditional",
            "high",
            _excerpt_for(cond_match, leading_text),
            None,
        )

    poll = extract_poll_choice(leading_text, allow_bare_hash)
    if poll is not None:
        choice, match, poll_conf = poll
        return ("poll", poll_conf, _excerpt_for(match, leading_text), choice)

    support_match = _STRONG_SUPPORT.search(leading_text)
    oppose_match = _STRONG_OPPOSE.search(leading_text)
    # When both somehow fire (rare — e.g. "I support X. I object to Y"),
    # we surface the *first* one, since that's the framing of the post.
    if support_match and (
        not oppose_match or support_match.start() < oppose_match.start()
    ):
        if refusal:
            return refusal
        return (
            "support",
            _support_confidence(support_match, leading_text),
            _excerpt_for(support_match, leading_text),
            None,
        )
    if oppose_match:
        return ("oppose", "high", _excerpt_for(oppose_match, leading_text), None)
    if refusal:
        return refusal
    idiom = _SUPPORT_IDIOM.search(leading_text)
    if idiom:
        return ("support", "low", _excerpt_for(idiom, leading_text), None)

    # Weak patterns — scan a bigger window in the body proper, marked
    # low confidence so the consumer can weight accordingly. A negated hit
    # ("not ready to progress") or one reported as someone else's words does
    # not count.
    weak_support = _first_stated(_WEAK_SUPPORT, window)
    weak_oppose = _first_stated(_WEAK_OPPOSE, window) or _first_stated(
        _NEGATED_SUPPORT, window
    )
    if weak_support and not weak_oppose:
        return ("support", "low", _excerpt_for(weak_support, window), None)
    if weak_oppose and not weak_support:
        return ("oppose", "low", _excerpt_for(weak_oppose, window), None)

    return ("no-position", "", "", None)


def _split_messages(text: str) -> List[Tuple[int, str, str]]:
    """Walk a thread / issue file's text. Returns [(chunk_idx, sender,
    body)] in document order.

    `chunk_idx` is the message number (= chunk_idx in the embedding
    index). `sender` is the section header's name part with any
    trailing `(Role)` suffix stripped. `body` is everything between
    this section's header and the next.
    """
    matches = list(THREAD_MSG_HEADER_RE.finditer(text))
    out: List[Tuple[int, str, str]] = []
    for i, match in enumerate(matches):
        msg_idx = int(match.group("idx"))
        sender_raw = match.group("sender").strip()
        sender = _SENDER_ROLE_SUFFIX.sub("", sender_raw).strip()
        body_start = match.end()
        body_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[body_start:body_end]
        out.append((msg_idx, sender, body))
    return out


def extract_chair_statements(
    file_text: str,
    role_lookup: Dict[str, str],
) -> List[ChairStatement]:
    """Walk a thread / issue file and return chair messages that look
    like procedural declarations (consensus calls, WGLC announcements,
    "rough consensus" outcomes, thread closures), each typed by `kind`.

    Surfaces the highest-signal posts in a long contentious thread:
    a chair's verdict can live at message 40 of 42 and the consumer
    must not miss it because they got tired of scrolling. Calls and
    outcomes come first, then other statements, then reminders, each
    group in document order, which for thread files is chronological.

    `role_lookup` maps canonical sender names to their role tag (from
    the people digest). Only messages from senders whose role
    contains "Chair" are considered.
    """
    if not role_lookup:
        return []
    out: List[ChairStatement] = []
    for msg_idx, sender, body in _split_messages(file_text):
        role = role_lookup.get(sender, "")
        if "Chair" not in role:
            continue
        cleaned = _strip_quoted(_strip_metadata_lines(body))
        kind, kind_match = _chair_kind(cleaned)
        # An outcome counts even in words the decision pattern lacks ("there
        # is consensus", "the call has ended"), and its excerpt is centred on
        # the outcome rather than on an earlier mention of the call.
        match = kind_match if kind == "outcome" else _CHAIR_DECISION_RE.search(cleaned)
        if match is None:
            continue
        # ~400-char window centred on the match. Generous because the
        # surrounding sentence carries context (which draft, what
        # decision); a strict line excerpt would often clip mid-claim.
        start = max(0, match.start() - 120)
        end = min(len(cleaned), match.end() + 300)
        excerpt = cleaned[start:end].strip()
        if len(excerpt) > 500:
            excerpt = excerpt[:499] + "…"
        out.append(
            ChairStatement(
                sender=sender,
                chunk_idx=msg_idx,
                excerpt=excerpt,
                matched_phrase=" ".join(match.group(0).split()),
                role=role,
                kind=kind,
            )
        )
    out.sort(key=lambda cs: CHAIR_KIND_RANK[cs.kind])
    return out


def tally_thread(
    file_text: str, allow_bare_hash: bool = True
) -> Tuple[List[Position], Dict[str, int]]:
    """Walk one thread / issue file's text and return per-message
    positions plus a label→count summary.

    The summary counts every Position (including no-position rows) so
    the consumer can see what fraction of messages the heuristic
    couldn't classify. That coverage number is load-bearing — the
    user feedback that prompted this tool explicitly flagged "I
    relayed the chair's characterisation instead of counting" as the
    accuracy gap to close.

    `allow_bare_hash=False` (GitHub issue / PR files) stops a line-start
    `#N` cross-reference from being read as a poll vote.
    """
    # Single pass: split_messages is O(file_size) — re-running it for
    # the message-count tally was doubling the work on large WGLC
    # threads (the 282-message TLS MLKEM WGLC was timing out the MCP
    # client). Build the messages list once, then derive both
    # msg_counts and positions from it.
    messages = _split_messages(file_text)
    msg_counts: Dict[str, int] = {}
    for _idx, sender, _body in messages:
        msg_counts[sender] = msg_counts.get(sender, 0) + 1
    positions: List[Position] = []
    for msg_idx, sender, body in messages:
        label, conf, excerpt, poll_choice = extract_position(body, allow_bare_hash)
        positions.append(
            Position(
                sender=sender,
                label=label,
                confidence=conf,
                excerpt=excerpt,
                chunk_idx=msg_idx,
                message_count_in_file=msg_counts[sender],
                poll_choice=poll_choice,
            )
        )
    summary: Dict[str, int] = {
        "support": 0,
        "oppose": 0,
        "conditional": 0,
        "poll": 0,
        "no-position": 0,
    }
    for pos in positions:
        summary[pos.label] = summary.get(pos.label, 0) + 1
    return positions, summary


# Coverage below which the support/oppose counts are withheld: the
# heuristic missed most of the thread, so quoting "N oppose" would
# misrepresent a discussion whose positions live in prose. Applied only to
# non-trivial threads — a 3-message thread at 33% isn't a signal worth a
# warning. Chair statements are never withheld; poll rows keep their voters
# but lose their counts (see `_render_poll_section`).
_LOW_COVERAGE_PCT = 25
_LOW_COVERAGE_MIN_MESSAGES = 5


def _is_low_coverage(total: int, coverage_pct: int) -> bool:
    """Whether the keyword tally classified too little of a non-trivial
    thread for its support/oppose counts to be quotable."""
    return total >= _LOW_COVERAGE_MIN_MESSAGES and coverage_pct < _LOW_COVERAGE_PCT


def _coverage_banner(
    total: int,
    classified: int,
    coverage_pct: int,
    has_chair_statements: bool,
    has_listing: bool = True,
) -> List[str]:
    """A prominent top-of-output warning when coverage is too low to trust
    the counts. Empty when coverage is adequate. Points the reader at the
    grounded signals (chair statements, the messages themselves) instead of
    the numbers, which are withheld below. The Chair statements clause is only
    included when that section is actually rendered — chair prose can stay
    elided in older caches, leaving no chair statements to point at. With
    `has_listing` false (`sections` left out every listing) there are no chunk
    indices to point at either."""
    if not _is_low_coverage(total, coverage_pct):
        return []
    if coverage_pct == 0:
        lead = (
            f"**The keyword heuristic classified none of the {total} messages.** "
            "The support / oppose and poll counts are withheld below and tell you "
            "nothing about where the thread stands"
        )
    else:
        lead = (
            f"**Low coverage ({coverage_pct}%):** the keyword heuristic classified "
            f"only {classified}/{total} messages, so the support / oppose and poll "
            "counts are withheld below"
        )
    if has_chair_statements:
        pointer = (
            "read the **Chair statements** section and the messages at the chunk "
            "indices listed below"
        )
    elif has_listing:
        pointer = "read the messages at the chunk indices listed below"
    else:
        pointer = "read the messages"
    return [
        f"> ⚠️ {lead} — this is **not** evidence the thread is unopinionated. "
        "IETF participants here likely express support or opposition in prose, "
        f"which this matcher cannot see. For the real state, {pointer} (or use "
        "`read_topic` / `read_file_section`). Do not quote the counts.",
        "",
    ]


#: What `render_tally` can leave out. The header, coverage banner and Summary
#: always show. `chair` covers the Chair statements of this thread and of a
#: renamed successor; `positions` the Support / Conditional / Oppose rows;
#: `unclassified` the No-detectable-position list.
SECTIONS = ("chair", "polls", "authors", "positions", "unclassified")


def _first_authors(names: Sequence[str], limit: Optional[int]) -> Tuple[List[str], int]:
    """The first `limit` distinct names in order, and how many more there were.
    `limit=None` keeps all."""
    distinct = list(dict.fromkeys(names))
    if limit is None or len(distinct) <= limit:
        return distinct, 0
    return distinct[:limit], len(distinct) - limit


def _more_authors_line(omitted: int, limit: Optional[int]) -> str:
    return f"- _… and {omitted} more author(s) not shown (`max_authors={limit}`)._"


def _render_poll_section(
    positions: List[Position],
    low_coverage: bool,
    coverage_pct: int,
    max_authors: Optional[int] = None,
) -> List[str]:
    """The per-option poll section: each voter with their confidence and
    chunk indices, so a low-confidence vote is visible beside the name. At low
    coverage the counts are dropped and only the voters remain, since poll
    rows are listed nowhere else. Empty when the thread has no poll rows."""
    poll_positions = [p for p in positions if p.label == "poll"]
    if not poll_positions:
        return []
    by_choice: Dict[str, List[Position]] = {}
    for pos in poll_positions:
        by_choice.setdefault(pos.poll_choice or "?", []).append(pos)
    count = "" if low_coverage else f" ({len(poll_positions)})"
    out = [
        f"## Poll choices{count}\n",
        "_Keyword matches per option (`low` = a qualifier such as "
        '"second choice" or "but" followed the marker). The same author '
        "may show up under several options if they voted more than once, or "
        "twice under one option when those votes differ in confidence._\n",
    ]
    if low_coverage:
        out.append(
            f"> ⚠️ Coverage is low ({coverage_pct}%): most messages in this "
            "thread were not classified, so votes cast in prose are missing "
            "here and the counts are withheld. These are explicit statements "
            "to check against the messages, not the split of the room.\n"
        )

    def _choice_sort(k: str) -> Tuple[int, str]:
        # Numerics ascending, then alphabetic.
        return (0, k.zfill(8)) if k.isdigit() else (1, k)

    for choice in sorted(by_choice, key=_choice_sort):
        votes = by_choice[choice]
        # (sender, confidence) → chunks, so one voter's high and low matches
        # for the same option stay apart.
        by_voter: Dict[Tuple[str, str], List[int]] = {}
        for pos in votes:
            by_voter.setdefault((pos.sender, pos.confidence), []).append(pos.chunk_idx)
        shown, omitted = _first_authors(
            sorted({sender for sender, _conf in by_voter}), max_authors
        )
        voters = "; ".join(
            f"{sender} ({conf}) [{_chunk_ref(chunks)}]"
            for (sender, conf), chunks in sorted(
                by_voter.items(), key=lambda kv: (kv[0][0], kv[0][1] != "high")
            )
            if sender in shown
        )
        if omitted:
            voters += f"; … and {omitted} more (`max_authors={max_authors}`)"
        if low_coverage:
            out.append(f"- **Option {choice}**: {voters}")
            continue
        n_low = sum(1 for p in votes if p.confidence == "low")
        low_note = f", {n_low} low confidence" if n_low else ""
        out.append(
            f"- **Option {choice}** — {len(votes)} response(s){low_note}: {voters}"
        )
    out.append("")
    return out


def _chunk_ref(chunks: List[int]) -> str:
    noun = "chunk" if len(chunks) == 1 else "chunks"
    return f"{noun} {', '.join(str(c) for c in chunks)}"


def _confidence_split(positions: List[Position], label: str) -> Tuple[int, int]:
    """(high, low) counts for `label`. Low-confidence rows are hedged or
    idiom-only matches, so they are reported beside the high count, never
    folded into one headline number."""
    rows = [p for p in positions if p.label == label]
    low = sum(1 for p in rows if p.confidence == "low")
    return len(rows) - low, low


def _render_by_author(
    positions: List[Position],
    low_coverage: bool,
    role_lookup: Optional[Dict[str, str]],
    affiliation_lookup: Optional[Dict[str, str]],
    max_authors: Optional[int] = None,
    rows_listed: bool = True,
) -> List[str]:
    """One row per author with a classified message, each stance carrying its
    confidence and chunk indices so a name is never shown beside a bare
    "support" / "oppose". Withheld at low coverage: a name next to a label is
    what gets copied into a summary, and the per-side sections still
    show every hit with its excerpt."""
    by_author: Dict[str, List[Position]] = {}
    for pos in positions:
        if pos.label == "no-position":
            continue
        by_author.setdefault(pos.sender, []).append(pos)
    if not by_author:
        return []
    if low_coverage:
        return [
            "## By author\n",
            "_Withheld — coverage too low for per-author labels to be "
            "reliable. "
            + (
                "Check each message listed in the other sections._\n"
                if rows_listed
                else "Read the messages themselves._\n"
            ),
        ]
    out = [f"## By author ({len(by_author)})\n"]
    shown, omitted = _first_authors(sorted(by_author), max_authors)
    for sender in shown:
        entries = by_author[sender]
        # Group by (stance, confidence) in first-seen order, so high and low
        # matches for the same stance stay apart.
        stances: Dict[Tuple[str, str], List[int]] = {}
        for pos in entries:
            if pos.label == "poll" and pos.poll_choice:
                stance = f"poll:{pos.poll_choice}"
            else:
                stance = pos.label
            stances.setdefault((stance, pos.confidence), []).append(pos.chunk_idx)
        parts = [
            f"{stance} ({conf}) [{_chunk_ref(chunks)}]"
            for (stance, conf), chunks in stances.items()
        ]
        attr_bits: List[str] = []
        if role_lookup and sender in role_lookup:
            attr_bits.append(role_lookup[sender])
        if affiliation_lookup and sender in affiliation_lookup:
            attr_bits.append(affiliation_lookup[sender])
        tag = f" ({' · '.join(attr_bits)})" if attr_bits else ""
        n_msgs = entries[0].message_count_in_file
        out.append(
            f"- **{sender}{tag}** — {'; '.join(parts)}  _(in {n_msgs} message(s))_"
        )
    if omitted:
        out.append(_more_authors_line(omitted, max_authors))
    out.append("")
    return out


def _chair_statement_rows(
    statements: List[ChairStatement], affiliation_lookup: Optional[Dict[str, str]]
) -> List[str]:
    out: List[str] = []
    for cs in statements:
        aff = affiliation_lookup.get(cs.sender) if affiliation_lookup else None
        tag_bits = [cs.role]
        if aff:
            tag_bits.append(aff)
        out.append(
            f"- **[{cs.kind}]** **{cs.sender} ({' · '.join(tag_bits)})**  "
            f"[chunk {cs.chunk_idx}]  _matched:_ `{cs.matched_phrase}`"
        )
        out.append(f"  > {cs.excerpt}")
    return out


def _kind_counts(statements: List[ChairStatement]) -> str:
    counts: Dict[str, int] = {}
    for cs in statements:
        counts[cs.kind] = counts.get(cs.kind, 0) + 1
    return ", ".join(f"{n} {kind}" for kind, n in counts.items())


def _rename_lines(
    renamed_from: Optional[str],
    renamed_as: Sequence[Tuple[str, List[ChairStatement]]],
    chair_shown: bool = True,
) -> List[str]:
    """Top-of-output pointers to the threads linked to this one by a renamed
    subject (`New (was: Old)`). `chair_shown` is false when `sections` left the
    chair statements out, so the later thread's are not promised."""
    out: List[str] = []
    for later, _statements in renamed_as:
        listed = (
            "listed below this thread's."
            if chair_shown
            else "not listed here: pass `sections` including `chair`."
        )
        out.append(
            f"> **Renamed as `{later}`** -- a later thread whose subject says it "
            "`(was: …)` this one: a continuation or a split. A call's outcome is "
            f"often posted under a new subject, so its chair statements are {listed}"
        )
    if renamed_from:
        out.append(
            f"> **Renamed from `{renamed_from}`** -- this thread's subject says "
            "it `(was: …)` that one; the earlier traffic, and any call this "
            "concludes, are there (`tally_positions` on that file)."
        )
    if out:
        out.append("")
    return out


def render_tally(  # noqa: PLR0913
    file: str,
    positions: List[Position],
    summary: Dict[str, int],
    role_lookup: Optional[Dict[str, str]] = None,
    affiliation_lookup: Optional[Dict[str, str]] = None,
    chair_statements: Optional[List[ChairStatement]] = None,
    renamed_from: Optional[str] = None,
    renamed_as: Sequence[Tuple[str, List[ChairStatement]]] = (),
    sections: Optional[Collection[str]] = None,
    max_authors: Optional[int] = None,
) -> str:
    """Render the tally as a markdown response. `role_lookup` and
    `affiliation_lookup` map canonical sender names to inline tags
    (e.g. "Chair", "Cloudflare") that get appended to each entry.
    Either or both may be empty; missing entries are silently skipped.
    `renamed_from` and `renamed_as` are the threads linked to this one by a
    renamed subject, the later ones with their own chair statements.
    `sections` (names from `SECTIONS`; None = all) picks which sections follow
    the always-shown header and Summary, and `max_authors` stops each
    per-person list after that many authors; the counts still cover the whole
    thread.
    """

    def want(name: str) -> bool:
        return sections is None or name in sections

    total = len(positions)
    c_count = summary.get("conditional", 0)
    n_count = summary.get("no-position", 0)
    coverage_pct = int(100 * (total - n_count) / total) if total else 0

    out: List[str] = []
    out.append(f"# Position tally: `{file}`\n")
    out.extend(_rename_lines(renamed_from, renamed_as, want("chair")))
    # Banner first when coverage is low — it must be read before the (withheld)
    # numbers so a 0 is never lifted out of context.
    out.extend(
        _coverage_banner(
            total,
            total - n_count,
            coverage_pct,
            want("chair")
            and (bool(chair_statements) or any(st for _, st in renamed_as)),
            sections is None or bool(sections),
        )
    )
    # The chair and poll pointers in the full note name sections that
    # `sections` may have left out.
    if sections is None or set(SECTIONS) <= set(sections):
        lead = (
            "_Best for **surfacing the chair's procedural call** (see Chair "
            "statements) and for **explicit option polls** (`option N` / `#N` / "
            "`I prefer N`). Every row below is a keyword match, not a read of the "
            "message, and carries a confidence tag: verify poll rows against the "
            "messages before quoting a split. "
        )
    else:
        lead = (
            "_Every row here is a keyword match, not a read of the message, "
            "and carries a confidence tag. "
        )
    out.append(
        lead + "The support/oppose tally "
        "matches canonical phrasings (`+1`, `-1`, `I support`, `I object`, "
        "`LGTM`, `DISCUSS`, …) near the start of each message and **misses "
        "prose-form positions** — a thread can be full of clearly-argued "
        "opposition and still tally as no-position. A count is meaningful only "
        "when coverage is high; otherwise read the messages. Never quote a "
        "low-coverage count as the level of support._\n"
    )
    p_count = summary.get("poll", 0)
    polls_below = want("polls")
    out.append("**Summary:**")
    if _is_low_coverage(total, coverage_pct):
        out.append(
            "- Support / Conditional / Oppose: _withheld — coverage too low for "
            "the counts to mean anything (see warning above; read the messages)._"
        )
    else:
        s_high, s_low = _confidence_split(positions, "support")
        o_high, o_low = _confidence_split(positions, "oppose")
        out.append(
            f"- Support: **{s_high}** high confidence, **{s_low}** low confidence"
        )
        out.append(f"- Conditional: **{c_count}**  (yes-but-only-if)")
        out.append(
            f"- Oppose: **{o_high}** high confidence, **{o_low}** low confidence"
        )
    if p_count and _is_low_coverage(total, coverage_pct):
        where = (
            "the voters are listed, without counts, in the Poll choices section "
            "below"
            if polls_below
            else "coverage too low for them to mean anything"
        )
        out.append(f"- Poll choices: _counts withheld — {where}._")
    elif p_count:
        p_low = sum(1 for p in positions if p.label == "poll" and p.confidence == "low")
        low_note = f", {p_low} low confidence" if p_low else ""
        see = " — see Poll choices section below" if polls_below else ""
        out.append(
            f"- Poll choices: **{p_count}**  (`option N` / `#N` / "
            f"`I prefer N` keyword matches{low_note}{see})"
        )
    out.append(
        f"- No-position: **{n_count}**  (the heuristic couldn't classify; "
        "may include technical clarifications, questions, or non-standard "
        "phrasings)"
    )
    out.append(
        f"- **Coverage: {coverage_pct}%** ({total - n_count}/{total} messages classified)"
    )
    out.append("")
    if sections is not None:
        left_out = [name for name in SECTIONS if name not in sections]
        if left_out:
            out.append(
                f"_Partial output: {', '.join(left_out)} left out. Pass `sections` "
                "to include them._\n"
            )

    # Chair statements rendered FIRST when present — they're the
    # load-bearing posts in a contentious thread. A consumer reading
    # top-down sees the chair's procedural declarations before
    # scrolling through hundreds of position rows.
    against = (
        "the per-author tally below"
        if want("authors") or want("positions")
        else "the messages themselves"
    )
    if want("chair") and chair_statements:
        out.append(
            f"## Chair statements ({len(chair_statements)}: "
            f"{_kind_counts(chair_statements)})\n"
        )
        out.append(
            "_Messages from someone tagged as Chair that contain "
            "procedural language (`rough consensus`, `consensus call`, "
            "`WGLC`, `adopting`, `closing this thread`, etc.). These "
            "are the chairs' load-bearing posts — verify the chair's "
            f"declaration against {against} before "
            "relaying their characterisation. Each is typed by its "
            "phrasing, a keyword guess: **call** starts one, **outcome** "
            "declares a result or closes a call, **reminder** is a deadline "
            "nudge or a request to keep to the format or the code of conduct. "
            "Calls and outcomes are listed "
            "first, reminders last._\n"
        )
        out.extend(_chair_statement_rows(chair_statements, affiliation_lookup))
        out.append("")
    for later, statements in renamed_as if want("chair") else ():
        if not statements:
            out.append(
                f"## Chair statements in `{later}` (0)\n\n"
                "_No chair message in that thread matched procedural "
                "language; read it with `read_file_section`._\n"
            )
            continue
        out.append(
            f"## Chair statements in `{later}` ({len(statements)}: "
            f"{_kind_counts(statements)})\n"
        )
        out.append(
            "_From the thread that renames this one's subject; "
            "chunk numbers are that file's._\n"
        )
        out.extend(_chair_statement_rows(statements, affiliation_lookup))
        out.append("")

    def _render_section(label: str, title: str) -> None:
        rows = [p for p in positions if p.label == label]
        if not rows or not want("positions"):
            return
        # At low coverage the aggregate count is withheld in the summary; drop
        # it from the section header too so a quotable number does not leak here
        # while the grounded per-author rows below still show.
        high, low = _confidence_split(positions, label)
        count = (
            ""
            if _is_low_coverage(total, coverage_pct)
            else f" ({high} high, {low} low)" if low else f" ({high})"
        )
        out.append(f"## {title}{count}\n")
        names, omitted = _first_authors([p.sender for p in rows], max_authors)
        shown = set(names)
        for pos in rows:
            if pos.sender not in shown:
                continue
            tag_bits: List[str] = []
            if role_lookup and pos.sender in role_lookup:
                tag_bits.append(role_lookup[pos.sender])
            if affiliation_lookup and pos.sender in affiliation_lookup:
                tag_bits.append(affiliation_lookup[pos.sender])
            tag = f" ({' · '.join(tag_bits)})" if tag_bits else ""
            conf_tag = f" — *{pos.confidence} confidence*" if pos.confidence else ""
            out.append(
                f"- **{pos.sender}{tag}**{conf_tag}  " f"[chunk {pos.chunk_idx}]"
            )
            if pos.excerpt:
                out.append(f"  > {pos.excerpt}")
        if omitted:
            out.append(_more_authors_line(omitted, max_authors))
        out.append("")

    # Poll choices rendered before per-side breakdowns: for an option-poll
    # thread with adequate coverage, the per-option counts are the answer.
    if want("polls"):
        out.extend(
            _render_poll_section(
                positions,
                _is_low_coverage(total, coverage_pct),
                coverage_pct,
                max_authors,
            )
        )

    if want("authors"):
        out.extend(
            _render_by_author(
                positions,
                _is_low_coverage(total, coverage_pct),
                role_lookup,
                affiliation_lookup,
                max_authors,
                want("positions") or want("polls"),
            )
        )

    _render_section("support", "Support")
    _render_section("conditional", "Conditional support")
    _render_section("oppose", "Oppose")

    if n_count and want("unclassified"):
        out.append(f"## No detectable position ({n_count})\n")
        out.append(
            "_The heuristic found no canonical position phrasing in these "
            "messages. They may be technical clarifications, questions, "
            "or stances expressed in non-standard wording. Inspect the "
            "messages directly via `get_chunk_text` if the count above "
            "looks low._\n"
        )
        # Compact: one line per author with their chunk indices, sorted
        # by author for stability.
        by_sender: Dict[str, List[int]] = {}
        for pos in positions:
            if pos.label != "no-position":
                continue
            by_sender.setdefault(pos.sender, []).append(pos.chunk_idx)
        shown_senders, omitted = _first_authors(sorted(by_sender), max_authors)
        for sender in shown_senders:
            chunks = ", ".join(str(i) for i in by_sender[sender])
            out.append(f"- {sender}  [chunks {chunks}]")
        if omitted:
            out.append(_more_authors_line(omitted, max_authors))
        out.append("")

    return "\n".join(out)


def file_supports_tally(relpath: str) -> bool:
    """True for thread / issue / PR files (the ones with `### [N] DATE — …`
    section headers). Used by the MCP tool to refuse gracefully on
    drafts, transcripts, digests, etc. — those don't have a tallyable
    structure.

    PR files qualify on the same terms as issues, and a PR review thread
    is often exactly where positions get stated.
    """
    lower = relpath.lower()
    return lower.startswith(("threads/", "issues/", "pulls/")) and lower.endswith(".md")


def load_people_context(
    cache_dir: str,
) -> Tuple[Dict[str, str], Dict[str, str]]:
    """Parse the WG's people digest into two name→tag dicts.

    Returns (role_by_name, affiliation_by_name). Either map may be
    empty if the digest is missing or has no relevant rows. Used by
    `tally_positions` to enrich each entry with implementer signal at
    the same time it surfaces the count.

    We parse the digest (not the registry) because the MCP server
    doesn't carry a registry — and rebuilding one would walk the IMAP
    cache. The digest is the durable, fast-to-read projection.
    """
    role_by_name: Dict[str, str] = {}
    aff_by_name: Dict[str, str] = {}
    path = digest_path(cache_dir, "people")
    if not os.path.isfile(path):
        return role_by_name, aff_by_name
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except OSError:
        return role_by_name, aff_by_name

    for section in parse_md_tables(text):
        cols_lower = [c.lower() for c in section.columns]
        try:
            name_idx = cols_lower.index("name")
        except ValueError:
            continue
        role_idx = (
            cols_lower.index("roles")
            if "roles" in cols_lower
            else cols_lower.index("role") if "role" in cols_lower else None
        )
        aff_idx = (
            cols_lower.index("affiliation") if "affiliation" in cols_lower else None
        )
        for row in section.rows:
            if name_idx >= len(row):
                continue
            name = row[name_idx].strip()
            if not name:
                continue
            if role_idx is not None and role_idx < len(row):
                role = row[role_idx].strip()
                if role and name not in role_by_name:
                    # First-seen wins (leadership table appears first
                    # and is the most authoritative role source).
                    role_by_name[name] = role
            if aff_idx is not None and aff_idx < len(row):
                aff = row[aff_idx].strip()
                if aff and name not in aff_by_name:
                    aff_by_name[name] = aff
    return role_by_name, aff_by_name


def read_file_text(cache_dir: str, relpath: str) -> Optional[str]:
    """Read a file from the WG cache. Returns None on any failure
    (the MCP tool will surface a user-friendly error).
    """
    path = os.path.realpath(os.path.join(cache_dir, relpath))
    if not path.startswith(os.path.realpath(cache_dir) + os.sep):
        return None
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read()
    except OSError:
        return None
