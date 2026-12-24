"""Action guard — what a repair is allowed to do to the transcript.

The repair model proposes; this module decides. Every proposed action
is checked against the transcript and the flags that justified the
call, and refused when it breaks a promise already written down:

* **Scope** (ADR 0003) — only a segment that a critical flag points at
  is open to repair. A flag about the whole file is not evidence
  against the segment it is filed under. One extension: when a flagged
  loop runs over several segments, all of them can be deleted but one.
* **One decision per segment** — contradictory actions on the same
  segment are doubt, and doubt means ``keep``; the least confident of
  several identical ones speaks for them all.
* **One occurrence left** — whatever the actions, every sentence of a
  flagged loop over several segments stays, untouched, at least once.
  Otherwise nothing is done to the loop.
* **Confidence** (ADR 0004) — below ``MIN_CONFIDENCE`` a deletion or a
  replacement is not applied.
* **Loss and over-production** (ADR 0007) — a replacement never drops
  a passage nor grows past the source, and a deletion never removes a
  passage of ``MIN_NET_LOSS_WORDS`` words or more.

A refused action becomes ``keep``: the text is untouched, the flag
stays, and the segment routes to human review.

The loss is measured on the words the flag does not already explain
(`accountable_text`). A loop shrinks to one cycle and a phantom phrase
disappears when repaired: that is the repair, not a loss. Real speech
around them still counts.

Words are what stands between spaces, except in scripts written without
them (Chinese, Japanese, Thai…), where every character counts as one.
"""

from __future__ import annotations

import unicodedata
from collections.abc import Iterator, Sequence

from trusted_transcription.detectors.completeness import CompletenessDetector
from trusted_transcription.detectors.empty_output import EmptyOutputDetector
from trusted_transcription.detectors.loop_guard import DegenerateOutputDetector
from trusted_transcription.detectors.phantom_phrases import patterns_for
from trusted_transcription.detectors.reference_deficit import ReferenceDeficitDetector
from trusted_transcription.detectors.repetition_loop import RepetitionLoopDetector
from trusted_transcription.detectors.silence_hallucination import SilenceHallucinationDetector
from trusted_transcription.models import (
    HallucinationFlag,
    RepairAction,
    RepairResult,
    Severity,
    TranscriptResult,
)
from trusted_transcription.repair.completeness_guard import (
    MIN_NET_LOSS_WORDS,
    lost_passage,
    overproduces,
    words,
)

MIN_CONFIDENCE = 0.7

MIN_CYCLES = 3
"""Consecutive repeats that make a loop; the same count as the
``repetition_loop`` detector. Said twice is speech."""

FILE_LEVEL_DETECTORS = frozenset(
    {
        CompletenessDetector.name,
        DegenerateOutputDetector.name,
        EmptyOutputDetector.name,
        ReferenceDeficitDetector.name,
    }
)
"""They judge the file, or minutes of it, and file the flag under one
segment for want of a better place. That segment may be sound speech."""

SPACELESS_RANGES = (
    (0x0E00, 0x0FFF),  # Thai, Lao, Tibetan
    (0x1000, 0x109F),  # Myanmar
    (0x1780, 0x17FF),  # Khmer
    (0x3040, 0x30FF),  # Hiragana, Katakana
    (0x31F0, 0x31FF),  # Katakana extensions
    (0x3400, 0x4DBF),  # CJK
    (0x4E00, 0x9FFF),
    (0xF900, 0xFAFF),
    (0xFF66, 0xFF9D),  # half-width Katakana
    (0x20000, 0x3FFFF),
)


def repairable_flags(
    transcript: TranscriptResult, flags: list[HallucinationFlag]
) -> list[HallucinationFlag]:
    """The critical flags that accuse an existing segment, not the whole file."""
    return [
        f
        for f in flags
        if f.severity == Severity.CRITICAL
        and f.detector not in FILE_LEVEL_DETECTORS
        and 0 <= f.segment_index < len(transcript.segments)
    ]


