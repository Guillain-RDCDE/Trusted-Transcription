"""What the repair model may do to a transcript, end to end and offline.

Each case runs the whole pipeline on a fixed transcript, with a fake
client that replies whatever the test says.
"""

from __future__ import annotations

import itertools
import json
import random
import types
from typing import Any

import pytest

from trusted_transcription.mcp_server import handle_tool_call
from trusted_transcription.models import PipelineReport, Segment, Severity, TranscriptResult
from trusted_transcription.pipeline import Pipeline
from trusted_transcription.repair.action_guard import (
    FILE_LEVEL_DETECTORS,
    accountable_text,
    collapse_loops,
)
from trusted_transcription.repair.llm_repair import LLMRepairer

PHANTOM = "Thank you for watching."
DOOR = "La porte est fermée à clé ce matin."
SHUTTERS = "Les volets sont clos."
SENTENCE = "Il n'est pas venu."
# Distinct made-up words: a long passage no detector has a reason to flag.
_letters = random.Random(12)  # noqa: S311 - test data, not a secret
PASSAGE = " ".join("".join(_letters.choices("abcdefghilmnoprstuv", k=8)) for _ in range(150))


class FakeClient:
    """Replies with each item of ``replies`` in turn, then repeats the last one."""

    def __init__(self, *replies: Any) -> None:
        self.replies = list(replies)
        self.calls = 0
        self.messages = self

    def create(self, **kwargs: Any) -> Any:
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        text = reply if isinstance(reply, str) else json.dumps(reply)
        return types.SimpleNamespace(
            content=[types.SimpleNamespace(type="text", text=text)],
            usage=types.SimpleNamespace(input_tokens=1000, output_tokens=0),
        )


def item(index: Any, action: str, text: str = "", confidence: Any = 0.9) -> dict[str, Any]:
    return {
        "segment_index": index,
        "action": action,
        "repaired_text": text,
        "confidence": confidence,
        "reasoning": "test",
    }


def run(
    texts: list[str], *replies: Any, confidence: dict[int, float] | None = None, **metadata: Any
) -> tuple[PipelineReport, FakeClient]:
    """Run the pipeline on ``texts``, one segment each, at a normal speech rate."""
    confidence = confidence or {}
    segments, start = [], 0.0
    for i, text in enumerate(texts):
        end = start + max(2.0, len(text.split()) / 2.5)
        segments.append(Segment(start=start, end=end, text=text, confidence=confidence.get(i)))
        start = end
    transcript = TranscriptResult(
        segments=segments, metadata={"audio_duration_sec": start, **metadata}
    )
    client = FakeClient(*replies)
    pipeline = Pipeline(repairer=LLMRepairer(client=client))  # type: ignore[arg-type]
    pipeline.transcribe = lambda audio_path: transcript  # type: ignore[method-assign]
    return pipeline.run("a.mp3"), client


def texts_of(report: PipelineReport) -> list[str]:
    return [s.text for s in report.transcript.segments]


ROOM = [DOOR, PHANTOM, SHUTTERS]


class TestScope:
    def test_flagged_segment_is_deleted(self) -> None:
        report, client = run(ROOM, [item(1, "delete")])
        assert texts_of(report) == [DOOR, SHUTTERS]
        assert client.calls == 1

    @pytest.mark.parametrize("action", ["delete", "replace"])
    @pytest.mark.parametrize("index", [2, -1, -2, 9])
    def test_unflagged_or_invalid_index_is_refused(self, index: int, action: str) -> None:
        """-2 is the flagged segment counted from the end: still not an index."""
        report, client = run(ROOM, [item(index, action, "Les volets sont ouverts.")])
        assert texts_of(report) == ROOM
        assert client.calls == 1
        assert report.repairs is not None
        assert report.repairs.declined
        assert "not flagged" in report.repairs.actions[0].reasoning

    def test_a_refused_action_does_not_sink_the_others(self) -> None:
        report, _ = run(ROOM, [item(1, "delete"), item(2, "delete")])
        assert texts_of(report) == [DOOR, SHUTTERS]
        assert report.repairs is not None
        assert [a.action for a in report.repairs.actions] == ["delete", "keep"]

    def test_file_without_segments_has_nothing_to_repair(self) -> None:
        """``empty_output`` flags segment 0 of a transcript that has none."""
        transcript = TranscriptResult(segments=[], metadata={"audio_duration_sec": 300})
        client = FakeClient([item(0, "delete")])
        pipeline = Pipeline(repairer=LLMRepairer(client=client))  # type: ignore[arg-type]
        pipeline.transcribe = lambda audio_path: transcript  # type: ignore[method-assign]
        report = pipeline.run("a.mp3")
        assert [f.detector for f in report.transcript.flags] == ["empty_output"]
        assert client.calls == 0


