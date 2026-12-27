# Sample sheets for genesis-preprocessing

`genesis sheets` builds a run-ready sample sheet for one
[genesis-preprocessing](https://github.com/kundajelab/genesis-preprocessing) workflow and one
plant species, then scores it against curated gold sheets. It works only from the command line
and does not need the web app, a runtime directory or a model provider.

| Command | What it does |
| --- | --- |
| `genesis sheets build` | Finds candidate runs in ENA/SRA (and GSA for ATAC), applies the workflow's rules, probes or measures reads where needed, and writes a sheet plus a runs-qc table |
| `genesis sheets gold-fetch` | Downloads the gold sheets listed in `evals/gold.yaml` and checks their SHA-256 |
| `genesis sheets score` | Compares a built sheet with gold and the known traps in `evals/traps.yaml` |

## Setup

Use a native checkout (see [the development guide](../development-handoff.md)):

```sh
uv sync --frozen --extra web
export TMPDIR="$PWD/../tmp"          # keep downloads and caches out of /tmp
uv run genesis sheets --help
```

Prefix the commands below with `uv run`, or activate `.venv` first.

## Supported workflows and species

| `--workflow` | Source of candidates | Read checks | Extra tools needed for read checks |
| --- | --- | --- | --- |
| `rna-seq` | ENA | Strandedness (sampled reads mapped with STAR, counted with featureCounts); duplicate submissions | STAR, featureCounts, gffread, species references |
| `atac-seq` | ENA (strategy ATAC-seq, or another strategy with ATAC in the experiment title), plus GSA runs from `--extra-runs` | Mapped fraction, organelle fraction and TSS enrichment of 200,000 read pairs (chromap); copies of the same reads | chromap, species references |
| `tss-seq` | ENA, plus runs from `--extra-runs` | 5' trim, 3' adapter and TSS signal of 20,000 reads (STAR) | STAR, species references |
| `dap-seq` | ENA | Untrimmed reads (first 100 read lengths) | none |
| `scatac-reads` | NCBI SRA, plus experiments from `--extra-runs` | Read structure, chemistry, whitelist, instruments | `vdb-dump` (SRA Toolkit) |

`--species` takes the folder name used in genesis-preprocessing sheets. Species settings live in
[`src/genesis_curation/sheets/data/species.yaml`](../../src/genesis_curation/sheets/data/species.yaml):
taxon, reference genotype, how titles name it, and the reference file names written to the
sheet. `Arabidopsis_thaliana`, `Sorghum_bicolor`, `Oryza_sativa` (Nipponbare, Ensembl Plants
IRGSP-1.0 references) and `Zea_mays` (B73, Ensembl Plants Zm-B73-REFERENCE-NAM-5.0 with the
RefSeq chloroplast and mitochondrion; its 91 organelle-derived scaffolds removed, as for
Sorghum) are defined today; maize has no gold sheets yet. Adding a species means
adding an entry there and putting its references in the shared references folder that
genesis-preprocessing runs with. `more_taxa` adds NCBI taxa searched as the same species, such
as rice's japonica and indica groups, or cabbage and broccoli for `Brassica oleracea`; ENA is
searched for exact taxa. The runs-qc column `organism` holds the taxon name each run was filed
under, so a subspecies can be selected or left out.

`--references` points to a folder that holds those reference files (and, for RNA, the STAR index
genesis-preprocessing builds, `<fasta>.<annotation>.star`). It is needed only when reads are
measured.

## Build a sheet

A full build measures reads and needs the tools above:

```sh
genesis sheets build --workflow rna-seq --species Sorghum_bicolor --out sb-rna \
    --references REFS --star STAR --featurecounts FEATURECOUNTS --gffread GFFREAD
```

A metadata-only build skips read measurement. Runs that would need a measurement are left out
as "not measured", unless you reuse measurements from an earlier runs-qc table:

```sh
genesis sheets build --workflow rna-seq --species Sorghum_bicolor --out sb-rna-meta \
    --no-measure --strandedness-from gold/Sorghum_bicolor/rna-seq-curated.runs-qc.tsv
genesis sheets build --workflow tss-seq --species Arabidopsis_thaliana --out at-tss-meta \
    --no-measure --measure-from gold/Arabidopsis_thaliana/tss-seq-curated.runs-qc.tsv
```

More examples:

```sh
# Bulk ATAC: --extra-runs is the "Bulk ATAC Fable Curated" tab of the Genesis metadata sheet,
# exported as TSV. It adds runs ENA does not label ATAC-seq and the GSA (CRR) runs.
genesis sheets build --workflow atac-seq --species Sorghum_bicolor --out sb-atac \
    --extra-runs bulk-atac-tab.tsv --references REFS --chromap CHROMAP

# TSS and scATAC take the "TSS Fable Curated" and "scATAC Fable Curated" tabs the same way
# (the TSV needs species and run_accessions, sra_runs or experiment_accession). Listed runs the
# search missed, such as ENA runs without taxonomy, get a decision; a listed run that ENA or
# SRA does not serve (GSA, withdrawn) is recorded with that reason.
genesis sheets build --workflow tss-seq --species Arabidopsis_thaliana --out at-tss \
    --extra-runs tss-tab.tsv --references REFS --star STAR

# DAP-seq; --skip-runs-in SHEET leaves out the studies another sheet already covers
genesis sheets build --workflow dap-seq --species Arabidopsis_thaliana --out at-dap

# scATAC from reads
genesis sheets build --workflow scatac-reads --species Sorghum_bicolor --out sb-scatac \
    --vdb-dump VDB_DUMP
```

Useful options for every workflow:

- `--cache DIR`: archive responses and measurements (default `OUT/cache`). Reusing a cache makes
  a rebuild fast; `--offline` uses only the cache.
- `--no-ncbi-search`: search ENA only. By default every build also asks NCBI, because ENA serves
  tens of thousands of runs with an empty species that no search by species returns (about one
  RNA-seq run in thirteen in December 2026, mostly released from 2025 on). Needed with `--offline`
  and a cache made before this search existed.
- `--no-probe`: skip the cheap read probes (duplicate reads, instruments, read lengths).
- `--threads N`: threads for read measurement.
- `--exclude-weird-treatment` / `--no-exclude-weird-treatment`: exclude niche/unusual treatments
  (currently `microgravity_spaceflight`; default: exclude). Unhelpful treatment buckets
  (`other`, `inducible_chemical`, `selection_marker`, `circadian_photoperiod`) are always excluded
  from non-DAP-seq sheets, while herbicides (`herbicide`) and bioactive pharmacological probes
  (`chemical_inhibitor`) are kept.
- `--exclude-ecotypes` / `--no-exclude-ecotypes`: exclude non-reference ecotypes, accessions, and
  cultivars (`other accession / cultivar`; default: exclude) from non-DAP-seq sheets.
- `--keep-ids-from RUNS_QC`: a released runs-qc table. Runs kept in both keep their released
  `sample_id`, even when a better tissue label would change the tissue part of it, since
  processed results are named by it; the `tissue` column carries the new label.
- **Neutral reporter lines**: neutral transcriptional/fluorophore reporter-only lines in the
  reference background (e.g. `PET111:GFP`, `CLV3:H2B-mCherry`, `DR5::LUC`, `pWRKY33-LUC`) merge
  into `reference` with `genotype_note = "neutral reporter line (<construct>)"`.

Run `genesis sheets build --help` for the full list.

**Genotype is a label.** Every builder keeps mutants, transgenic lines, other accessions or
cultivars, hybrids and samples whose genotype nobody states, and labels them in the runs-qc
columns `genotype_class` and `genotype_note` (policy 2026-11-30). The classes are `reference`,
`wild type, accession not stated`, `mutant / transgenic`, `other accession / cultivar`,
`not stated`, and `uncertain (title suggests mutant)`: a sample whose own fields give the
reference genotype while its titles or alias name a mutant, an allele or a transgene, or lack
the wild-type word other runs of the study carry. `genotype_note` holds the evidence. Curated
genotype exceptions (`data/exceptions.yaml`, reason `genotype: <class> (...)`) set the label.
The sheet columns stay as they are; filter on the runs-qc to run a subset.

**Unnamed mutants are a label.** The runs-qc column `unnamed_mutant` is `yes` for a
`mutant / transgenic` run that names no gene, allele or construct in its genotype fields,
`genotype_note`, sample alias, sample or experiment title, nor a gene symbol (`ZmNFYA1`,
`OsMADS1`) in its study title. Full sheets keep these runs (policy 2026-12-20, issue #51: the
modelers filter afterwards); low-replicate subsets leave them out unless
`--no-exclude-unnamed-mutants`.

**Tissue is a label.** The runs-qc column `tissue` is one of `leaf`, `seedling`, `root`,
`shoot`, `seed`, `flower`, `stem`, `pollen`, `whole plant`, `cell culture` or `not stated`.
Each structured field (tissue, source, development stage) is read in turn by the tissue
patterns in `classify.py`, then by our word list `data/tissues.yaml` (organs such as silk,
shank and coleoptile, archive spellings such as "leave"), then by the Plant Ontology table
`data/po_tissues.tsv` (every PO term name and exact synonym mapped through `is_a`/`part_of`
to its organ; externally curated, CC BY 4.0, regenerated by `scripts/po_tissues.py PO_OBO`),
then by the cached model classes in `data/normalized/tissue.tsv` (below); titles are read by
the patterns only. `whole plant` is an adult whole plant or a pool of organs with roots and
above-ground parts: a plant at most 14 days old ("7-day-old plants") is a `seedling`
(issue #49). Full sheets keep `whole plant` and `not stated` samples, labelled; low-replicate
subsets leave them out by default.

**DAP-seq replicate groups.** The DAP-seq runs-qc column `replicate_group` is
`<study>_<label>` with read lengths and lanes removed. Runs that share it are one replicate
sequenced more than once, such as PRJNA550273's 75 bp and 100 bp runs of each replicate; every
other kept run is a group of its own. The sheet still has one row per run.

**DAP-seq merge groups.** The runs-qc column `merge_group` names each kept treatment's
experiment, one TF in one study: `<study>_<label>` with read lengths, lanes and replicate
numbers removed, so PRJNA550273's six MSD1 runs (three replicates, each at 75 bp and 100 bp)
share `PRJNA550273_GST_MSD1`. JGI multiDAP plate wells (`DAPi…-ORGi…-96P…`, PRJNA1177481 and
PRJNA1177473) are removed too: the same TF on the same gDNA assayed on several plates is one
experiment. An experiment's runs that pass QC are to be merged, with the
controls they use, before peaks are called once (see Merge groups below). A number that is part
of a name or a condition stays (`HSFA1b_37` is not `HSFA1b`).

**Studies processed before.** `data/processed.yaml` lists the studies the Genesis team
processed before this curation (the metadata sheet's ATAC, TSS and DAP-seq tabs, and the
former repository DAP-seq sheets). Their runs follow the same rules and quality floors as
every other run; the runs-qc column `processed_earlier` names the study.

## Metadata review with a model (optional)

The rules decide most runs from archive fields. Two groups rest on free text: runs the rules
kept, and runs left out only because the sample title suggests a mutant. With
`--adjudicate RUNTIME` (supported on `rna-seq`, `atac-seq`, `tss-seq`, `dap-seq`, and
`scatac-reads`), a model configured in that runtime (`genesis workspace provider`)
reads each study's text and these runs' sample metadata, and answers keep, leave or uncertain
for each run, quoting the metadata it relied on.

```sh
genesis sheets build --workflow rna-seq --species Sorghum_bicolor --out sb-rna-reviewed \
    --no-measure --strandedness-from gold/Sorghum_bicolor/rna-seq-curated.runs-qc.tsv \
    --adjudicate RUNTIME
```

- **keep** keeps the run in the sheet (and clears any legacy title-rule reason); **leave**
  leaves the run out with `metadata review: <class>` (`assay`, `tissue`, or `other`). All
  genotypes and treatments are retained, never left out.
- Independently of keep/leave, the model returns `genotype_class` (`reference`,
  `mutant / transgenic`, `other accession / cultivar`, `wild type, accession not stated`,
  `not stated`, or `uncertain`). A verified specific genotype updates `genotype_class` and
  `genotype_note` (including resolving `uncertain (title suggests mutant)` to `reference`);
  the note reads `metadata review: <reason>`. A curated genotype exception wins over the
  model.
- **uncertain**, a failed call, or an answer whose quotes are not in the metadata keeps the
  rules' decision and genotype label.
- Runs left out by any other rule are never sent. `--adjudicate-limit` (default 2000) stops
  the build before it sends more runs than that; `--adjudicate-provider` picks a provider
  other than the runtime's default.
- `--adjudicate-scope alias` sends only the kept runs whose sample alias and title lack the
  wild-type word that other aliases of the same study carry ("hda19-3_rep1" next to
  "Col-0_rep1"). About 3 in 4 of these are mutant or transgenic lines and the rest are
  treated wild type, so they get the review rather than a rule. This scope is small enough
  for a whole species: about 900 A. thaliana runs, where the default `title` scope sends every
  kept run.
- `--adjudicate-scope unstated` sends only the kept runs whose archive metadata left
  `genotype_class`, `tissue`, or `treatment` unresolved (about half the runs of `title` scope),
  targeting genotype, tissue, and treatment recovery without re-adjudicating already-stated
  runs.
- `--adjudicate-scope tissue` sends only the kept runs whose `tissue` is unresolved or that
  are unnamed mutants (`unnamed_mutant = yes`), the labels issues #49 and #51 rescue; it is
  several times smaller than `unstated`, whose bulk is runs with no treatment stated.
- Known genotypes (`reference`, `mutant / transgenic`, `other accession / cultivar`) are
  retained as a label in `genotype_class`. Independently of keep/leave and `genotype_class`,
  the model also returns `tissue`, `treatment` (classifying accepted standard growth with no
  experimental perturbation as `control / untreated`), `treatment_detail`, and PECO-aligned
  canonical treatment fields (`treatment_canonical`, SI-normalized `treatment_dose`, and
  normalized `treatment_timepoint`, shared across `rna-seq`, `atac-seq`, `tss-seq`, and
  `scatac-reads` and used by `lowrep` to merge spelling/unit variants while keeping distinct
  doses and timepoints separate). Verified values update the candidate's `sample` fields and
  `sample_id` (replacing `_not-stated_`). Runs whose `genotype`, `tissue`, or `treatment`
  remains unresolved (`not stated`, `uncertain`, `wild type, accession not stated`, or a
  generic `treated` run with no identifiable canonical stimulus) after paper lookup are left
  out with `metadata review: <fields> not stated`, and uncertain genotypes are cleared from
  `genotype_class` (unlabeled and excluded), unless `--allow-unstated-metadata` is passed.
- By default, if archive-only adjudication leaves any run in a study `uncertain` or with an
  unresolved `genotype_class`, `tissue`, or `treatment`, the build fetches the originating paper
  (PubMed / Europe PMC JATS XML), extracts one quote-verified study glossary (cached under
  `RUNTIME/state/paper-glossaries/`), and re-adjudicates only those unresolved runs. Pass
  `--no-papers` to disable paper lookup and adjudicate strictly from archive metadata.
- The runs-qc table gains `adjudication` and `adjudication_reason` columns, and `build.json`
  gains an `adjudication` block with counts of changed decisions, paper escalations, and tokens
  used.
- `--adjudication-from RUNS_QC` reapplies the decisions recorded in an earlier build's
  runs-qc table (its `adjudication` columns) to the same runs, with no model call. With
  `--adjudicate`, only runs that table does not cover are sent. Use it to rebuild a sheet after
  a rule change without paying for the review again; `build.json` counts the runs `reused`
  and those left `unreviewed`.

The criteria the model applies are in `src/genesis_curation/sheets/adjudicate.py`. How well it
agrees with hand-checked answers is measured by `genesis eval llm` (see
[evaluation](../../evals/README.md#llm-steps)).

### Tissue texts no rule places (issue #50)

`genesis sheets normalize --species SP --runs-qc RUNS_QC... --runtime RUNTIME` sends the
distinct `tissue_text` values of kept runs that no Plant Ontology term, curated word or earlier
model answer placed (`tissue_basis` empty or `pattern`), to the model once, 100 strings per
call. The model gives the tissue class and the name of the most specific Plant Ontology term
the text states; the name is kept only when `data/po_tissues.tsv` has it with that class.
Answers are merged into `src/genesis_curation/sheets/data/normalized/tissue.tsv` (species,
text, value, po_id, model, date). Builds read that table and make no model calls; a later run
sends only strings the table lacks. Without `--runtime` it only counts the strings and
batches. Commit the updated table.

### Ontology terms

The runs-qc gives each canonical treatment its Plant Experimental Conditions Ontology term in
`treatment_peco` (`+`-joined for combined stresses, `PECO:0001062` control exposure for
`control`). `data/treatment_ontology.yaml` names the term of each slug; a slug PECO has no own
term for (strigolactone, PAMP elicitors, grafting) gives its nearest broader term, marked
`peco_match: broader`. The ids are checked against `data/peco_terms.tsv`, made from a PECO
release by `scripts/peco_terms.py`.

Each placed tissue has a Plant Ontology term in `tissue_po`, and `tissue_basis` says what
placed it. For each field (tissue, then source, stage and titles) the builder tries, in order:

| `tissue_basis` | Source | `tissue_po` |
| --- | --- | --- |
| `pool` | a field naming roots with above-ground organs | whole plant |
| `ontology` | a PO name or exact synonym, or a word in `data/tissues.yaml` | the PO term |
| `model` | the cached model answer for the field value (`genesis sheets normalize`) | its PO term |
| `pattern` | a tissue pattern in `classify.py` | the class's term |
| `review` | the metadata review (`--adjudicate`) | the class's term |
| `study` | the study's paper or sample table (`data/study_labels.tsv`), when the record names no tissue | the PO term, or the class's |
| `age` | a whole plant or no tissue, at most 14 days old: a seedling | seedling |

The class's term is the anchor PO term of the sheet class (leaf `PO:0025034`, shoot system
`PO:0009006`, …; `tissue_terms.CLASS_PO`). `pattern` marks texts not yet normalized: the next
`genesis sheets normalize` sends them to the model.

Treatments follow the same order. `genesis sheets normalize --field treatment` sends each
distinct `treatment_text` of kept runs that no model answer or review decided to the model once
(cached by text alone in `data/normalized/treatment.tsv`: text, kind, stimuli, model, date).
The model gives a kind (`control`, `treatment`, or `none` for a text that states no condition)
and the stimulus slugs of `data/treatment_ontology.yaml`, each standing for its PECO term. A
build takes the cached answer first (`treatment_basis` `model`; dose and timepoint are still
parsed from the text), and the patterns of `treatment_ontology.yaml` only for texts the model
has not seen or found no condition in (`treatment_basis` `pattern`). `review` marks a
treatment the metadata review gave.

Genotype texts are first looked up exactly, never by the shape of a name (`genotype_terms.py`). Each
`|`-separated part is an accession when the whole part is a name in `data/genotypes.yaml` or a
1001 Genomes accession (`data/accessions_1001g.tsv`), and names genes when every word is a locus
tag or an NCBI Gene symbol of the species (`data/gene_symbols.tsv.gz`), with or without an
allele number. Both tables are made by `scripts/genotype_tables.py`. The runs-qc columns:

| Column | Value |
| --- | --- |
| `genotype_accession` | the accession's canonical name (`Ler` and `Landsberg erecta` give `Ler-0`) |
| `genotype_accession_id` | its 1001 Genomes id (`1001G:<ecotype id>`), for Arabidopsis |
| `genotype_genes` | the locus of each gene named, `|`-joined; a symbol shared by loci gives `a,b` |
| `genotype_gene_names` | the genes as the text writes them, from a model answer (`pifq`, `rog1`), with or without a known locus |
| `genotype_basis` | `accession`, `gene`, `accession+gene`, `model`, or empty when nothing is known |

A text in which the tables find nothing takes the model's cached answer
(`data/normalized/genotype.tsv`), made once by `genesis sheets normalize --field genotype
--species SPECIES --runs-qc RUNS_QC... --runtime RUNTIME [--workers N] [--max-usd USD]`: what the
text states (a mutant or transgenic line, an accession, a cross or population, only wild type, a
reporter line, or no genotype) and the accession and genes it names. Names the text does not
hold are dropped; a cross gives both parents (`Ler-0 x C24`). The answer also corrects
`genotype_class`: a mutant the rules took for a cultivar, or a field that states no genotype. It
never clears a mutant or reference label the rules gave, except that a cross is
`other accession / cultivar` unless the rules found a mutant and the cross names a gene.
Curated exceptions and the metadata review still win.

They are labels and leave no run out. A field that is only gene symbols in lower case (`hy5`,
`clf/swn`, maize `rth3`) is classed `mutant / transgenic`, not `other accession / cultivar`.

### Reads too long for STAR

STAR stops on a read longer than 650 bases, and ENA gives only a run's mean read length.
`genesis sheets long-reads --runs-qc RUNS_QC... --cache LENGTHS.tsv` asks SRA (sra-tools on
PATH, or `--sra-stat`/`--vdb-dump`) whether it stores each kept run as alignments, a submitted
BAM whose rebuilt reads can be long (about a second a run), and reads every read length of
those runs only (about a minute a run). It lists runs with any read over 650 bases; add them,
with the evidence, to `data/exceptions.yaml` (PRJNA560045 is the first). The cache keeps each
run's result, so a later screen asks only for new runs.

## Outputs

Each build writes three files to `--out`:

| File | Contents |
| --- | --- |
| `<workflow>.tsv` | The sample sheet, validated against the workflow's schema from genesis-preprocessing |
| `<workflow>.runs-qc.tsv` | Every candidate run with `run`, `study`, `sample_id`, `in_sheet` (`yes`/`no`) and `reason_left_out`, followed by the metadata and measurements behind the decision |
| `build.json` | Counts of runs kept and left out by reason, archive requests and step timings; `not_at_ena` lists runs NCBI has and ENA does not have yet |

Every left-out run has exactly one reason: the first rule that applies. The rule order for each
workflow is documented at the top of its module (`rna.py`, `atac.py`, `tss.py`, `dap.py`,
`scatac.py` under `src/genesis_curation/sheets/`). Read the runs-qc table to check a build; it
is the record of why each run was or was not kept.

Sheet rows are ordered so that a run stopped part way already has the most reliable data:
reads served by ENA with no quality warning first, then ENA runs with a weaker signal (low gene
fraction, TSS enrichment under 2, few 5' ends at TSSs, DAP-seq TF libraries under 3M reads),
then reads served by GSA, which often fails. Each tier is sorted by `sample_id`. The rules are
in `order.py`; `genesis sheets order --workflow W --sheet S --runs-qc Q` rewrites an existing
sheet in this order.

### Low-replicate subset

For a first round that covers many conditions quickly, `low-replicate` writes a subset of a
sheet with at most one sample for `rna-seq` and at most three samples for other workflows
(configurable via `--limit`) for each combination of tissue, genotype and treatment:

```bash
genesis sheets low-replicate --workflow rna-seq --sheet rna-seq.tsv \
  --runs-qc rna-seq.runs-qc.tsv --out rna-seq-low-replicate.tsv   # --limit 1 for rna-seq, 3 otherwise
```

Optional flags: `--min-depth X` overrides the per-modality naive genome-coverage floor
(`base_count / genome_size`, default `5.0x` for RNA-seq/ATAC-seq, `1.0x` for TSS-seq, `10.0x`
for scATAC) used to prefer good-quality single-run BioSamples over multi-run BioSamples;
`--collapse-treatment` defaults to `dose-timepoint`, collapsing doses and timepoints per
canonical stimulus while prioritizing paper-reported `peak_effect` samples first (ahead of
non-peak single-run samples when meeting depth/signal quality) and then samples closest to each
stimulus's biological peak response window in `treatment_ontology.yaml` (avoiding premature
pre-response and chronic/senescent timepoints); pass `timepoint` or `none` to keep doses and/or
timepoints as separate conditions. Unhelpful treatment buckets (`other`, `inducible_chemical`,
`selection_marker`, `circadian_photoperiod`), `--exclude-weird-treatment` (`microgravity_spaceflight`),
and `--exclude-ecotypes` (`other accession / cultivar`), `--exclude-unnamed-mutants`, plus
`whole plant` (`--exclude-whole-plant`) and `not stated` tissues, are excluded by default in
`low-replicate` (pass `--no-exclude-weird-treatment`, `--no-exclude-ecotypes`,
`--no-exclude-unnamed-mutants`, `--no-exclude-whole-plant`, or `--allow-unstated-metadata` to opt
back in) and kept by default in full `build` sheets (pass `--exclude-unhelpful-treatment`,
`--exclude-weird-treatment`, `--exclude-ecotypes`, `--exclude-unnamed-mutants`,
`--exclude-whole-plant`, or `--exclude-unstated-tissue` to exclude them at build time). Named
mutant keys strip background/zygosity/stock-ID noise while preserving allele numbers, and neutral
reporter-only lines merge into `reference`.

The subset has the sheet's columns and rows in the same order. A sample is a BioSample for
RNA-seq, bulk ATAC and TSS (all runs of a chosen BioSample stay), a sheet row for scATAC, and
an experiment (`merge_group`) for DAP-seq, so a cap never splits an experiment's replicates.
Genotype means the specific line: reference samples are one group, and mutants or
other accessions are grouped by their genotype text. Untreated controls are one group, and
treatments are grouped by their text. A tissue, genotype or treatment that is not stated, or
known only from a run title, is matched only within its study. DAP-seq has no tissue or
treatment: the cap is per TF, genotype and assay (`DAP` vs. `ampDAP`, so native and amplified
libraries never compete), and every control library is kept. When a group has
more than `--limit` samples, the subset takes one per study in turn, deepest first. The rules are
at the top of `lowrep.py`.

### Merge groups

Every curated sheet and its low-replicate subset end with a `merge_group` column: rows with the
same value are merged before peaks are called or reads counted. `merge-groups` adds it to a
sheet after `order` and before `low-replicate`, so the subset carries it too:

```bash
genesis sheets merge-groups --workflow dap-seq --sheet dap-seq.tsv --runs-qc dap-seq.runs-qc.tsv
```

For DAP-seq, the treatments of an experiment of more than one row share the experiment's name;
the controls merged with it are the ones those rows name in `control_sample`. Every other row,
and every row of the other workflows, has a blank `merge_group`, which genesis-preprocessing
reads as the row's own `sample_id`. Names keep only letters and digits between underscores, as
genesis-preprocessing requires (`[A-Za-z0-9_][A-Za-z0-9_.-]*`). The log counts groups whose rows
mix single-end and paired-end reads (`mixed_layout_groups`), which cannot be merged as they are.

## Check a reference, and released tables

```bash
genesis sheets check-reference --fasta GENOME.fa.gz --gff GENES.gff3.gz   # exit 1 on a problem
genesis sheets audit TABLES --out findings.tsv --counts counts.tsv
genesis sheets relabel --released RUNS_QC --rebuilt NEW_RUNS_QC --out OUT
```

- `check-reference` finds what later shows only as lost reads or a failed count: exons or
  sequences missing, one exon across the introns, exons with no transcript, gene models that do
  not fit the sequence, a genome that holds every allele of each chromosome.
- `audit` reads a folder of released tables (`<Species>/<workflow>-curated*.tsv`) and lists
  studies worth reading again (no untreated run, a label against the sample's own text, one
  BioSample with several tissues), runs in two sheets, and subsets that no longer follow their
  sheet. `--counts` gives the numbers a README should state. It changes nothing.
- `relabel` puts the labels of a rebuild into a released runs-qc table. Rows, ids and
  measurements stay, and a label is not replaced by one that says less; the report lists what
  was kept, and the runs the rebuild adds or leaves out.

## Curated decisions

Some decisions cannot be made from archive metadata or reads. They live in data files under
`src/genesis_curation/sheets/data/`, each entry with its evidence:

| File | Used for |
| --- | --- |
| `species.yaml` | Per-species settings (see above) |
| `exceptions.yaml` | Runs to leave out of RNA or ATAC sheets, or a curated genotype label, with a reason |
| `treatments.yaml` | Treatments stated only in a study description, recorded in runs-qc (treated samples are kept) |
| `study_treatments.tsv` | Treatments settled on the whole study, where a record leaves its own open or names the study's for its controls too: control, none (nothing is compared), or the treatment by name with its ontology term, and the words that say so |
| `study_labels.tsv` | Tissue, line or mutant name of runs whose archive records give none, read in the paper, a sample table or the study's own sample names, with the words that say so. A code is written with its study ("48 (PRJNA…)"), so equal codes of two studies stay two lines. With `instead: yes` it replaces a record that contradicts its own title or paper |
| `tss.yaml` | TSS method or exclusion for studies the archive describes wrongly |
| `dap_studies.yaml` | DAP studies whose libraries and controls need explicit pairing rules |
| `scatac.yaml` | scATAC libraries to merge, mark as duplicates or exclude |

Prefer a general rule in the builder over a data-file entry. Add an entry only when the
evidence is outside the archive record (a paper's methods, a GEO page, a read check).

## Score against gold

```sh
genesis sheets gold-fetch --to gold
genesis sheets score --workflow rna-seq --species Sorghum_bicolor --gold-dir gold \
    --candidate-sheet sb-rna-meta/rna-seq.tsv --candidate-qc sb-rna-meta/rna-seq.runs-qc.tsv \
    --history evals/HISTORY.md --label "sb metadata-only"
```

The gold sheets are the curated sheets on the project's Hugging Face bucket, listed with
checksums in [`evals/gold.yaml`](../../evals/gold.yaml). The score report gives:

- run-level precision and recall (`precision_known` ignores runs gold never considered);
- accuracy of each workflow field (strandedness, TSS trim and adapter, DAP control, scATAC
  chemistry and whitelist, and so on);
- how gold and candidate reasons for left-out runs correspond;
- pass or fail for each trap in [`evals/traps.yaml`](../../evals/traps.yaml).

`--history` appends one summary row to [`evals/HISTORY.md`](../../evals/HISTORY.md).

### Every workflow at once

`campaign` runs a metadata-only build of each workflow for one species and scores each against
gold where gold exists. With `--gold-dir`, it reuses the gold runs-qc measurements
(strandedness for RNA-seq, TSS and ATAC checks), as in the examples above:

```sh
genesis sheets campaign --species Sorghum_bicolor --out sb-all --gold-dir gold \
    --history evals/HISTORY.md --label "sb metadata-only"
```

It writes `OUT/<workflow>/` (the build's three files and `score.json`) and `OUT/campaign.json`,
and exits non-zero if any workflow fails. `--workflows` picks a subset, and `--atac-extra-runs`,
`--tss-extra-runs`, `--scatac-extra-runs` and `--dap-skip-runs-in` pass through to those builds.
For a species without gold it only builds.

The app's **Sample sheets** page runs the same campaign as a background job: choose a species
and workflows, then download each sheet, runs-qc table and score. The app keeps the archive
cache and results in the runtime's `sheets/` folder. For bulk ATAC, copy the
metadata sheet's Bulk ATAC tab (TSV) to `sheets/inputs/bulk-atac-tab.tsv` in the runtime; the
page says when it is missing. Read measurement is CLI only.

The targets are precision and recall of at least 0.95, at least 0.98 on every field and all
traps passing. Fix each miss in one of three ways: change a rule (and add a trap for it),
add a data-file entry with its evidence, or, when gold is wrong, record the correction with a
note. See [`evals/README.md`](../../evals/README.md).

## Running the sheet

The sheet lists FASTQ URLs and reference file names, so it runs as is with genesis-preprocessing
once the references are in its shared references folder. Before a large run, try a few rows
first and check that they finish.