def guard_result(
    result: RepairResult, transcript: TranscriptResult, flags: list[HallucinationFlag]
) -> RepairResult:
    """The same result, each refused action downgraded to ``keep`` with the reason.

    What comes out is what may be applied as is, and what gets reported.
    """
    detectors: dict[int, set[str]] = {}
    for flag in repairable_flags(transcript, flags):
        detectors.setdefault(flag.segment_index, set()).add(flag.detector)
    loops = _segment_loops(transcript, detectors)
    in_loop = {i for loop in loops for i in loop}

    proposals: dict[int, list[RepairAction]] = {}
    for action in result.actions:
        proposals.setdefault(action.segment_index, []).append(action)

    refused: dict[int, str] = {}
    edited: set[int] = set()
    for index, actions in proposals.items():
        reason = _refusal(actions, transcript, detectors, in_loop)
        if reason is not None:
            refused[index] = reason
        elif actions[0].action != "keep":
            edited.add(index)

    # Last, on the outcome: whatever each action was allowed on its own.
    for loop in loops:
        if not _one_of_each_stays(loop, edited, transcript):
            refused |= dict.fromkeys(edited.intersection(loop), "nothing would stay of the loop")

    guarded = [
        _refused(a, refused[a.segment_index]) if a.segment_index in refused else a
        for a in result.actions
    ]
    return result.model_copy(
        update={
            "actions": guarded,
            "declined": result.declined or all(a.action == "keep" for a in guarded),
        }
    )


def _refused(action: RepairAction, reason: str) -> RepairAction:
    if action.action == "keep":
        return action
    return action.model_copy(
        update={
            "action": "keep",
            "reasoning": f"{action.action} refused, {reason}. {action.reasoning}".strip(),
        }
    )


def _same_text(text: str) -> str:
    """Two segments repeat each other when only case and spacing differ."""
    return " ".join(text.lower().split())


def _segment_loops(transcript: TranscriptResult, detectors: dict[int, set[str]]) -> list[range]:
    """The flagged loops that run over several segments, one cycle after another."""
    flagged = {i for i, names in detectors.items() if RepetitionLoopDetector.name in names}
    if not flagged:
        return []
    texts = [_same_text(seg.text) for seg in transcript.segments]
    return [
        range(start, end)
        for start, _, end in _find_loops(texts, MIN_CYCLES)
        if not flagged.isdisjoint(range(start, end))
    ]


def _one_of_each_stays(loop: range, edited: set[int], transcript: TranscriptResult) -> bool:
    """Every sentence of the loop survives as it was, phantom phrases aside."""
    before = {_same_text(transcript.segments[i].text) for i in loop}
    after = {_same_text(transcript.segments[i].text) for i in loop if i not in edited}
    return all(not _fold(_without_phantoms(text)) for text in before - after)


def _refusal(
    actions: list[RepairAction],
    transcript: TranscriptResult,
    detectors: dict[int, set[str]],
    in_loop: set[int],
) -> str | None:
    """Why what is proposed for one segment must not be applied, or None."""
    if len({(a.action, a.repaired_text if a.action == "replace" else "") for a in actions}) > 1:
        return "contradictory actions on this segment"
    action = min(actions, key=lambda a: a.confidence)
    if action.action == "keep":
        return None
    is_repeat = action.action == "delete" and action.segment_index in in_loop
    if action.segment_index not in detectors and not is_repeat:
        return "segment not flagged"
    if action.confidence < MIN_CONFIDENCE:
        return f"confidence {action.confidence:.2f} under {MIN_CONFIDENCE}"
    if is_repeat:
        return None  # nothing is lost as long as another occurrence stays

    source = transcript.segments[action.segment_index].text
    accountable = accountable_text(source, detectors[action.segment_index])

    if action.action == "delete":
        # A deletion says openly that the whole segment is fabricated, so
        # the ratio, always zero here, means nothing: only the size does.
        lost = len(words(accountable))
        return f"{lost} words lost" if lost >= MIN_NET_LOSS_WORDS else None

    replacement = space_out(action.repaired_text)
    if not _fold(replacement):
        return "empty replacement"
    if overproduces(accountable, replacement):
        return "more words than the source can justify"
    swallowed, report = lost_passage(accountable, replacement)
    if swallowed:
        return f"passage lost, {report.output_words} words for {report.source_words}"
    return None