class TestFileLevelFlags:
    @pytest.mark.parametrize("action", ["delete", "replace"])
    def test_low_coverage_does_not_open_segment_zero(self, action: str) -> None:
        texts = [" ".join(PASSAGE.split()[:49]), SHUTTERS]
        report, client = run(texts, [item(0, action, PASSAGE[:300])], audio_duration_sec=600)
        assert "completeness" in {f.detector for f in report.initial_flags}
        assert texts_of(report) == texts
        assert client.calls == 0  # no segment is accused: nothing to ask the model

    def test_a_loop_elsewhere_does_not_open_segment_zero(self) -> None:
        reply = [item(0, "delete"), item(1, "replace", "Console.")]
        report, _ = run([DOOR, "console " * 1000], reply)
        assert ("degenerate_output", 0) in {
            (f.detector, f.segment_index) for f in report.initial_flags
        }
        assert texts_of(report) == [DOOR, "Console."]


class TestContradiction:
    @pytest.mark.parametrize(
        "reply",
        [
            [item(1, "keep"), item(1, "delete")],
            [item(1, "delete"), item(1, "replace", "Bonjour.")],
            [item(1, "replace", "Un."), item(1, "replace", "Deux.")],
        ],
    )
    def test_segment_is_kept(self, reply: list[dict[str, Any]]) -> None:
        report, _ = run(ROOM, reply)
        assert texts_of(report) == ROOM
        assert report.repairs is not None
        assert report.repairs.declined
        assert "contradictory" in report.repairs.actions[1].reasoning

    def test_saying_it_twice_is_not_a_contradiction(self) -> None:
        report, _ = run(ROOM, [item(1, "delete"), item(1, "delete", confidence=0.8)])
        assert texts_of(report) == [DOOR, SHUTTERS]

    def test_the_least_confident_answer_speaks_for_all(self) -> None:
        report, _ = run(ROOM, [item(1, "delete"), item(1, "delete", confidence=0.5)])
        assert texts_of(report) == ROOM
        assert report.repairs is not None
        assert [a.action for a in report.repairs.actions] == ["keep", "keep"]


class TestConfidence:
    @pytest.mark.parametrize("action", ["delete", "replace"])
    def test_same_threshold_for_both_actions(self, action: str) -> None:
        fix = "" if action == "delete" else "Les murs sont blancs."
        report, _ = run(ROOM, [item(1, action, fix, confidence=0.69)])
        assert texts_of(report) == ROOM
        assert report.repairs is not None
        assert report.repairs.declined
        report, _ = run(ROOM, [item(1, action, fix, confidence=0.7)])
        assert texts_of(report) != ROOM


class TestMalformedReply:
    @pytest.mark.parametrize(
        "bad",
        [
            [item(1, "delete", confidence=1.2)],
            [item(1, "delete", confidence="high")],
            [item(1, "delete", confidence=None)],
            [item(1, "remove")],
            [item("one", "delete")],
            ["delete"],
            [{"action": "delete"}],
            "not json",
        ],
    )
    def test_retried_then_declined(self, bad: Any) -> None:
        report, client = run(ROOM, bad)
        assert client.calls == 3
        assert texts_of(report) == ROOM
        assert report.repairs is not None
        assert report.repairs.declined
        assert report.cost_usd == pytest.approx(3 * 0.005)

        report, client = run(ROOM, bad, [item(1, "delete")])
        assert client.calls == 2
        assert texts_of(report) == [DOOR, SHUTTERS]
        assert report.cost_usd == pytest.approx(2 * 0.005)


