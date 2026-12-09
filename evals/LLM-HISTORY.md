# LLM evaluation history

One row per `genesis eval llm` run.

| date | task | split | model | cases | metrics | cost USD | seconds | label |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 58 | agreement 0.3333, keep_precision 0.3333, keep_recall 0.4286, uncertain 0.7414, errors 0 | 0.28 | 305 | pilot, prompt v1 |
| 2026-11-19 | triage | dev | claude-opus-5-5 | 96 | match_accepted 0.5789, match_not_excluded 0.5789, exclude_excluded 0.5065, exclude_accepted 0.0, excluded_precision 1.0, errors 45 | 0.97 | 457 | pilot, app prompt |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 58 | agreement 0.5455, keep_precision 0.7692, keep_recall 0.5882, uncertain 0.2414, errors 0 | 0.57 | 164 | pilot rerun, sequential, 16k output |
| 2026-11-19 | triage | dev | claude-opus-5-5 | 96 | match_accepted 0.9474, match_not_excluded 0.9474, exclude_excluded 0.961, exclude_accepted 0.0, excluded_precision 1.0, errors 1 | 2.04 | 320 | pilot rerun, sequential |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 58 | agreement 0.4419, keep_precision 0.6667, keep_recall 0.4, uncertain 0.2586, errors 0 | 0.27 | 77 | run enum, no length caps |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 58 | agreement 0.5769, keep_precision 1.0, keep_recall 0.5111, uncertain 0.1034, errors 0 | 0.26 | 68 | verbatim quote instruction |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 58 | agreement 0.5263, keep_precision 0.8214, keep_recall 0.5111, uncertain 0.0172, errors 0 | 0.28 | 8 | retry skipped runs |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 106 | agreement 0.9808, keep_precision 1.0, keep_recall 0.9701, uncertain 0.0189, errors 0 | 0.51 | 146 | verified set, criteria v2 (3' kept, protoplasts left) |
| 2026-11-19 | adjudicate | test | claude-opus-5-5 | 62 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0645, errors 0 | 0.29 | 97 | verified set, criteria v2 (3' kept, protoplasts left) |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 106 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0189, errors 0 | 0.51 | 10 | verified set, vernalization labels fixed (cached) |
| 2026-11-19 | triage | dev | claude-opus-5-5 | 96 | match_accepted 0.9474, match_not_excluded 1.0, exclude_excluded 0.961, exclude_accepted 0.0, excluded_precision 1.0, errors 0 | 2.07 | 28 | fit over-long fields instead of rejecting |
| 2026-11-19 | adjudicate | test | claude-opus-5-5 | 9 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0, errors 0 | 0.05 | 15 | verified set v2, tss-seq criteria v1 |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 32 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0, errors 0 | 0.22 | 150 | verified set v2, dap-seq criteria v1 |
| 2026-11-19 | adjudicate | test | claude-opus-5-5 | 4 | agreement 1.0, uncertain 0.0, errors 0 | 0.03 | 17 | verified set v2, dap-seq criteria v1 |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 32 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0, errors 0 | 0.19 | 80 | verified set v2, rice |
| 2026-11-19 | adjudicate | test | claude-opus-5-5 | 3 | agreement 1.0, uncertain 0.0, errors 0 | 0.02 | 14 | verified set v2, rice |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 56 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0714, errors 0 | 0.31 | 123 | verified set v2, atac-seq criteria v1 |
| 2026-11-19 | adjudicate | dev | claude-opus-5-5 | 36 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0833, errors 0 | 0.21 | 105 | verified set v2, tss-seq criteria v1 |
| 2026-11-20 | adjudicate | dev | claude-opus-5-5 | 106 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0377, errors 0 | 0.53 | 233 | criteria v2: treated samples kept (#13) |
| 2026-11-20 | adjudicate | dev | claude-opus-5-5 | 32 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.125, errors 0 | 0.19 | 58 | criteria v2: treated samples kept (#13) |
| 2026-11-20 | adjudicate | dev | claude-opus-5-5 | 56 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0357, errors 0 | 0.30 | 102 | criteria v2: treated samples kept (#13) |
| 2026-11-20 | adjudicate | dev | claude-opus-5-5 | 36 | agreement 1.0, keep_precision 1.0, keep_recall 1.0, uncertain 0.0, errors 0 | 0.21 | 59 | criteria v2: treated samples kept (#13) |
| 2026-12-07 | adjudicate | dev | gemini-3.5-flash-lite | 146 | agreement 0.9861, keep_precision 1.0, keep_recall 0.9852, uncertain 0.0137, errors 0, genotype_agreement 0.9098, genotype_coverage 1.0 | 0.00 | 339 | verified set, rna-seq (A. thaliana, O. sativa, S. bicolor), --no-papers (free tier) |
| 2026-12-07 | adjudicate | dev | gemini-3.5-flash-lite | 146 | agreement 0.9863, keep_precision 1.0, keep_recall 0.9854, uncertain 0.0, errors 0, genotype_agreement 0.9098, genotype_coverage 1.0 | 0.00 | 49 | verified set, rna-seq (A. thaliana, O. sativa, S. bicolor), with papers (Pass-1 cached; escalated PRJNA759776, resolved 2/2 uncertain; free tier) |
