# AssistVision project status

**2 December 2026 · Task 1 complete**  
Original repository branch `vision-assist-testing`, audited commit `4ef2ecf`.

- [SigLIP and repository audit](reports/siglip_audit.md)
- [Food recognition improvement plan](reports/food_recognition_improvement_plan.md)

## Verified today

| Area | Status |
|---|---|
| Desktop capture, storage and food analysis | The Flask app accepts browser JPEG bursts, saves them locally, runs SigLIP, calculates approximate nutrition from the catalog and writes linked SQLite records. |
| Model and offline operation | Cached SigLIP Base v1 completed local CPU inference with network calls blocked. The 203,155,970-parameter checkpoint file is 775.02 MiB. Keep the measured snapshot for future comparisons. |
| Laptop performance | The current 26-view recognition pass had a median warm latency of **8.215 s** on one stored frame across three warm runs. The model and processor took **5.781 s** to load. Observed peak process working set was **1,355.62 MiB**. |
| Food labels and nutrition | 61 unique catalog names. South Indian coverage includes idli, dosa, sambar, upma, appam and regional vegetable sides. Per-row nutrition and area-coefficient provenance is limited. |
| Testing | 65 existing automated checks across eight suites passed. Food-ID unit tests mock model scores. No suitable independently labeled set was found for model accuracy. The README’s 31/32 result remains unreproduced. |
| ESP32-S3 | Firmware and a host pull client exist. The app can trigger and fetch a burst from the browser path. Automatically analyzing bursts from a physical button press, along with real device and power testing, remains pending. |
| Mobile | Responsive browser UI is present and uses a laptop host. Standalone phone inference and app-private phone storage have no implementation or measured performance. |

## Decisions for the next phase

1. Keep SigLIP as the recognition model family. Build an independently labeled Indian-food benchmark and freeze evaluation criteria first.
2. Prioritize Indian-food prompt ensembles, an unknown/review state, and a smaller crop budget before adding trained adapters. Compare each change with the audited baseline.
3. Use frozen embeddings for local prototypes and a linear probe once labels are available. Test calibrated fusion only after the component scores can be compared on held-out data.
4. Benchmark a SigLIP image-encoder export on the intended phone. Package the model, compact derived vectors and nutrition catalog locally. Keep training photos on the development machine.
5. Evaluate SigLIP 2 as a separate candidate. Consider LoRA or partial fine-tuning only if the simpler experiments expose persistent failures and suitable local compute is available.

## Blockers and open inputs

- A consented, independently labeled Indian-food evaluation set is missing. It needs real target-camera captures, single dishes, mixed plates and unknowns, with splits grouped by session.
- The target phone and acceptable latency, memory and offline workflow have yet to be specified. The laptop can support CPU feature extraction, linear probes and initial export checks. Its current environment has no accelerated transformer training path.
- The warehouse of local captures contains repeated frames and app-generated outputs. It needs review for consent and human labeling before use as training or evaluation data.
- The physical XIAO capture path needs bench verification. Phone-only storage and inference need a deployment design and device evidence.

This task produced the three requested documents. Application source, model assets, nutrition and portion code, and live user records were left as found. No training, model downloads, commits, pushes or merges were performed. Implementation awaits approval.