class TestLoss:
    @pytest.mark.parametrize("kept_words", [0, 5, 80])
    def test_swallowed_passage_is_refused(self, kept_words: int) -> None:
        source = f"{PASSAGE} {PHANTOM}"
        kept = " ".join(PASSAGE.split()[:kept_words])
        report, _ = run([source, SHUTTERS], [item(0, "replace", kept)])
        assert texts_of(report) == [source, SHUTTERS]

    def test_deleting_a_passage_is_refused(self) -> None:
        source = f"{PASSAGE} {PHANTOM}"
        report, _ = run([source, SHUTTERS], [item(0, "delete")])
        assert texts_of(report) == [source, SHUTTERS]
        assert report.scores["critical_flags"] == 1

    def test_short_segment_is_covered_too(self) -> None:
        source = f"{DOOR} {PHANTOM}"
        report, _ = run([source, SHUTTERS], [item(0, "replace", "La porte.")])
        assert texts_of(report) == [source, SHUTTERS]

    @pytest.mark.parametrize("speech", [DOOR, SHUTTERS, PASSAGE])
    def test_removing_only_the_phantom_phrase_is_a_repair(self, speech: str) -> None:
        report, _ = run([f"{speech} {PHANTOM}", "Fin."], [item(0, "replace", speech)])
        assert texts_of(report) == [speech, "Fin."]
        assert report.scores["critical_flags"] == 0

    @pytest.mark.parametrize(
        "speech",
        [
            "门今天早上锁着窗户关着墙壁是白色的房间里没有人" * 3,
            "ドアは今朝から鍵がかかっていて窓も閉まっています" * 3,
            "ประตูถูกล็อคเมื่อเช้านี้และหน้าต่างปิดอยู่ผนังเป็นสีขาว" * 3,
        ],
    )
    def test_scripts_without_spaces(self, speech: str) -> None:
        source = f"{speech} {PHANTOM}"
        for refused in (item(0, "delete"), item(0, "replace", speech[:8])):
            report, _ = run([source, SHUTTERS], [refused])
            assert texts_of(report) == [source, SHUTTERS]
        report, _ = run([source, SHUTTERS], [item(0, "replace", speech)])
        assert texts_of(report) == [speech, SHUTTERS]


