# AssistVision project status

**3 December 2026 · Whole-image SigLIP integrated into Flask**

Original repository branch `vision-assist-testing`, audited commit `4ef2ecf`.

- [SigLIP and repository audit](reports/siglip_audit.md)
- [Food recognition improvement plan](reports/food_recognition_improvement_plan.md)
- [Indian-food dataset research](reports/indian_food_dataset_research.md)
- [Dataset comparison](reports/dataset_comparison.csv) and [food catalog mapping](reports/food_catalog_mapping.csv)
- [Dataset selection plan](reports/dataset_selection_plan.md), [evaluation protocol](reports/evaluation_protocol.md) and [wearable capture plan](reports/wearable_camera_data_collection_plan.md)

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

## Task 2 dataset decision

- Khana is the preferred public classification candidate for noncommercial research. Its published chart gives 131,819 images across 80 labels, and archive metadata reports about 6.43 GiB. Review upstream image rights before use and avoid redistribution without permission.
- The Massive Indian Food Dataset is a conditional supplement for labels such as dosa and dal. RASOI is the preferred lead for annotated thalis, with IIIT Hyderabad's Indian Thali Dataset as a potential mask source. Access and data-license gaps are documented in the comparison.
- Proposed a 16-dish pilot and group-isolated train, validation and locked test partitions. Independently recorded and labeled XIAO meals and unknown/non-food scenes remain necessary. No recognition accuracy estimate was produced.
- Next task is approval for manifest-first dataset acquisition and validation. Review release access, image rights, labels and duplicate groups before freezing splits or running a model baseline.

Task 2 created the six requested reports and updated this status file. Public research retrieved source metadata and verified catalog mappings. Application code, nutrition, portion estimation and live records were preserved. No image archives were acquired, reference embeddings generated, models trained, or Git changes committed or pushed.

## Khana data preparation

Prepared **2,340 images across 13 pilot foods** under the Git-ignored `data/khana_local/pilot_v1/`. Each available food has **100 reference, 30 validation and 50 test images**. The archive contains no plain dosa, plain rice or sambar. Dosa variants and mixed rice dishes were kept separate.

| AssistVision catalog key | Khana label | Archive files | Eligible after deduplication | Reference | Validation | Test |
|---|---|---:|---:|---:|---:|---:|
| idli | idli | 5,835 | 5,583 | 100 | 30 | 50 |
| idiyappam | idiyappam | 371 | 347 | 100 | 30 | 50 |
| uttapam | uttapam | 4,007 | 3,693 | 100 | 30 | 50 |
| poha | poha | 1,483 | 1,333 | 100 | 30 | 50 |
| chapati | chapati | 2,238 | 2,041 | 100 | 30 | 50 |
| dhokla | dhokla | 1,211 | 1,156 | 100 | 30 | 50 |
| aloo gobi | aloo gobi | 1,007 | 884 | 100 | 30 | 50 |
| palak paneer | palak paneer | 3,385 | 2,299 | 100 | 30 | 50 |
| egg curry | anda curry | 3,248 | 2,494 | 100 | 30 | 50 |
| vada | medu vada | 541 | 523 | 100 | 30 | 50 |
| pongal | pongal | 522 | 487 | 100 | 30 | 50 |
| biryani | biryani | 6,639 | 6,186 | 100 | 30 | 50 |
| khichdi | dal khichdi | 1,252 | 1,027 | 100 | 30 | 50 |
| dosa | plain dosa absent | 0 | 0 | 0 | 0 | 0 |
| rice | plain rice absent | 0 | 0 | 0 | 0 | 0 |
| sambar | sambar absent | 0 | 0 | 0 | 0 | 0 |
| **Total** | | **31,739** | **28,053** | **1,300** | **390** | **650** |

