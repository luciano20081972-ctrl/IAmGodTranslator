# Offline Chinese-to-English translation benchmark

The [existing translation quality suite](../../TRANSLATION_QUALITY.md#offline-quality-exercise) exercises prompt guidance, token reservations, provider response handling with a mock, and review-edition storage. This benchmark compares translations saved as local files. It has no provider clients, server connections, edition operations, or runtime dependencies beyond Python 3.12.

[Tide Gate v1](tide-gate-v1.json) includes three original synthetic chapters with paragraph-aligned English references and Chinese source notes. The first two test restrained dialogue, explicit negation, and recurring names or objects. The 28-paragraph third chapter adds events and checks near the start, middle and end. It exercises truncation within a longer chapter and leaves context-window performance unmeasured. The references are reviewable examples of faithful renderings. Bilingual reviewers can accept other wording. Keep the original benchmark revision alongside its reports. When updating passages, glossary, references or diagnostics, use a new benchmark ID and a fresh comparison.

## Prepare and compare

Run from `IAmGodTranslator_Render_Deploy`. The two hashes are SHA-256 of canonical UTF-8 JSON with sorted keys and compact separators. The benchmark hash covers the whole dataset. The protocol hash covers the shared instructions, source paragraphs and preferred glossary. Prepare keeps English references and check phrases out of the model-facing input.

```sh
python tools/translation_evaluation.py prepare --output tide-gate-inputs.json
python tools/qa_translation_evaluation.py
python tools/translation_evaluation.py evaluate luna.json four-o-mini.json higher-quality.json qwen.json --output comparison.md
python tools/translation_evaluation.py evaluate luna.json four-o-mini.json higher-quality.json qwen.json --format json --output comparison.json
```

Use any subset of saved runs. The command refuses to overwrite existing output files. No translation calls are needed to run the benchmark or its regression controls.

For a **future owner-approved comparison**, choose the exact GPT-6 Luna, GPT-4o mini, higher-quality hosted and local Qwen model identifiers that are available. Get separate approval for any paid runs and their total budget. Send the exact `prompt` field prepared for each passage. Each prompt contains the shared instructions, preferred glossary and only the current chapter. Use a fresh context for each case. Pin model revisions or record the exact version information the runtime exposes. Record effective decoding settings, output limits, retries and any runtime-specific prompt wrapper. For a local runtime, record the checkpoint, quantization, hardware and tokenizer revision. Use a separate comparison and a distinct protocol for a different prompt, split-chapter strategy or history policy.

Copy both hashes from the prepared inputs. Store a JSON file for each run, with this structure. The output text and measurements below are illustrative.

```json
{
  "schema_version": 1,
  "run_id": "luna-session-1",
  "model": "gpt-6-luna",
  "model_revision": "record the resolved provider model revision",
  "engine": "record provider or local inference runtime and version",
  "settings": "record exact decoding, limits, retries and prompt assembly",
  "benchmark_sha256": "copy benchmark_sha256 from prepare",
  "protocol_sha256": "copy protocol_sha256 from prepare",
  "outputs": [
    {
      "passage_id": "gate-01",
      "status": "partial",
      "text": "The rain was nearly over.\n\nAn Ning waited.",
      "elapsed_seconds": 1.25,
      "cost_usd": "0.000100",
      "cost_basis": "estimate"
    },
    {"passage_id": "gate-02", "status": "failed", "elapsed_seconds": 3.4}
  ]
}
```

- Set `status` to `complete` when the capture completed, `partial` when only some response text was received, or `failed` when there is no text to review. A completed capture can still omit parts of the chapter. A passage with no entry is reported as `missing`. Keep failed or truncated attempts in the review record.
- Measure elapsed wall seconds per case with a consistent start and end across models. Include retries if they belong to that measurement window and record that choice in `settings`. The reported sum is a subtotal of per-case timings. It does not represent overall elapsed time for parallel jobs.
- Supply `cost_usd` as an exact decimal string plus `cost_basis` as `reported` for recorded usage charges or `estimate` for an estimate. Keep the pricing date, usage, assumptions and rate source in the private run notes. A locally hosted model with unknown cost should leave the fields absent. Supply explicit zero only when zero is known for the stated accounting scope. The report separates bases and includes measured coverage across all expected passages.
- The hashes identify the declared benchmark and protocol. They cannot verify what an external runtime actually received. Keep prompt and settings records for review.

## Read the comparative report

The Markdown report gives a compact comparison of status, paragraph counts, diagnostics, durations, cost coverage and cross-chapter terminology. JSON includes the matched phrases and output paragraph positions. Matching is case-insensitive and normalizes Unicode, curly apostrophes and whitespace. Paragraph counts use blank lines. Identical repeated output paragraphs are flagged for review.

- **Expected phrase unconfirmed** means the listed renderings were absent. Check the source for a valid paraphrase or a real omission.
- **Possible negation inversion** and **possible invention** mean a known conflicting phrase appeared. A correct phrase elsewhere does not erase a contradictory hit. Confirm the surrounding context.
- **Known terminology drift** means a listed alternate appeared in a shared term's chapters, even if the preferred form also appeared. A missing preferred spelling or missing chapter makes consistency unconfirmed.
- Unknown inventions, omissions, reorderings, changes of speaker, lost irony and valid paraphrases need a human review. The evaluator produces no literary score or model ranking.

## Human literary review rubric

Have bilingual reviewers receive the original and candidate text under anonymous labels. Use one stable anonymous label per run across chapters and keep the model, cost, speed and diagnostic reports hidden during the first pass. Shuffle presentation order, record the order and keep the label key separate. Read the English once for voice and flow, then compare paragraph by paragraph with the Chinese. Consult the English reference and glossary during the fidelity review. A second independent reviewer can document disagreements before the key is revealed. Label a single-reviewer result as such.

Use **3** for faithful or strong, **2** for a localized issue that preserves the passage, **1** for a material issue, and **0** for absent, misleading, or unreadable evidence in that dimension. Use **N/A** when a dimension does not apply and **Unreviewed** when no judgment was made. Record negation inversions, missing plot events, invented events and speaker switches individually, even if the prose scores well elsewhere.

| Dimension | What to check |
| --- | --- |
| Semantic fidelity | Events, agency, relationships, chronology, modality, quantities and negation match the original. |
| Omissions and inventions | Match every meaning-bearing beat and identify unsupported additions. Cite exact source paragraph numbers for disputed material. |
| Character names and glossary | Check recurring names, roles, objects and places against the glossary. Explain deliberate exceptions and distinguish harmless phrasing variations. |
| Dialogue | Check who says each line, the character's intent, register, indirect answers and the distinction between spoken and unspoken material. |
| Paragraph preservation | Compare order, paragraph breaks and dialogue placement. Identify merges, duplication or skipped sections. |
| Literary readability | Read for natural English, narrative voice, rhythm and sentence flow. Record whether fluency comes at a fidelity cost. |
| Long-chapter completeness | Read the middle and ending as well as the opening. Confirm late events and transitions, and check for repeated passages. |
| Cross-chapter consistency | Compare names, references to earlier events, object identity and character voice across the same anonymous run. |

Suggested review record

```text
Benchmark SHA / protocol SHA:
Reviewer / language qualifications:
Anonymous run label / chapter / presentation order:
Dimension / 0–3, N/A, or Unreviewed:
Source paragraph(s) / candidate paragraph(s):
Observed error or acceptable paraphrase:
Severity and effect on meaning:
Agreed result or unresolved reviewer disagreement:
```

After unblinding, attach the human records to the comparative report and present quality tradeoffs next to measured cost and time. Keep the human ratings separate from deterministic phrase hits. An AI-generated judgment can suggest passages for a reviewer to inspect. It does not establish acceptance. The offline fixtures contain authored reference controls and deliberate errors. They provide no evidence about the relative quality of hosted or local models.
