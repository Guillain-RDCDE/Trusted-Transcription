# Architecture

```
Audio File + cut points
    |
    v
[Chunking] ── nine-minute stream-copied chunks, cap on the chunk not the file,
    |          durations sum to the source, a failed chunk stays visible
    v
[Context window] ── short segments get audio context, boundaries unchanged
    |
    v
[Whisper API / faster-whisper]
    |
    v
TranscriptResult (segments + timestamps + confidence)
    |
    v
[Detectors] ── independent, deterministic, parallel
    |              repetition_loop
    |              silence_hallucination
    |              prompt_echo (markers + vocabulary echo)
    |              temporal_drift
    |              phantom_subtitle
    |              language_switch
    |              completeness
    |              degenerate_output
    |              reference_deficit (opt-in, needs a second transcript)
    |              spelled_out
    |              script_drift
    |              empty_output
    |              trailing_credit
    v
HallucinationFlags (severity + evidence)
    |
    |── no critical flags ──> PASS (auto-deliver)
    |
    |── echo / loop / deficit on a chunk ──> [Targeted re-transcription]
    |                                          that chunk only: no prompt, prompt, split
    |── spelled-out name ──> [Deterministic pass] the spelling overrides the word
    v
[LLM Repair] ── Claude, structured output, anti-aggravation guard
    |              action guard: flagged segments only, confidence >= 0.7, no net loss,
    |              never more than source + margin; a refused action leaves the flag
    |
    |── declined or refused ──> route to human review
    |── repaired ──> apply + re-detect + re-score
    v
[Scoring] ── WER, CER, hallucination rate, cost, words/min
    |
    v
PipelineReport (JSON)
```

## Key design choices

See `docs/adr/` for the reasoning behind each.

1. Two models in series, not one fine-tuned model (ADR 0001)
2. Human stays in the loop on critical flags and declined repairs (ADR 0002)
3. Deterministic detection before probabilistic repair (ADR 0003)
4. Repair pass must not make things worse (ADR 0004)
5. Detection is not enough — stop starving the model (ADR 0005)
6. Repair the broken chunk, never fall back on the whole file (ADR 0006)
7. The repair never returns less than the source, nor much more (ADR 0007)
8. Cap the chunk, never the file (ADR 0008)
9. The spelling is authoritative (ADR 0009)
10. Regenerate from the drift point, keep what the human typed (ADR 0010)
11. Two measures or none, and a judge you know is biased (ADR 0011)

## Integration

The pipeline is exposed three ways:

- **CLI** (`tt run`, `tt detect`, `tt spell`, `tt windows`, `tt chunks`, `tt eval`, `tt bench-report`, `tt cost`) for operators
- **Python API** (`Pipeline().run(audio_path)`) for embedding
- **MCP server** (`tt-mcp`) for AI agent orchestration