def accountable_text(source: str, detectors: set[str]) -> str:
    """The part of a flagged segment that a repair has to account for.

    ``detectors`` names what flagged the segment. Without a detector
    that explains the loss, the whole source is accountable.
    """
    text = source
    if SilenceHallucinationDetector.name in detectors:
        text = _without_phantoms(text)
    text = space_out(text)
    if RepetitionLoopDetector.name in detectors:
        text = collapse_loops(text)
    if text == source:
        return source
    return " ".join(w for w in words(text) if _fold(w))


def _without_phantoms(text: str) -> str:
    for pattern in patterns_for(None):
        text = pattern.sub(" ", text)
    return text


def space_out(text: str) -> str:
    """Put a space before every character of a script written without spaces.

    Counting words on such a text would see one word per sentence. Text
    in other scripts comes back unchanged.
    """
    out: list[str] = []
    after_spaceless = False
    for char in text:
        if char.isalnum():
            spaceless = any(low <= ord(char) <= high for low, high in SPACELESS_RANGES)
            if spaceless or after_spaceless:
                out.append(" ")
            after_spaceless = spaceless
        out.append(char)
    return "".join(out)


def _fold(word: str) -> str:
    """Lower case, without the punctuation around the word.

    What is inside stays ("1,5" is not "15"), and so do the signs that are
    read aloud ("20 %" is not "20 €"), the accents and the combining marks,
    which are the vowels of several scripts.
    """
    folded = unicodedata.normalize("NFC", word.lower())
    spoken = [i for i, c in enumerate(folded) if _is_spoken(c)]
    return folded[spoken[0] : spoken[-1] + 1] if spoken else ""


def _is_spoken(char: str) -> bool:
    return (
        char.isalnum()
        or char in "%‰°"
        or unicodedata.category(char)[:1] == "M"
        or (unicodedata.category(char) in ("Sc", "Sm"))
    )


def collapse_loops(text: str, min_cycles: int = MIN_CYCLES) -> str:
    """Reduce every back-to-back loop to one cycle.

    Only consecutive repeats collapse: a formula that comes back once
    per room, with speech in between, is left alone. Case and
    punctuation are ignored when comparing.
    """
    tokens = [w for w in words(text) if _fold(w)]
    while True:
        kept: list[str] = []
        position = 0
        for start, size, end in _find_loops([_fold(t) for t in tokens], min_cycles):
            kept.extend(tokens[position : start + size])
            position = end
        if position == 0:
            return " ".join(tokens)
        tokens = kept + tokens[position:]  # a loop inside a loop: go again


def _find_loops(keys: Sequence[str], min_cycles: int) -> Iterator[tuple[int, int, int]]:
    """Back-to-back repeats as ``(start, cycle size, end)``, left to right."""
    n = len(keys)
    # A cycle can only end where its first key comes back.
    comes_back = [n] * n
    seen: dict[str, int] = {}
    for i in range(n - 1, -1, -1):
        comes_back[i] = seen.get(keys[i], n)
        seen[keys[i]] = i

    i = 0
    while i < n:
        found = None
        back = comes_back[i]
        while found is None and i + (back - i) * min_cycles <= n:
            size, end = back - i, back
            while end < n and keys[end] == keys[end - size]:
                end += 1
            cycles = (end - i) // size
            if cycles >= min_cycles:
                # A loop cut off by the end of the text includes its tail;
                # elsewhere a partial cycle may be the start of real speech.
                found = (i, size, end if end == n else i + cycles * size)
            else:
                back = comes_back[back]
        if found is None:
            i += 1
        else:
            yield found
            i = found[2]
