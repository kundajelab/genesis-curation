# Evaluation

These files measure how well `genesis sheets build` reproduces the curated sample sheets.
How to build and score a sheet is in [sample sheets](../docs/usage/sample-sheets.md).

| File | Contents |
| --- | --- |
| `gold.yaml` | The gold sheets and runs-qc tables on the project's Hugging Face bucket, one entry per species and workflow, with SHA-256 checksums. `genesis sheets gold-fetch` downloads them. |
| `traps.yaml` | Runs that earlier curation rounds got wrong or nearly wrong (trimmed uploads, mislabelled layouts, "DAP" meaning days after pollination, duplicate submissions and so on). Each trap says whether its runs must be kept or left out, and why. Every trap must pass. |
| `HISTORY.md` | One row per scored build, appended by `genesis sheets score --history`. |
| `GOALS.md` | Measurable targets for the builders and the model steps, their current values, and the loop that improves them. |

## Targets

- Run-level precision and recall of at least 0.95. `precision_known` ignores runs that gold
  never considered, which separates real mistakes from runs gold missed.
- At least 0.98 accuracy on every workflow field.
- Every trap passes.

## Fixing a miss

Each miss is fixed in one of three ways:

1. **A rule is wrong or missing.** Fix the builder and add a trap to `traps.yaml` that would
   have caught it.
2. **The evidence is outside the archive record** (a paper's methods, a GEO page, a read
   check). Add an entry with that evidence to the matching file in
   `src/genesis_curation/sheets/data/`.
3. **Gold is wrong.** Record the correction and its evidence in
   [`gold-corrections.md`](gold-corrections.md). Gold on Hugging Face is changed
   only with the maintainers' agreement.

Then rescore and append the result to `HISTORY.md`. A history row notes whether reads were
measured or reused from gold (`--no-measure` with `--strandedness-from` or `--measure-from`),
because builds that reuse measurements test only the metadata rules.

## LLM steps

`genesis eval llm` scores the app's model calls against the same gold sheets, on a provider
configured in a runtime (`genesis workspace provider`). Two tasks:

| Task | What it runs | Gold |
| --- | --- | --- |
| `triage` | The mining step that accepts, holds or excludes a study for an assay (`web/mining.py`) | A study with a kept run in a workflow's sheet matches that assay. A study kept for another assay and absent from this workflow's runs-qc, or whose runs were all left out as another assay, is excluded. |
| `adjudicate` | Per-run keep or leave-out and genotype class from free-text metadata (`sheets/adjudicate.py`) | Kept runs are keep (all genotypes and treatments are retained). Runs left out for assay, tissue or other metadata reasons are leave. Read, file and duplicate reasons are skipped. |

```sh
genesis eval llm --task adjudicate --root "$GENESIS_RUNTIME" --gold gold \
    --species Arabidopsis_thaliana --split dev --studies 10 --per-study 20 \
    --out eval-adjudicate --history evals/LLM-HISTORY.md --label "what changed"
```

The gold runs-qc tables decided free-text cases with title rules, and those labels are often
wrong (a third of the disputed runs in the first pilot). `evals/adjudication-verified.tsv` is a
hand-checked set of runs labelled blind from the archive metadata (and, where that was not
enough, the ENA or GEO record) under the criteria in `sheets/adjudicate.py`:

| Species | Workflows | Runs |
| --- | --- | --- |
| Arabidopsis thaliana | RNA-seq, ATAC-seq, TSS-seq, DAP-seq | 149, 46, 46, 40 |
| Sorghum bicolor | RNA-seq, ATAC-seq | 19, 12 |
| Oryza sativa | RNA-seq | 45 |

All genotypes (reference, mutants, transgenics, other accessions, cultivars, hybrids,
near-isogenic lines and unstated genotypes) and all treatments are retained and labelled in
`genotype_class`; only non-expression/wrong-assay libraries, cell culture / protoplasts / callus,
or wrong-species / single-partner DAP controls are left out. Runs labelled `uncertain` are
questions the metadata does not answer (for example a study titled for another species); they are
kept in the file as a record and not scored. Score adjudication against the set with
`--verified evals/adjudication-verified.tsv --studies 100 --per-study 20`.

Studies are split by a hash of the accession: about 80% go to `dev`, the rest to `test`.
Tune prompts on dev and score test only at milestones. `--dry-run` counts the cases without
calling anything. Responses are cached in the runtime by request hash, so rerunning the same
cases costs nothing. For `adjudicate`, originating-paper glossary escalation is enabled by default
on unresolved studies (matching `genesis sheets build --adjudicate`); pass `--no-papers` to compare
against archive-only adjudication. Every run writes `report.json` and `cases.jsonl` (one line per
case, with the model's decision, `paper_escalated` flag, reason and quotes); `--history` appends a
row to `LLM-HISTORY.md`. A decision whose quotes are not in the metadata or verified paper glossary
it was given counts as uncertain.
