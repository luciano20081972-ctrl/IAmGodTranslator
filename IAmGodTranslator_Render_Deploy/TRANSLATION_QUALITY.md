# Translation quality and retranslation

## Workflow

1. As a translator or administrator, open a novel and select **Retranslate**. The workspace starts with **Specific chapters** and **Only untranslated** off.
2. Enter a comma-separated selection such as `1,3,7-12`, or choose **Entire novel (review editions)**. The latter selects all chapters with readable Original text. Chapters whose prompt exceeds the per-request limit are excluded and reported in the estimate's item details.
3. Select the exact model. Review the glossary and style guide. Enter one `source term = preferred rendering` per line. Prefix a line with `!` to always include it. Use **Save novel guidance** to store the shared profile. Unstored edits apply to that job only. Keep a short entity summary and style rules in the guide.
4. Set a total and/or per-chapter budget. Run **Estimate** and confirm the selection if translating the entire novel. **Launch Job** opens the job detail. Use **Pause**, **Resume**, and **Retry Failed** on the job. An active request can finish after Pause. Its output uses the model, glossary and guidance captured at launch.
5. Refresh the job after chapters finish. Under **Review new editions**, choose a chapter and select **Review chapter**. Compare the new translation with the current one. An administrator can check **Approve this edition** and then select **Activate new edition** for that chapter. To revert, select the previous version in **Admin → Edition Manager**. Older translations remain available for review.

A retranslation creates a separate edition per chapter keyed to its job. It does not write to Original or to the legacy AI chapter fields. An unpublished edition does not count as readable English and remains outside Reader and coverage selection until explicitly activated. An ordinary first translation with **Only untranslated** still supplies English when none exists. The scheduler saves a review edition if English already exists by the time the worker finishes. Novel metadata, job settings and edition metadata use the existing database and backup format, and the upgrade needs no schema migration.

## OpenAI Standard text rates

USD per million text tokens for short-context Responses API calls, verified against OpenAI on December 3, 2026.

| Model | Input | Cache read | 30-minute cache write | Output |
| --- | ---: | ---: | ---: | ---: |
| gpt-6.2-sol | 2.00 | 0.10 | 2.50 | 10.00 |
| gpt-6.2-astra | 8.00 | 0.40 | 10.00 | 40.00 |
| gpt-6-luna | 0.10 | 0.01 | 0.125 | 0.50 |

The registry keeps GPT-4o and GPT-4o mini and permits administrator-supplied pricing for other configured IDs. An unpriced model cannot be used. The Responses request sends the selected model ID and the Standard tier, with low reasoning for the three new models. It rejects incomplete responses. A byte-based input limit of 120,000 and an output limit no higher than 32,768 tokens keep the request within the documented short-context tier. Whole earlier chapters are excluded from prompts. [OpenAI Pricing](https://developers.openai.com/api/docs/pricing) · [GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) · [GPT-6.2 Astra](https://developers.openai.com/api/docs/models/gpt-6.2-astra) · [GPT-6 Luna](https://developers.openai.com/api/docs/models/gpt-6-luna)

The estimate reports approximate expected tokens and a separate conservative reservation. The scheduler reserves against total and per-chapter limits before starting each attempt, including retries and requests with uncertain usage after transport failure. Each attempt counts its reservation against the cap, even when actual usage comes in lower. A blocked job can remain paused with `budget_reached`. To approve a higher budget, launch a new job for unfinished chapters after reviewing the failed job and its usage. Reported usage-based cost uses rates captured at launch and any cache details returned by the provider. The provider invoice remains authoritative.

## Offline quality exercise

To compare saved outputs across models, use the [offline benchmark and human review rubric](benchmarks/translation/README.md). The exercise below qualifies prompt construction, cost calculation and edition behavior with synthetic controls.

Two hand-written synthetic passages share a character, a royal house and an artifact.

> 黎月说：‘白鹿王室没有下令。’ 夜纹印在她的手中冷了下来。
> 黎月把夜纹印放回木盒。白鹿王室的信使到了，却没有进门。

The evaluation compares human-authored control outputs with a mock request and checks the rubric. The English controls are fixtures, not model completions.

| Criterion | Deliberately weak control | Expected with approved terms |
| --- | --- | --- |
| Meaning and negation | Changes the lack of an order into an order and changes cold to burning. | “House of the White Deer gave no order,” Li Yue said. The Nightmark Seal grows cold in her hand. |
| Terminology | Uses Liyue, White Hart family and several names for the seal. | Li Yue, House of the White Deer and Nightmark Seal recur unchanged across chapters. |
| Dialogue and titles | Adds a dramatic accusation and treats the house as a surname. | Retains the understated dialogue and institutional title. |
| Literary readability | Uses fragmented, literal phrasing. | English dialogue and narrative are idiomatic, with the passage’s short rhythm retained. |
| Missing or invented content | Sends the messenger inside and adds an explanation. | Li Yue returns the seal to the wooden box. The messenger arrives and stays outside. |

The fixture confirms that matched glossary terms and a compact entity note reach the request, an unrelated place term is omitted, and Reference guidance cannot outrank the Original in the prompt. In this pair, the glossary gives the recurring names all the context they need. The compact entity and voice note adds useful specificity about the seal and speech. Previous-chapter prose adds plot that the later passage does not require. The scheduler therefore keeps the curated note and avoids automatic previous-chapter excerpts. A live, blinded comparison is required to measure how much this changes model output.

| Two synthetic passages, Reference off | No guidance | Glossary | Glossary + entity note | Full reservation with both |
| --- | ---: | ---: | ---: | ---: |
| gpt-6.2-sol | $0.001020 | $0.001244 | $0.001392 | $0.0256475 |
| gpt-6.2-astra | $0.004080 | $0.004976 | $0.005568 | $0.1025900 |
| gpt-6-luna | $0.0000510 | $0.0000622 | $0.0000696 | $0.00128238 |

The mock and manual controls cover prompt behavior, cost math and the edition path. Paid execution and model quality acceptance require the owner to approve account access, a separate spending cap and representative text. Production merge and deployment also require separate authorization.