class TestLoop:
    LOOP = " ".join([SENTENCE] * 60)

    def test_loop_is_replaced_by_one_cycle(self) -> None:
        report, _ = run([DOOR, self.LOOP], [item(1, "replace", SENTENCE)])
        assert texts_of(report) == [DOOR, SENTENCE]
        assert report.scores["critical_flags"] == 0

    def test_loop_is_deleted(self) -> None:
        report, _ = run([DOOR, self.LOOP], [item(1, "delete")])
        assert texts_of(report) == [DOOR]

    def test_one_word_loop(self) -> None:
        report, _ = run(["console " * 1000, DOOR], [item(0, "replace", "Console.")])
        assert texts_of(report) == ["Console.", DOOR]

    def test_a_loop_does_not_justify_as_many_words(self) -> None:
        report, _ = run([DOOR, self.LOOP], [item(1, "replace", PASSAGE)])
        assert texts_of(report) == [DOOR, self.LOOP]

    def test_loop_over_several_segments(self) -> None:
        texts = [DOOR, *[SENTENCE] * 30, SHUTTERS]
        report, _ = run(texts, [item(i, "delete") for i in range(2, 31)])
        assert texts_of(report) == [DOOR, SENTENCE, SHUTTERS]
        # Any occurrence can be the one that stays.
        report, _ = run(texts, [item(i, "delete") for i in range(1, 30)])
        assert texts_of(report) == [DOOR, SENTENCE, SHUTTERS]

    @pytest.mark.parametrize("first", ["delete", "replace"])
    def test_nothing_is_done_when_no_occurrence_would_stay(self, first: str) -> None:
        texts = [DOOR, *[SENTENCE] * 4, SHUTTERS]
        reply = [item(1, first, "Il est venu."), *(item(i, "delete") for i in (2, 3, 4))]
        report, _ = run(texts, reply)
        assert texts_of(report) == texts
        assert report.repairs is not None
        assert report.repairs.declined
        # The first one on near-silent audio does not make the sentence a phantom.
        report, _ = run(texts, reply, confidence={1: 0.001})
        assert "silence_hallucination" in {f.detector for f in report.initial_flags}
        assert texts_of(report) == texts

    @pytest.mark.parametrize(
        "texts",
        [
            ["Le mur mesure 1,5 mètre.", "Le mur mesure 15 mètre.", "Le mur mesure 1.5 mètre."],
            ["La remise vaut 20 %.", "La remise vaut 20 €.", "La remise vaut 20 $."],
        ],
    )
    def test_texts_that_differ_by_a_sign_are_not_repeats(self, texts: list[str]) -> None:
        report, _ = run([*texts, DOOR], [item(1, "delete"), item(2, "delete")])
        assert "repetition_loop" in {f.detector for f in report.initial_flags}
        assert texts_of(report) == [*texts, DOOR]

    def test_loop_of_two_segments(self) -> None:
        pair = ["Il n'est pas venu.", "Je ne sais pas."]
        report, _ = run([DOOR, *pair * 6], [item(i, "delete") for i in range(3, 13)])
        assert texts_of(report) == [DOOR, *pair]

    def test_repeats_can_only_be_deleted_and_only_when_flagged(self) -> None:
        texts = [DOOR, *[SENTENCE] * 4, SHUTTERS]
        report, _ = run(texts, [item(2, "replace", "Il est venu."), item(5, "delete")])
        assert texts_of(report) == texts
        silent = ["Oui.", "Oui.", "Oui.", "Oui.", PHANTOM]  # too short for the detector
        report, _ = run(silent, [item(2, "delete")])
        assert texts_of(report) == silent

    @pytest.mark.parametrize(
        "phantom", [PHANTOM, "Sous-titres réalisés par la communauté d'Amara.org"]
    )
    def test_phantom_repeated_over_segments_goes_entirely(self, phantom: str) -> None:
        report, _ = run([DOOR, *[phantom] * 4], [item(i, "delete") for i in range(1, 5)])
        assert texts_of(report) == [DOOR]

    def test_speech_before_the_loop_still_counts(self) -> None:
        source = f"{PASSAGE} {self.LOOP}"
        report, _ = run([source, DOOR], [item(0, "replace", SENTENCE)])
        assert texts_of(report) == [source, DOOR]
        report, _ = run([source, DOOR], [item(0, "delete")])
        assert texts_of(report) == [source, DOOR]
        report, _ = run([source, DOOR], [item(0, "replace", f"{PASSAGE} {SENTENCE}")])
        assert texts_of(report) == [f"{PASSAGE} {SENTENCE}", DOOR]

    def test_a_loop_flag_does_not_excuse_the_loss_of_a_refrain(self) -> None:
        """A formula said once per room raises the flag, and is not a loop."""
        words = PASSAGE.split()
        rooms = [" ".join(words[i : i + 20]) for i in range(0, 80, 20)]
        source = " ".join(f"{room} rien à signaler ici." for room in rooms)
        report, _ = run([source, DOOR], [item(0, "replace", rooms[0])])
        assert [f.detector for f in report.initial_flags] == ["repetition_loop"]
        assert texts_of(report) == [source, DOOR]

    def test_exception_needs_the_flag(self) -> None:
        assert accountable_text(self.LOOP, {"temporal_drift"}) == self.LOOP
        assert accountable_text(self.LOOP, {"repetition_loop"}) == SENTENCE
        assert accountable_text("没有人。" * 5, {"repetition_loop"}) == "没 有 人。"

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("très très bien", "très très bien"),
            ("non, Non. NON ! ensuite", "non, ensuite"),
            ("1,5 15 1.5", "1,5 15 1.5"),
            ("20 % 20 € 20 $", "20 % 20 € 20 $"),
            ("a b a b a b a", "a b"),  # cut off by the end of the text
            ("a b a b a b a c", "a b a c"),  # real speech may start on the same word
            ("a a a b a a a b a a a b", "a b"),
            ("का कि की के बंद", "का कि की के बंद"),  # the vowel is a combining mark
            ("la là la", "la là la"),
            ("没有人没有人没有人", "没有人没有人没有人"),  # one word until spaced out
            ("", ""),
        ],
    )
    def test_collapse(self, text: str, expected: str) -> None:
        assert collapse_loops(text) == expected