- The Downloads archive matched the published size of **6,904,199,066 bytes**. The full gzip stream passed integrity validation and contains **131,819 image members in 80 classes**. Its SHA-256 is `4d8955b1a270d168e479d96572d96c465dba4cc3cce58ae20f546b9b796bf7a3`. The workspace drive had **168.18 GiB free** before extraction.
- All **31,739** pilot candidates decoded. The filtering excluded **568 byte/pixel duplicate copies**, **2,984 perceptual duplicate copies** and **134 images in conflicting-label duplicate groups**, with **zero corrupt pilot files** found. The originals remain in the archive.
- The archive supplied class folders without split membership. The [preparation script](experiments/prepare_khana.py) used seed `assistvision-khana-pilot-v1-20261202` to select from the deduplicated pool. Retained images have disjoint group IDs, normalized pixel hashes and file hashes. The cross-split perceptual check also found zero matches under the recorded policy. Original meal/source IDs were unavailable, so the checks cover detectable content reuse rather than all related captures.
- The prepared folder uses **126,786,313 bytes (120.91 MiB)** in total, including **122,041,638 image bytes**. It contains the combined `manifest.jsonl`, split manifests, an exclusion log and `summary.json` with the exact counts and checks. These files and the images are excluded from Git.
- Vada, pongal, biryani and khichdi carry `subtype_review` in the manifests. Use the nine direct mappings for a strict catalog-label baseline, or report the four subtype classes separately as an archive-label result. Recipes and nutrition assumptions for those images were not independently verified. Independently labeled wearable sessions are still needed for a device accuracy claim.

The prepared splits are ready for baseline evaluation. SigLIP, the application, food catalog, portion estimation and user records were left untouched. No baseline run, embedding generation or training was started in this task.

## Task 4A — SigLIP validation baseline complete

- **270 of 270 validation images scored offline**, with 30 per direct class and all 61 catalog labels eligible. The resumed run appended the remaining 91 predictions. The first 179 rows were preserved byte-for-byte, and all 270 image hashes were unique and matched the manifest.
- **74.81% top-1 accuracy**, **80.37% app top-3**, **89.26% raw-score top-3**, and **82.79% macro F1**. Mean / median / P95 laptop inference was **11.17 s / 10.92 s / 14.20 s**. Idli (10/30), uttapam (19/30) and poha (21/30) had the lowest top-1 accuracy.
- The [baseline report](reports/khana_siglip_baseline.md) links the predictions, metrics, confusion matrix, provenance and batch probe in the Git-ignored `data/khana_local/siglip_baseline_v1/`. The [evaluator](experiments/evaluate_khana_siglip.py) accepts `--run siglip_baseline_v1 --check-progress` to validate the completed checkpoint without inference.
- **42 regression checks passed** across food identification, plate and portion estimation, and Flask. The reference and held-out test splits were unused. Recognition, nutrition, portion estimation and live user records were preserved. The next experiment is validation-only comparison of Indian-food prompts and crop selection.

## Task 4B — experimental whole-image recognition selected

The [validation comparison](reports/khana_recognition_experiment.md) selected whole-image SigLIP with the original prompts and 61 catalog candidates. It reached **222/270 top-1 (82.22%)**, **89.07% macro F1** and **0.334 s median CPU recognition**. Idli improved from 10 to 23 correct out of 30. Out-of-fold confidence calibration accepted 219 images and flagged 51 for confirmation. Accepted accuracy was 88.58%.

The experimental CLI is `experiments/khana_recognition.py`. The original Flask recognizer remains the default. The local experiment folder `data/khana_local/siglip_4b/` contains the 900 reference vectors and the comparisons of enhanced prompts, prototype and nearest-neighbor similarity, fusion and crop selection. All 65 existing checks and three focused tests passed. The held-out test split remains sealed.

## Task 5 — independent evaluation complete

The [independent test report](reports/khana_independent_test.md) compares both frozen recognizers on 450 held-out images. Original and whole-image top-1 accuracy were 82.22% and 86.22% (+4.00 pp). Median CPU inference was 7.618 s and 0.329 s. The whole-image recognizer requested confirmation on 86 images, with 93.68% accuracy across the 364 accepted predictions.

The ignored Task 5 folder contains predictions, confusion matrices, metrics and frozen configuration. All 65 existing regression checks and three focused checks passed. Flask integration proceeded in Task 6.

## Task 6 — Flask integration complete

Whole-image SigLIP is the default served-photo recognizer. The original 26-view method is available through `FOOD_RECOGNIZER=legacy`. The frozen score and margin thresholds send uncertain captures to a catalog confirmation screen before nutrition is recorded. The [integration report](reports/khana_flask_integration.md) covers startup, rollback, offline verification, latency and the manual-food audit.

Three real uploads were verified over local HTTP with a temporary database and external network access blocked. The warm Flask workflow ran in 0.580–1.942 s per image. All 69 automated checks passed, with the separate opt-in real-model fixture skipped.

**Pending** · Adding a food absent from the catalog and storing its nutrition values as a reusable local custom food. The current app has a 61-entry local CSV and exact-name manual lookup. Physical ESP32 and Android testing are pending.