class TestInvariantAtRandom:
    SENTENCES = (
        *(SENTENCE, "Il n'est pas venu", "Je ne sais pas.", DOOR, "Oui.", PHANTOM),
        *("Le mur mesure 1,5 mètre.", "Le mur mesure 15 mètre."),
        *("La remise vaut 20 %.", "La remise vaut 20 €."),
    )

    def random_case(self, rng: random.Random) -> tuple[list[str], list[dict[str, Any]]]:
        texts: list[str] = []
        for _ in range(rng.randint(1, 4)):
            cycle = rng.choices(self.SENTENCES, k=rng.choice([1, 1, 2, 3]))
            texts += cycle * rng.choice([1, 2, 3, 4, 7])
        deletes = rng.choice([0.5, 0.9, 1.0])  # some replies want everything gone
        reply = [
            item(
                index,
                "delete" if rng.random() < deletes else rng.choice(["replace", "keep"]),
                rng.choice(self.SENTENCES),
                0.9 if rng.random() < deletes else 0.5,
            )
            for index in range(-1, len(texts) + 1)
            for _ in range(1 if rng.random() < deletes else rng.choice([0, 2]))
        ]
        return texts, reply

    @pytest.mark.parametrize("seed", range(500))
    def test_no_sentence_disappears_through_the_loop_exemption(self, seed: int) -> None:
        rng = random.Random(seed)  # noqa: S311 - test data, not a secret
        texts, reply = self.random_case(rng)
        silent = {i: 0.001 for i in range(len(texts)) if rng.random() < 0.1}
        report, _ = run(texts, reply, confidence=silent)

        actions = report.repairs.actions if report.repairs else []
        deleted = {a.segment_index for a in actions if a.action == "delete"}
        replaced = {a.segment_index: a.repaired_text for a in actions if a.action == "replace"}
        flags = [f for f in report.initial_flags if f.severity == Severity.CRITICAL]
        accused = {f.segment_index for f in flags if f.detector not in FILE_LEVEL_DETECTORS}
        looped = {f.segment_index for f in flags if f.detector == "repetition_loop"}

        # The report says what was done, no more and no less.
        done = [replaced.get(i, t) for i, t in enumerate(texts) if i not in deleted]
        assert texts_of(report) == done
        assert set(replaced) <= accused

        untouched = {t for i, t in enumerate(texts) if i not in deleted | set(replaced)}
        for text in set(texts) - untouched - {PHANTOM}:
            # Gone everywhere: then every occurrence was accused on its own.
            assert {i for i, t in enumerate(texts) if t == text} <= accused
        start = 0
        for text, group in itertools.groupby(texts):
            same = range(start, start + len(list(group)))
            start = same.stop
            if len(same) >= 3 and text != PHANTOM and looped.intersection(same):
                assert text in untouched


class TestAfterTheRepair:
    def test_flags_and_scores_describe_the_repaired_transcript(self) -> None:
        texts = [PHANTOM, DOOR, PHANTOM, SHUTTERS]
        report, _ = run(texts, [item(0, "delete"), item(2, "keep")])
        assert texts_of(report) == [DOOR, PHANTOM, SHUTTERS]
        assert [f.segment_index for f in report.transcript.flags] == [1]
        assert report.scores["critical_flags"] == 1
        assert report.scores["hallucination_rate"] == pytest.approx(1 / 3, abs=1e-4)
        assert [f.segment_index for f in report.initial_flags] == [0, 2]


class TestMcpRepair:
    def test_the_tool_returns_guarded_actions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = FakeClient([item(1, "delete"), item(2, "delete")])
        monkeypatch.setattr(
            "trusted_transcription.mcp_server.LLMRepairer",
            lambda: LLMRepairer(client=client),  # type: ignore[arg-type]
        )
        segments = [Segment(start=i, end=i + 1, text=t) for i, t in enumerate(ROOM)]
        transcript = TranscriptResult(segments=segments)
        transcript.flags = Pipeline().detect_only(transcript)
        out = handle_tool_call("repair", {"transcript_json": transcript.model_dump_json()})
        assert [a["action"] for a in out["actions"]] == ["delete", "keep"]


class TestWithoutApiClient:
    @pytest.fixture(autouse=True)
    def no_client(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def missing(self: LLMRepairer) -> None:
            raise ModuleNotFoundError("API client not installed")

        monkeypatch.setattr(LLMRepairer, "__init__", missing)

    def test_detection_works(self) -> None:
        transcript = TranscriptResult(segments=[Segment(start=0, end=2, text=PHANTOM)])
        assert [f.segment_index for f in Pipeline().detect_only(transcript)] == [0]
        out = handle_tool_call(
            "detect_hallucinations", {"transcript_json": transcript.model_dump_json()}
        )
        assert out["count"] == 1

    def test_run_without_repair_works(self) -> None:
        pipeline = Pipeline(repair_enabled=False)
        transcript = TranscriptResult(segments=[Segment(start=0, end=2, text=PHANTOM)])
        pipeline.transcribe = lambda audio_path: transcript  # type: ignore[method-assign]
        assert pipeline.run("a.mp3").scores["critical_flags"] == 1

    def test_run_with_repair_fails_before_the_engine_is_paid(self) -> None:
        pipeline = Pipeline()
        calls: list[Any] = []
        pipeline.transcribe = calls.append  # type: ignore[assignment,method-assign]
        with pytest.raises(ModuleNotFoundError):
            pipeline.run("a.mp3")
        assert calls == []
