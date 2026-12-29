"""Rule-based classes for archive runs: genotype, treatment, tissue and assay.

Sample classes come from the sample's attributes and the run's ENA fields; run flags come
from the run's own experiment and sample titles. Assay and title patterns are bounded by
non-alphanumerics, not `\\b`: an underscore is a word character, so `\\b` misses
`RNAseq_Col0_Polysome`. Species differences (reference genotype, whether a bare gene name
means a mutant) come from `species.yaml`.
"""

from __future__ import annotations

import csv
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import cache
from typing import Any, NamedTuple

import yaml

from . import genotype_terms, tissue_terms, treatment_ontology
from .archives import Run, Sample
from .species import DATA, Species
from .species import catalog as species_catalog

SHORT_READ = {"ILLUMINA", "DNBSEQ", "BGISEQ", "ELEMENT"}
EMPTY = {"missing", "not applicable", "n/a", "na", "-", "not collected", "not provided"}
L, R = r"(?<![a-z0-9])(", r")(?![a-z0-9])"

# Replicate, batch, control, reference and treatment prefixes that look like mutant alleles
# (rep1-2, ck1-0, flg22-2, col0-1).
ALLELE_EXCLUSIONS = (
    r"rep|flg|ck|np|set|run|day|exp|br|bio|tech|lane|plate|batch|sample|block|"
    r"time|pgp|pp|col|s|r|t"
)
# A mutant allele in lower case (abi3-1, pif4-101, pad4-1 in bon123pad4-1, gsnor1-3).
# Upper case is a protein, element, cultivar or treatment (ENO2-1, Pb0-1, Col0-1, Rep1-2).
ALLELE = rf"(?!(?:{ALLELE_EXCLUSIONS})\d)[a-z]{{2,6}}\d{{1,3}}-\d{{1,3}}"
ALLELE_CROSS = rf"(?!(?:{ALLELE_EXCLUSIONS})\d)[a-z]{{2,6}}\d{{1,3}}\s*[xX]\s*[a-z]"
# A rice allele or transgene written with the capitalised Os gene prefix (OsNTF2-7,
# OsRPL18-2, Osslr1-1, Oself3-1).
OS_ALLELE = r"Os[A-Za-z]{2,6}\d{1,3}-\d{1,3}"
MUTANT = re.compile(
    r"mutant|mutagenesis|knock[- ]?(out|down)|\bko\b(?!-\d)|overexpress|"
    r"(?<![a-z0-9])oe(?![a-z0-9])|\b\w+[- ]ox\b|crispr|cas9|"
    r"\brnai\b|amirna|t-dna|transgen|\bsalk[_ ]|\bsail[_ ]|\bgk[-_]\d|\bwiscds|\bflag[_ ]\d|"
    rf"\b(?-i:{ALLELE})\b|\b(?-i:{ALLELE_CROSS})|"  # alleles: abi3-1, pif4-101, abi3 x abi5
    rf"\b(?-i:{OS_ALLELE})\b|\b35s:|"  # rice OsNTF2-7; 35S promoter constructs
    r"complement|reporter|gfp|(?<![a-z0-9])(?:e|m|s|sf|er|nls)?(?:yfp|cfp|rfp|mcherry|tdtomato)"
    r"(?![a-z0-9])|gus\b|::|>>|(?:^|[\w\s(])-/-|"  # wrky22-/-, syd-/-, RPS5A>>ATML1
    # "line 12" of a transformation, but not a numbered breeding line ("inbred line 6457")
    r"(?<!inbred[ -])(?<!breeding[ -])(?<!elite )(?<!cucumber )\bline\s*\d|"
    r"\bp[a-z0-9]{2,8}:[a-z0-9]|\bntf\d?\b|\bintact\b",  # promoter fusions: p35S:NTF2, pER8:3xFlag
    re.I,
)
# Explicit mutant/transgenic keywords and strictly lowercase alleles safe to check even inside
# `ecotype`/`cultivar` fields (never matches TitleCase natural accessions like Borky1, Zdarec3,
# Ko-2, Lag1-4, UKNW06-481, while still catching submitter-misplaced alleles like tcp14-1).
EXPLICIT_MUTANT = re.compile(
    r"mutant|mutagenesis|knock[- ]?(out|down)|\bko\b(?!-\d)|overexpress|"
    r"(?<![a-z0-9])oe(?![a-z0-9])|\b\w+[- ]ox\b|crispr|cas9|"
    r"\brnai\b|amirna|t-dna|transgen|\bsalk[_ ]|\bsail[_ ]|\bgk[-_]\d|\bwiscds|\bflag[_ ]\d|"
    rf"\b(?-i:{ALLELE})\b|\b(?-i:{ALLELE_CROSS})|\b(?-i:{OS_ALLELE})\b|"
    r"\b35s:|complement|reporter|gfp|(?<![a-z0-9])(?:e|m|s|sf|er|nls)?"
    r"(?:yfp|cfp|rfp|mcherry|tdtomato)(?![a-z0-9])|gus\b|::|>>|(?:^|[\w\s(])-/-|"
    r"\bp[a-z0-9]{2,8}:[a-z0-9]|\bntf\d?\b|\bintact\b",
    re.I,
)
# Neutral transcriptional/fluorophore/histone reporter-only transgenes (no endogenous gene KO/OE)
# that merge into reference with an explicit genotype_note.
_REPORTER_TAG = (
    r"(?:(?:3x|2x|nls|er|h2b|h4|e|m|s|sf)?[- ]?"
    r"(?:gfp|yfp|cfp|rfp|mcherry|cherry|venus|tdtomato|tomato|gus|luc|luciferase))"
)
NEUTRAL_REPORTER_CONSTRUCT = re.compile(
    rf"(?<![:\w-])(?:[a-z0-9][a-z0-9_-]{{1,18}}(?:pro)?\s*::?\s*{_REPORTER_TAG}"
    rf"(?:-{_REPORTER_TAG})?(?![-_:\s]*:[a-z0-9])(?![-_][a-z0-9])"
    r"|(?-i:p(?:ER|[A-Z][A-Z0-9]{1,9}))-(?:luc|luciferase|gus)"
    r"(?![-_:\s]*:[a-z0-9])(?![-_][a-z0-9])"
    r"|empty\s+vector|vector\s+control)\b",
    re.I,
)
REPORTER_DISQUALIFIER = re.compile(
    r"\b(?:mutant|knock[- ]?(?:out|down)|ko|kd|crispr|cas9|rnai|amirna|t-?dna|salk|sail|gabi|"
    r"wisc|ems|overexpress\w*|oe|ox|xve|intact|ntf\d?|bira|complement\w*|gr-|-gr|resistant|"
    r"srdx|vp16|x|ler|landsberg|ws[-_ ]?\d?|wassilewskija|c24|cvi|bay|sha|shahdara)\b|×"
    r"|(?<![a-z0-9])(?:gfp|yfp|cfp|rfp|mcherry|venus)[-_:]"
    r"(?!(?:gfp|yfp|cfp|rfp|mcherry|venus|gus|luc)\b)[a-z][a-z0-9]{2,}"
    rf"|\b(?-i:{ALLELE})\b|\b(?-i:{OS_ALLELE})\b|(?:^|[\w\s(])-/-",
    re.I,
)
# Allowed residual words around a neutral reporter construct in a reference/WT background.
_REPORTER_ALLOWED_RESIDUAL = re.compile(
    r"\b(?:col(?:umbia)?(?:[-_ ]?0)?|nipponbare|btx[-_ ]?623|b73|wild[- ]?type|wildtype|wt|"
    r"eco(?:type)?|background|transgenic|control|reporter|marker|lines?|expressing|promoter|"
    r"construct|vector|in|and|with|of|the|a|an|"
    r"arabidopsis|thaliana|oryza|sativa|sorghum|bicolor|zea|mays|"
    r"not\s+applicable|not\s+collected|not\s+provided|missing|none|n/?a|t[1-5])\b",
    re.I,
)
# BioSample `isolate` is free text ("WT biorep 3", "iso1", "Col-rep2"), so it counts only when
# it names a mutant or transgene outright and does not also say wild type ("CRISPR wide type").
ISOLATE_MUTANT = re.compile(
    r"mutant|knock[- ]?(out|down)|\bko\b|overexpress|\boe\b|crispr|cas9|\brnai\b|amirna|"
    r"t-dna|transgen",
    re.I,
)
ISOLATE_WILD_TYPE = re.compile(r"wil?de?[- ]?type|(?<![a-z])wt(?![a-z])", re.I)
# A knockout or overexpression line as sample names write it: atac_oe_2, OE5_3, CYC-KO27-1,
# miR394A-OX. In a genotype field the accession "Ko-2", the maize line "KO679Y" and the cabbage
# "OX-heart 923" look alike, so only these forms count there: OE3, KO_PPR78, KO353C_Wk2,
# Thil_KO, at4g33780-ko-1.
LINE_CODE = re.compile(r"(?<![a-z0-9])(?:ko|oe|ox)\d{0,2}(?![a-z0-9])", re.I)
FIELD_LINE_CODE = re.compile(
    r"(?<![A-Za-z0-9])(?:KO|OE)\d{1,2}(?![A-Za-z0-9])|"
    r"(?<![A-Za-z0-9])(?:KO|OE|OX)(?:\d{1,3}[A-Z]?)?_|"
    r"(?<=[A-Za-z0-9][-_])(?:KO|OE|OX|ko|oe|ox)(?![A-Za-z0-9])"
)
GENE_ALLELE = re.compile(r"\b(at)?[a-z]{3,6}\d{1,3}[a-z]?\b", re.I)
# Strictly lowercase gene/allele patterns safe to check even inside `ecotype`/`cultivar` when
# `species.gene_names_mean_mutant` is True (e.g. pif3, npr1, tpst-1, hy5/hyh) without matching
# capitalized natural accessions (Borky1, Zdarec3, Est1, Lag1-4, Ko-2, K-oze-1).
LOWER_GENE_ALLELE = re.compile(
    rf"(?<![A-Za-z0-9])(?!(?:{ALLELE_EXCLUSIONS})\d)(?:at)?[a-z]{{3,6}}\d{{1,3}}[a-z]?(?![A-Za-z0-9])"
)
LOWER_ALLELE = re.compile(
    r"(?<![A-Za-z0-9-])(?!(?:col|ler|erecta|rep|days?|weeks?|hours?|run|set|exp|bio|tech|"
    r"line|lane|plate|batch|block|time|ctrl|mock|pool|wt|ck|sub|var|pop|acc|eco|iso)\b)"
    r"[a-z]{3,6}-[1-9]\d{0,2}(?![A-Za-z0-9])"
)
SHORT_MUTANT_PAIR = re.compile(r"(?<![A-Za-z0-9])[a-z]{2}\d{1,2}/[a-z]{2,6}\d{0,2}(?![A-Za-z0-9])")
SPECIES_ONLY_GENOTYPE = re.compile(
    r"^(?:arabidopsis(?:\s+thaliana)?|a\.\s*thaliana|"
    r"oryza\s+sativa|o\.\s*sativa|rice|"
    r"sorghum\s+bicolor|s\.\s*bicolor|sorghum|"
    r"zea\s+mays|z\.\s*mays|maize|corn)$",
    re.I,
)
WILD_TYPE = re.compile(r"(?<![a-z])(?:wild[- ]?type|wildtype|wt)(?![a-z])", re.I)
ONLY_WILD_TYPE = re.compile(r"(\s*\|?\s*(wild[- ]?type( genotype)?|wt|wildtype)\s*)+", re.I)
# Explicit "Genotype: ..." clause inside a sample description (e.g. "Genotype: wt=Col-0.
# Replicate: 1. Treatment: ... AvrRps4(... mutant)"), stopping before the next labelled sentence.
_DESC_GENOTYPE_CLAUSE = re.compile(
    r"\bgenotype\s*[:=]\s*(.+?)(?=\.\s+[A-Z][a-z]+\s*:|[|\n]|$)", re.I
)
_DESC_SEQ_TAIL = re.compile(r"\b(?:illumina|hiseq|novaseq|nextseq|miseq|bgiseq|dnbseq)\b.*$", re.I)
_GENERIC_BEFORE_MUTANT: frozenset[str] = frozenset(
    {
        "a",
        "an",
        "the",
        "of",
        "in",
        "for",
        "to",
        "and",
        "or",
        "with",
        "from",
        "by",
        "is",
        "are",
        "col",
        "col-0",
        "col0",
        "columbia",
        "arabidopsis",
        "thaliana",
        "oryza",
        "sativa",
        "rice",
        "sorghum",
        "bicolor",
        "zea",
        "mays",
        "maize",
        "plant",
        "plants",
        "seedling",
        "seedlings",
        "leaf",
        "leaves",
        "root",
        "roots",
        "shoot",
        "shoots",
        "flower",
        "flowers",
        "seed",
        "seeds",
        "wild",
        "wildtype",
        "type",
        "wt",
        "single",
        "double",
        "triple",
        "quadruple",
        "null",
        "loss",
        "homozygous",
        "heterozygous",
        "knockout",
        "knockdown",
        "crispr",
        "cas9",
        "t-dna",
        "tdna",
        "ems",
        "insertion",
        "transgenic",
        "overexpression",
        "overexpressing",
        "mutant",
        "mutants",
        "line",
        "lines",
        "four",
        "two",
        "three",
        "mediator",
        "inducible",
        "control",
        "mock",
        "treated",
        "stress",
        "corn",
    }
)
SPECIES_GENE = (
    r"(?<![A-Za-z0-9])(?:(?:At|Os|Zm|Sb)-?[A-Z][A-Za-z]{1,8}\d{1,3}[a-z]{0,2}|"
    r"(?:zm|sb)[a-z]{2,8}\d{0,3}[a-z]{0,2})(?![A-Za-z0-9])"
)
# Gene symbols of other species expressed as transgenes (ScDREB5, SiLRL1, DcCIPK24, PsNAC1).
OTHER_SPECIES_GENE = r"(?<![A-Za-z0-9])[A-Z][a-z][A-Z]{2,7}\d{1,3}[A-Za-z]?(?![A-Za-z0-9])"
# Upper-case gene symbols (RBP45A, CMT2, HYP1ox); not counters such as DAP14 or REP2.
UPPER_GENE = (
    r"(?<![A-Za-z0-9])(?!(?:DAP|DAS|DAG|DAI|DAE|HPI|DPI|HAI|REP|LANE|RUN|PLATE|BATCH|SET|DAY|"
    r"NGS|RNA|DNA|SRR|ERR|DRR|GSM|SAM|LIB|SEQ|PCR|MIX|POOL|CTRL|MOCK)\d)"
    r"[A-Z]{3,6}\d{1,3}[A-Z]?(?:-?(?:ox|oe|OX|OE|ko|KO))?(?![A-Za-z0-9])"
)
# Seed-stock lines (SALK_98205, SAIL_1234, GABI_123) and reporters with one colon (DR5:GFP).
STOCK_LINE = r"\b(?:SALK|SAIL|GABI|WiscDsLox|FLAG|GK)[_-]?\d{3,}"
REPORTER_FUSION = r"\b[A-Za-z0-9]{2,12}:(?:GFP|eGFP|YFP|CFP|RFP|GUS|LUC|mCherry|H2B)\b"
CONSTRUCT = r"[A-Za-z0-9_-]{2,18}::[A-Za-z0-9_-]+|\b35[sS]:[A-Za-z0-9_-]+"
# A study title names the line only by these strict patterns.
_STRICT_GENE_TOKEN = re.compile(rf"{SPECIES_GENE}|{OTHER_SPECIES_GENE}|{CONSTRUCT}")
# Sample titles and aliases also name lines by these.
_SAMPLE_NAME_TOKEN = re.compile(
    rf"{OTHER_SPECIES_GENE}|{UPPER_GENE}|{STOCK_LINE}|{REPORTER_FUSION}"
)
# "Mutant ZmNFYA1", "RNAseq for mutant o2": a name with a digit after the word mutant.
_WORD_AFTER_MUTANT = re.compile(
    r"\bmutants?\s+(?:of\s+|for\s+)?"
    r"(?!(?:rep|replicate|day|d|h|hr|t|time|sample|line|plant|batch|set|run|bio|tech|lane|"
    r"plate|block|group|no|n)\d)"
    r"(?-i:([a-z][a-z0-9]{0,8}\d[a-z0-9]{0,4}|[A-Z][A-Za-z]{1,8}\d{1,3}[a-z]?))(?![A-Za-z0-9])",
    re.I,
)
_FREE_TEXT_MUTANT_TOKEN = re.compile(
    rf"\b(?-i:{ALLELE})\b|\b(?-i:{OS_ALLELE})\b|"
    rf"(?-i:{LOWER_ALLELE.pattern})|(?-i:{SHORT_MUTANT_PAIR.pattern})|"
    rf"(?-i:{LOWER_GENE_ALLELE.pattern})|"
    r"\b35[sS]:[A-Za-z0-9_-]+|\b[pP][A-Za-z0-9]{2,8}:[A-Za-z0-9_-]+|"
    r"[A-Za-z0-9_-]{2,18}::[A-Za-z0-9_-]+|[A-Za-z0-9_-]{2,18}>>[A-Za-z0-9_-]+|"
    r"[a-z]{2,8}\d{0,3}-/-|"
    # gene symbols with a species prefix: ZmNFYA1, OsMADS1, Zm-Prx5, ZmWRKY53-KO, zmros1ab
    rf"{SPECIES_GENE}"
)
_WORD_BEFORE_MUTANT = re.compile(
    r"\b([a-z][a-z0-9_-]{2,20})\s+(?:(?:single|double|triple|null|crispr|t-?dna)\s+)?"
    r"(?:mutants?|knock[- ]?(?:out|down)s?|ko|overexpress\w*)\b",
    re.I,
)
# "control for KO", "Wild type (control for lsm4 mutant)": wild-type control of a mutant
# experiment (never "under the control of <promoter>").
GENOTYPE_CONTROL_FOR = re.compile(r"\(?\bcontrols?\s+for\b[^|)]*\)?", re.I)
LINEAGE_FIELD = "subspecific genetic lineage name"
LINEAGE_RANK = re.compile(r"^(?:accession|ecotype|cultivar|variety|inbred line)\s+(?=\S)", re.I)
OTHER_GENOTYPE = re.compile(r"natural|ecotype|accession|cultivar|landrace", re.I)
CROSS = re.compile(r"\bx\b|×|\w\*\w|crossed|\bf1\b|hybrid", re.I)
GERMPLASM = re.compile(r"(?<![a-z])pi ?\d{5,6}\b", re.I)
CONTROL = re.compile(
    r"^\s*(none|no|n/?a|control|ctrl|mock|untreated|normal|non[- ]?treated|well[- ]?watered|ww|"
    r"standard|optimal|ambient|day ?0|0 ?h|time ?0|baseline|unstressed|no treatment|"
    r"water(?!\s+(deficit|stress|limit\w*|withh\w*|deprivation|logg\w*)))\b"
    r"|\b(control|mock|untreated)\b",
    re.I,
)
AFTER_TREATMENT = re.compile(
    r"(?<![\w.])(?!0+\s)\d+(\.\d+)?\s*\w*\s+after\s+(\w+\s+){0,2}"
    r"(infestation|infection|inoculation|treatment|exposure|spraying)",
    re.I,
)
# Mock inoculations name the buffer they used ("inoculated with 2ul PBS").
MOCK = re.compile(r"\bmock\b|\bpbs|buffer (only|alone)|water (only|alone)", re.I)
# Growth protocols describe routine conditions too ("16 h light, 22 C, half MS"), so only
# words that name a deprivation or stress count there.
PROTOCOL_TREATED = re.compile(
    r"deficit|deficien|starvation|deprivation|limitation|drought|salt stress|\bnacl\b|"
    r"heat stress|cold stress|chilling|freezing|flood|submergence|hypoxia|infect|inocul",
    re.I,
)
# The look-behinds keep words that only contain a treatment out: wheat, sheath, Vicia faba, GABA,
# Sauvignon, juvenile, blight, basalt, BnaA02, polyethylene, cyclodextrin, the AACC genome, and
# cauliflower (Brassica oleracea var. botrytis).
TREATED = re.compile(
    r"stress|drought|(?<!ba)salt|nacl|cold|(?<![sw])heat|hypoxia|flood|osmotic|mannitol|pathogen|infect|infest|"
    r"pseudomonas|(?<!var\. )(?<!oleracea )botrytis|fungal|virus|aphid|insect|"
    r"elicitor|flg22|chitin|(?<![fg])aba\b|abscisic|"
    r"auxin|iaa|(?<!b)naa|cytokinin|gibberell|ga3|(?<!poly)ethylene|(?<!a)acc\b(?!\.)|jasmon|meja|salicyl|brassino|"
    r"treat|inhibitor|(?<!in)(?<!cyclo)dex|estradiol|herbicide|cadmium|metal|nitrogen|phosphate|deficien|deficit|"
    r"(?<!b)(?<!de)light|dark|(?<!sa)(?<!j)(?<!s)(?<!sh)uv(?!r\d)|ozone|wound|deprivation|limitation|"
    r"starvation|hours? after|h after",
    re.I,
)
# "F1 of [...] colchicine-treated SNO diploids": how a parent was made tetraploid, no treatment of
# the sample (PRJEB77194).
DOUBLED_PARENT = re.compile(r"colchicine[- ](?:treated|doubled|induced)", re.I)
# Bulk ATAC treatments: no bare light/dark (sample protocols state the photoperiod, "16 h
# light") and `dex` only as a word (not "Index" in kit names); adds regeneration designs
# (callus- and shoot-inducing media, explants), 2,4-D and infection time courses.
ATAC_TREATED = re.compile(
    r"stress|drought|(?<!ba)salt|nacl|cold|(?<![sw])heat|hypoxia|flood|osmotic|mannitol|pathogen|infect|infest|"
    r"pseudomonas|(?<!var\. )(?<!oleracea )botrytis|fungal|virus|aphid|insect|"
    r"elicitor|flg22|chitin|(?<![fg])aba\b|abscisic|"
    r"auxin|iaa|(?<!b)naa|\b2,?4-?d\b|cytokinin|gibberell|ga3|(?<!poly)ethylene|(?<!a)acc\b(?!\.)|jasmon|meja|salicyl|"
    r"brassino|treat|inhibitor|\bdex\b|dexamethasone|estradiol|herbicide|cadmium|metal|nitrogen|"
    r"phosphate|deficien|deficit|submerg|waterlog|(?<!sa)(?<!j)(?<!s)(?<!sh)uv(?!r\d)|ozone|wound|"
    r"deprivation|limitation|starvation|hours? after|h after|"
    r"\bcim\b|\bsim\b|regenerat|callus induc|hypocotyl explant|infiltrat|inoculat|\bhpi\b|\bdpi\b",
    re.I,
)
_ORGAN = r"(?:leaf|leaves|root|shoot|panicle|seed|stem|flower|anther|sheath|blade|embryo)s?"
# Callus as one item of an organ list or pool ("Total mRNAs from callus, leaf, panicle ...",
# "a mixture of 22 organs"): an atlas sample, not cell culture (rice PRJDA67119, PRJDB3605).
ORGAN_POOL = re.compile(
    rf"mixture of|\d+ organs|call(?:us|i)\s*,\s*{_ORGAN}|{_ORGAN}\s*,\s*(?:and\s+)?call(?:us|i)",
    re.I,
)
# Explicit multi-organ pools combining roots with above-ground organs (or N-organ mixtures)
# are whole-plant pools, not single-organ samples. Exclude modifiers like "shoot-borne roots",
# "root-derived shoot", "stem cell niche", and negations/removals ("no root", "roots removed").
_ABOVE_GROUND = (
    r"(?:leaf|leaves|rosettes?|shoots?(?![- ]?borne)|stems?(?!\s+cells?)|"
    r"flowers?|inflorescences?|panicles?)"
)
_POOL_SEP = r"(?:\s*(?:,|、|/|&|\+|\band\b|\bor\b)\s*(?:[a-z]+\s+){0,3})"
MULTI_ORGAN_POOL = re.compile(
    r"(?<!\bno\s)(?<!without\s)"
    rf"(?:\broots?(?![- ]?derived)\b(?:\s+tips?)?{_POOL_SEP}\b{_ABOVE_GROUND}\b"
    rf"|\b{_ABOVE_GROUND}\b(?:\s+(?:tips?|blades?|bases?))?{_POOL_SEP}\broots?\b)"
    r"(?![^|;\n]{0,25}\b(?:removed|excised|excluded)\b)"
    r"|\bmixture\s+of\b|\b\d+\s+organs\b",
    re.I,
)
# Generic NCBI BioSample placeholders that must not trigger `whole plant`.
GENERIC_TISSUE_BOILERPLATE = re.compile(
    r"\b(?:plant|generic|mimarks\s+specimen|migs\s+eukaryotic)\s+sample\s+from\b[^|;\n]*"
    r"|\bplant\s+structure\s+development\s+stage\b",
    re.I,
)
SAM_TISSUE = re.compile(r"\bsam\b", re.I)
NUCLEI_TISSUE = re.compile(L + r"nuclear\s+rna|nuclei|nucleus|nucleoplasm\w*" + R, re.I)
# First match wins, in this order; "shoot" alone is checked after leaf and stem.
TISSUES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (name, re.compile(pattern, re.I))
    for name, pattern in (
        # "suspension" alone also names bacterial inocula in protocol text (PRJEB13938).
        (
            "cell culture",
            r"protoplast|cell culture|cell suspension|suspension cultur\w*|suspension cells?|"
            r"callus|cell line",
        ),
        ("pollen", r"pollen"),
        ("seedling", r"seedling|seeding\b"),
        (
            "seed",
            r"(?<![a-z0-9])seeds?(?![a-z0-9])|seed[ _-]|embryo|endosperm|"
            r"silique|grain|kernel|caryopsis",
        ),
        # Vegetative axillary/tiller/lateral buds are shoot, not flower.
        ("shoot", r"(?:axillary|tiller(?:ing)?|lateral|shoot|vegetative)[- ]+buds?"),
        (
            "flower",
            r"flower(?!ing\s+(?:stage|time|phase|period))|inflorescence|floral|bud|panicle|"
            r"spikelet|floret|lemma|palea|glume|rachis|tassel|"
            r"(?<![a-z0-9])ear(?![ -]?(?:leaf|leaves|blade|sheath|node|internode|stalk))"
            r"(?![a-z0-9])|anther|pistil|stamen|petal|sepal|carpel|"
            r"(?<![a-z0-9])ovules?(?![a-z0-9])|meristem.*infl",
        ),
        ("root", r"root"),
        (
            "shoot",
            r"shoot\s+apic(?:es|al)|shoot\s+apex|(?<![a-z0-9])apex(?![a-z0-9])|"
            r"apical\s+(?:meristem|shoot|bud|part|tip|region)|meristem|tiller|growing ?point",
        ),
        ("leaf", r"leaf|leaves|rosette|cotyledon|mesophyll|guard cell|blade|sheath"),
        (
            "stem",
            r"(?<![a-z0-9])stems?(?!\s+cells?)(?![a-z0-9])|"
            r"internode|peduncle|hypocotyl|culm|stalk|rind|pith",
        ),
        ("shoot", r"shoot"),
        (
            "whole plant",
            r"\bwhole\s+plants?\b|\bentire\s+plants?\b|"
            r"\baerial(?:\s+(?:part|tissue|portion|organ)s?)?\b|\babove[- ]?ground\b",
        ),
    )
)

# Library selections that are not RNA-seq of total or poly(A) RNA.
OTHER_SELECTIONS = {"CAGE", "DNase", "Hybrid Selection", "HMPR", "ChIP", "MNase"}
# Assays named in a run's own titles: (pattern, label). First match wins.
ASSAYS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(L + pattern + R, re.I), label)
    for pattern, label in (
        (r"smar-?2?c2|rampage|tss-?seq|csrna|strt|oligo-?capping|cage|cap-?seq", "TSS"),
        (
            r"scrna(-?seq)?|snrna-?seq|single[- ]cell|single[- ]nucle\w*|drop-?seq|"
            r"10x[- ]?(genomics|chromium)|chromium",
            "single-cell",
        ),
        (
            r"spatial(?:ly)?[- ]?(?:transcriptom\w*|rna[- ]?seq|gene expression|barcod\w*|"
            r"profiling)|visium|stereo-?seq|slide-?seq|gast-?seq|grid-?seq|merfish|seqfish|hdst",
            "spatial transcriptomics",
        ),
        (r"pat-?seq", "PAT-seq, poly(A) tails"),
        (
            r"quant-?seq|3' ?mrna-?seq|3end|3'-?end|pas-?seq|polya-?seq|tail-?seq|flep-?seq",
            "3' end",
        ),
        (r"tif-?seq", "TIF-seq"),
        (r"nanopare|pare|degradome|peat|gmuct", "degradome"),
        (r"m6a[- ]?ip|merip", "m6A IP"),
        (r"rip|clip|iclip|immunoprecipitat\w*|tert ip|[a-z0-9]+ ip", "IP"),
        (r"ribo-?seq|ribosome profiling|footprint\w*", "ribosome profiling"),
        (r"polysom\w*", "polysome"),
        (r"trap|trap-?seq|translatome|(?:hf[-_ ]?)?rpl18[-_ ]ip", "translatome"),
        (r"nascent|gro-?seq|pro-?seq|net-?seq", "nascent RNA"),
        (r"dms|structure-?seq|icshape", "RNA structure"),
        (r"small ?rna|srna|mirna|intermediate[- ]sized? rna(?:-?seq)?", "small RNA"),
        (r"ds-?rna[-_ ]*(?:enrich\w*|seq)", "double-stranded RNA"),
        (r"delta-?seq", "DeLTa-seq"),
        (r"chip", "ChIP"),
        (r"iso-?seq|nanopore|direct rna", "long-read"),
        (r"circ-?rna|rnase r", "circular RNA"),
        (
            r"nuclear rna|nuclei|nucleus|nucleoplasm\w*|cytosol\w*|"
            r"chromatin[-_ ]*(bound|associated|attached|enriched|fraction\w*|rna|rep\w*)",
            "subcellular fraction",
        ),
    )
)
SPATIAL_STUDY = re.compile(
    L + r"spatial[- ]?(?:transcriptom\w*|rna[- ]?seq)|visium|stereo-?seq|slide-?seq|"
    r"gast-?seq|grid-?seq" + R,
    re.I,
)
POLYSOME_STUDY = re.compile(L + r"polysom\w*|translatome" + R, re.I)
POLYSOME_ABBREV = re.compile(L + r"poly" + R, re.I)
# Libraries in a bulk ATAC search that are not plain bulk ATAC: controls (input, genomic DNA,
# Tn5 on naked DNA), other chromatin assays and single-cell or capture designs. The right
# boundary allows digits ("input1"); "gDNA" is often glued to a sample name ("Col0_WTgDNA").
ATAC_ASSAY = re.compile(
    r"(?<![a-z0-9])(input|gdna|genomic dna|naked dna|purified dna|tn5 (only|control)|"
    r"chip|cut[ _-]?(&|and|n)?[ _-]?(run|tag)|mnase|dnase|faire|moa-?seq|hi-?c|bs-?seq|bisulfite|"
    r"rna-?seq|sc-?atac|snatac|sci-?atac|single[- ]?(cell|nucle)|spatial[- ]?atac|visium|"
    r"stereo-?seq|slide-?seq|10x|plate ?\d|ribo|nanopore|long[- ]read)(?![a-z])",
    re.I,
)
GLUED_GDNA = re.compile(r"(gdna)(?![a-z])", re.I)
ATAC_SELECTIONS = {"ChIP", "DNase", "MNase"}
SHAPE = re.compile(r"(?<![A-Za-z0-9])SHAPE(?![A-Za-z0-9])")  # upper case only: "leaf shape"
TRANSGENE = re.compile(
    L + r"expressing|overexpress\w*|over ?expression|over-?expressing|transgenic|35s|"
    r"crispr|cas9|amirna|rnai|knock-?down|knock-?out|complemented|complementation|gfp|yfp|"
    r"mcherry|oe|ox|ko|kd|mutants?|t-?dna|ems|irradiat\w*|"
    # inducible and tagged lines: VP16-GR, pER8-LEC2, GVG-NtMEK2DD, HyperTRIBE, VPS34 DN line
    r"[a-z0-9]+-gr|per8|gvg|hypertribe|dn|dominant[- ]negative" + R,
    re.I,
)
# A sample alias that is an accession or a GEO/ArrayExpress id says nothing about the sample.
ACCESSION_ALIAS = re.compile(r"^(sam[nde][a-z]?\d|gsm\d|[sed]rs\d|e-[a-z]+-\d+:?$)", re.I)
# A mutant allele as aliases write it, in lower case (pad4-1 in bon123pad4-1, gsnor1-3, ga1-13).
# Upper case is a protein, element or treatment (ENO2-1 protein, Pb0-1 lead, MAC5-1), and
# replicate, batch, control and treatment tokens look the same (rep1-2, ck1-0, flg22-2).
ALIAS_ALLELE = re.compile(rf"(?<![a-zA-Z])({ALLELE})(?![a-zA-Z0-9])")
# Within-study title rules (from the ATAC curation): markers other titles of the study use.
TITLE_WILD_TYPE = r"(?<![a-z])(wt|wild[- ]?type|wildtype)(?![a-z])"
TITLE_MUTANT = re.compile(
    r"(?<![a-z])(mutant|gfp|rfp|yfp|ntf|intact|knock-?out|overexpress\w*|oe)(?![a-z])", re.I
)
SEQUENCING_PREFIX = re.compile(r"^.*?sequencing(: GSM\d+:)?:?")


@dataclass(frozen=True)
class SampleClass:
    genotype: str
    treatment: str
    tissue: str
    genotype_text: str = ""
    treatment_text: str = ""
    tissue_text: str = ""
    tissue_po: str = ""
    tissue_basis: str = ""
    treatment_canonical: str = ""
    treatment_basis: str = ""
    treatment_dose: str = ""
    treatment_timepoint: str = ""
    peak_effect: str = ""
    # The genotype was corrected in data/study_labels.tsv: no title raises a doubt about it.
    genotype_settled: bool = False


_SENTENCE_BREAK = re.compile(r"[a-z]{2,}\.\s+[A-Z]")
_PROTOCOL_SENTENCE_SPLIT = re.compile(r"[.;\n]+")


def _short_sample_label(text: str | None) -> str:
    """Keep a free-text description for treatment fallback only when it is a short single-line
    sample label, not a `Protocols:` dump or multi-sentence methods/abstract paragraph."""
    value = (text or "").strip()
    if (
        not value
        or len(value) > 120
        or value.lower().startswith("protocols:")
        or _SENTENCE_BREAK.search(value)
    ):
        return ""
    return value


def joined(*values: str | None) -> str:
    return " | ".join(v for v in values if v and v.strip() and v.strip().lower() not in EMPTY)


def usable(run: Run) -> str:
    """Why a run is not bulk short-read RNA-seq by its ENA fields, or ''."""
    if run.get("library_source") != "TRANSCRIPTOMIC":
        return f"library source {run.get('library_source') or 'not stated'}"
    if run.get("instrument_platform") not in SHORT_READ:
        return f"not short-read ({run.get('instrument_platform') or 'platform not stated'})"
    if run.get("library_selection") == "size fractionation":
        return "small RNA (size fractionation)"
    if not run.get("sample_accession"):
        return "no sample accession"
    return ""


def lineage_name(attributes: Mapping[str, str]) -> str:
    """The line in ENA's own field for one ("subspecific genetic lineage name"), without the rank
    some records repeat in it ("Accession Col-0"). For 1,034 samples no other field names it."""
    return LINEAGE_RANK.sub("", attributes.get(LINEAGE_FIELD, "").strip())


def classify_sample(
    species: Species,
    sample: Sample,
    run: Run,
    treated: re.Pattern[str] = TREATED,
    more_genotype: Sequence[str] = (),
    more_descriptive: Sequence[str] = (),
) -> SampleClass:
    """Genotype, treatment and tissue of a sample from its attributes and one of its runs.
    `treated` names treatments; `more_genotype` adds attribute names read as genotype and
    `more_descriptive` run fields read as description (titles)."""
    a = sample.attributes
    codes = sample_codes(species.folder, sample, run)
    for name, (value, instead) in codes.items():
        if instead:
            # ENA repeats some sample fields on the run, and a tissue has several.
            same = dict.fromkeys((name, *SAME_FIELD.get(name, ())), "")
            a, run = {**a, **same}, {**run, **same}
        if instead or not a.get(name):
            a = {**a, name: value}
    mutant_source = joined(
        a.get("genotype"),
        a.get("genotype/variation"),
        a.get("strain"),
        run.get("strain"),
        a.get("line"),
        *(a.get(name) or run.get(name) for name in more_genotype),
    )
    accession_source = joined(
        a.get("ecotype"),
        a.get("ecotype/background"),
        a.get("cultivar"),
        run.get("ecotype"),
        run.get("cultivar"),
    )
    lineage = "" if accession_source else lineage_name(a)
    accession_source = accession_source or lineage
    genotype_text = joined(mutant_source, accession_source)
    # ENA's lineage field gives the background: a mutant is then named by the title or the
    # description only ("met1 mutant", PRJEB53354), or by data/study_labels.tsv.
    background_only = bool(lineage) and not mutant_source
    mutant_check = GENOTYPE_CONTROL_FOR.sub("", mutant_source).strip(" ()|")
    clean_genotype_text = joined(
        *(
            part
            for part in (
                p.strip() for p in joined(mutant_check, accession_source).split("|") if p.strip()
            )
            if not SPECIES_ONLY_GENOTYPE.fullmatch(part)
        )
    )
    sample_own_desc = joined(
        sample.title,
        sample.description,
        a.get("sample comment"),
        a.get("source_name"),
        run.get("sample_title"),
        *(run.get(name) for name in more_descriptive),
    )
    experiment_desc = run.get("experiment_title") or ""
    descriptive = joined(sample_own_desc, experiment_desc)
    treatment_fallback = joined(
        sample.title,
        _short_sample_label(sample.description),
        a.get("source_name"),
        run.get("sample_title"),
        run.get("experiment_title"),
        *(run.get(name) for name in more_descriptive),
    )
    # Run case-insensitive bare gene-name heuristics only on genotype/line fields; on
    # `ecotype`/`cultivar`, require strictly lowercase mutant alleles (pif3, npr1, tpst-1,
    # hy5/hyh) so TitleCase natural ecotypes (Borky1, Zdarec3, Est1, Lag1-4) stay ecotypes.
    gene_allele = species.gene_names_mean_mutant and (
        (
            bool(mutant_check)
            and (
                (
                    bool(GENE_ALLELE.search(mutant_check))
                    and not re.search(r"\bcol\d|wild[- ]?type|\bwt\b", mutant_check, re.I)
                )
                or bool(LOWER_ALLELE.search(mutant_check))
                or bool(SHORT_MUTANT_PAIR.search(mutant_check))
            )
        )
        or (
            bool(accession_source)
            and (
                (
                    bool(LOWER_GENE_ALLELE.search(accession_source))
                    and not re.search(r"\bcol\d|wild[- ]?type|\bwt\b", accession_source, re.I)
                )
                or bool(LOWER_ALLELE.search(accession_source))
                or bool(SHORT_MUTANT_PAIR.search(accession_source))
            )
        )
    )
    # A known accession is one whatever its shape (Sku5, Est1; exact lookup, issue #50).
    gene_allele = gene_allele and not genotype_terms.only_accessions(species.folder, genotype_text)
    isolate = a.get("isolate") or ""
    mutant = (
        bool(MUTANT.search(mutant_check))
        or bool(EXPLICIT_MUTANT.search(accession_source))
        or any(term.search(clean_genotype_text) for term in species.mutant_terms)
        or (
            bool(ISOLATE_MUTANT.search(isolate) or LINE_CODE.search(isolate))
            and not ISOLATE_WILD_TYPE.search(isolate)
        )
        or (
            bool(FIELD_LINE_CODE.search(genotype_text))
            and not ISOLATE_WILD_TYPE.search(genotype_text)
        )
    )
    # a bare "MT" or "mut" in the genotype field, beside "WT" samples of the same study
    bare_mutant = re.fullmatch(r"\s*(mt|mut)\s*", a.get("genotype") or "", re.I)
    # When BioSample genotype fields are empty, check the sample's own title/description before
    # experiment_title: an explicit "Genotype: ..." clause or sample-level WT/reference marker
    # (e.g. WT_CON_A in PRJEB33339, Col_0 in PRJEB47979, wt=Col-0 in PRJEB34959, Est_WT in
    # PRJEB53354) must not be overridden by a study-wide experiment title mentioning mutants.
    desc_clause = _DESC_GENOTYPE_CLAUSE.search(sample_own_desc)
    desc_geno_scope = desc_clause.group(1).strip() if desc_clause else sample_own_desc
    own_wt_or_ref = bool(
        desc_geno_scope
        and (WILD_TYPE.search(desc_geno_scope) or species.reference.search(desc_geno_scope))
    )
    desc_mutant = (not genotype_text or background_only) and (
        bool(MUTANT.search(desc_geno_scope))
        or (not own_wt_or_ref and bool(MUTANT.search(experiment_desc)))
    )
    full_gt_with_isolate = joined(genotype_text, isolate and f"isolate: {isolate}")
    reporter = neutral_reporter_label(full_gt_with_isolate)
    if reporter and (not accession_source or bool(species.reference.search(accession_source))):
        genotype = f"reference ({species.reference_genotype})"
    elif mutant or gene_allele or bare_mutant or desc_mutant:
        genotype = "mutant / transgenic"
    elif CROSS.search(clean_genotype_text):
        genotype = "other accession / cultivar"
    elif species.reference.search(
        clean_genotype_text or (desc_geno_scope if desc_clause else descriptive)
    ):
        genotype = f"reference ({species.reference_genotype})"
    elif ONLY_WILD_TYPE.fullmatch(clean_genotype_text) or (
        not clean_genotype_text
        and WILD_TYPE.search(desc_geno_scope if desc_clause else descriptive)
    ):
        genotype = "wild type, accession not stated"
    elif (
        clean_genotype_text
        or WILD_TYPE.search(descriptive)
        or OTHER_GENOTYPE.search(descriptive)
        or GERMPLASM.search(descriptive)
    ):
        genotype = "other accession / cultivar"
    else:
        genotype = "not stated"

    # A field that is nothing but known gene symbols in lower case (hy5, clf/swn, maize rth3) is
    # a mutant, not a cultivar, whatever its shape (exact lookup, issue #50).
    if genotype == ECOTYPE_CLASS and genotype_terms.names_mutant(species.folder, genotype_text):
        genotype = "mutant / transgenic"

    if genotype == "mutant / transgenic" and (not genotype_text or background_only):
        inferred_mut = extract_named_mutant_from_text(desc_geno_scope)
        if inferred_mut:
            genotype_text = joined(inferred_mut, genotype_text)

    genotype_text = joined(genotype_text, isolate and f"isolate: {isolate}")[:200]
    genotype = stated_genotype_class(
        species, genotype, genotype_terms.lookup(species.folder, genotype_text)
    )

    treatment_text = joined(
        *(
            value
            for value in (
                a.get("treatment"),
                a.get("stimulus"),
                a.get("stress"),
                a.get("condition"),
                a.get("experimental_factor"),
                run.get("experimental_factor"),
            )
            if value and not NOT_A_TREATMENT.fullmatch(value)
        )
    )
    # A growth protocol or stage can state a treatment that the treatment field denies
    # ("treatment: No treatment", "growth_protocol: Phosphorous deficit"; "dev_stage: 4 days
    # after aphid infestation"). Sentence-scope growth protocols so routine stratification,
    # sterilization, or ambient growth sentences do not leak into treatment_text.
    condition = joined(a.get("growth_protocol"), a.get("growth protocol"))
    stage = joined(a.get("dev_stage"), a.get("development stage"), run.get("dev_stage"))
    proto_hits = [
        part.strip()
        for part in _PROTOCOL_SENTENCE_SPLIT.split(condition)
        if part.strip()
        and PROTOCOL_TREATED.search(part)
        and not CONTROL.search(part)
        and not MOCK.search(part)
    ]
    stage_treated = bool(AFTER_TREATMENT.search(stage))
    if proto_hits or stage_treated:
        treatment = "treated"
        treatment_text = joined(treatment_text, *proto_hits, stage if stage_treated else "")
    elif treatment_text:
        treatment = (
            "control / untreated"
            if CONTROL.search(treatment_text)
            else "treated"
            if treated.search(treatment_text)
            else "other condition"
        )
    else:
        clean_desc = treatment_ontology.strip_photoperiod(treatment_fallback)
        clean_desc = DOUBLED_PARENT.sub(" ", clean_desc)
        treatment = "treated" if treated.search(clean_desc) else "not stated"

    # Tissue fields decide; source, stage and titles are fallbacks, since a stage such as
    # "between anthesis and seed set" names other organs.
    sources = [
        joined(
            a.get("tissue"),
            a.get("tissue_type"),
            run.get("tissue_type"),
            a.get("cell type"),
            run.get("cell_type"),
        ),
        joined(a.get("source_name"), a.get("isolation_source")),
        joined(a.get("dev_stage"), a.get("development stage"), run.get("dev_stage")),
        descriptive,
    ]
    tissue, tissue_po, tissue_basis = tissue_match(sources, species.folder)
    curated = curated_treatment(species.folder, run)
    settled, settled_stimulus = (
        ("", "")
        if curated
        else study_treatments(species.folder).get(run.get("run_accession", ""), ("", ""))
    )
    if curated:
        treatment = "treated"
        treatment_text = joined(curated, treatment_text)
    elif settled == CURATED_CONTROL:
        treatment = "control / untreated"
    elif settled and settled != NO_TREATMENT:
        treatment, treatment_text, treatment_fallback = "treated", settled, ""
    canon = treatment_ontology.canonicalize(
        treatment,
        treatment_text,
        fallback_text=treatment_fallback,
        study_text=run.get("study_title", ""),
    )
    stimulus = curated_stimulus(species.folder, run) if curated else settled_stimulus
    if CURATED_CONTROL in (stimulus, settled):
        # The record states the study's treatment for its controls too ("heat" at 25 C).
        treatment = "control / untreated"
        canon = treatment_ontology.CanonicalTreatment(
            "control", is_control=True, basis=treatment_ontology.BASIS_CURATED
        )
    elif stimulus:
        # Named with the evidence: the cached model answer or the patterns misread the text
        # ("Non-Pi stress" as no stress, "28C" growth conditions as heat).
        alone = treatment_ontology.by_patterns("treated", curated or settled)
        canon = replace(
            canon,
            canonical=stimulus,
            dose=alone.dose,
            timepoint=alone.timepoint,
            is_control=False,
            basis=treatment_ontology.BASIS_CURATED,
        )
    if codes.get("treatment") == ("", True) or settled == NO_TREATMENT:
        # What the record calls a treatment is none; nothing else may read one into it.
        treatment = "not stated"
        canon = treatment_ontology.CanonicalTreatment("", basis=treatment_ontology.BASIS_CURATED)
    elif canon.is_control and not curated:
        treatment = "control / untreated"
    elif canon.basis == treatment_ontology.BASIS_MODEL and treatment == "control / untreated":
        # The model read a stimulus in a text a control word matched ("mock vs. NaCl").
        treatment = "treated"
    elif treatment == "treated" and not treatment_text and canon.canonical:
        treatment_text = treatment_ontology.describe(canon)
    elif treatment == "not stated" and canon.canonical:
        # A pattern found the stimulus in a title. Read study by study, two in three such runs
        # were treated, one in five were the controls, and the rest compared no treatment.
        treatment = UNCERTAIN_TREATMENT
    tissue_text = next((s for s in sources if s), "")
    named = study_labels(species.folder).get(run.get("run_accession", ""), {})
    if (found := named.get("tissue")) and (found.instead or tissue == "not stated"):
        tissue, tissue_text, tissue_basis = found.kind, found.value, tissue_terms.BASIS_STUDY
        close, term = tissue_terms.term_match(found.value)
        tissue_po = term if close == found.kind else tissue_terms.CLASS_PO[found.kind]
    found = named.get("genotype")
    settled_line = bool(found and found.instead)
    if found and not found.instead and found.kind == "mutant" and genotype == "mutant / transgenic":
        genotype_text = joined(found.value, genotype_text)[:200]  # the record names no gene
    elif found and (
        found.instead or genotype in UNNAMED_LINE or (found.kind == "mutant" and background_only)
    ):
        name = found.value
        if not (found.instead and found.kind == "mutant"):
            name = line_name(species.folder, run.get("study_accession", ""), name)
        keep = lineage if background_only and not found.instead else ""
        genotype_text = joined(name, keep)[:200]
        if found.kind == "mutant":
            genotype = "mutant / transgenic"
        elif found.kind == "not stated":
            wild = WILD_TYPE.search(found.value)
            genotype = "wild type, accession not stated" if wild else "not stated"
            genotype_text = ""
        elif found.kind != "other line" and species.reference.search(found.value):
            genotype = f"reference ({species.reference_genotype})"
        else:
            genotype = ECOTYPE_CLASS
    return SampleClass(
        genotype=genotype,
        treatment=treatment,
        tissue=tissue,
        genotype_text=genotype_text,
        treatment_text=treatment_text[:200],
        tissue_text=tissue_text[:200],
        tissue_po=tissue_po,
        tissue_basis=tissue_basis,
        treatment_canonical=canon.canonical,
        treatment_basis=canon.basis,
        treatment_dose=canon.dose,
        treatment_timepoint=canon.timepoint,
        genotype_settled=settled_line,
    )


class SampleCode(NamedTuple):
    """One entry of data/sample_codes.yaml."""

    match: re.Pattern[str]
    runs: frozenset[str]
    instead: bool
    values: dict[str, str]


# What some records write in the treatment field instead of one: the replicate or the assay.
NOT_A_TREATMENT = re.compile(
    r"\W*(?:(?:bio(?:logical)?\W*)?rep(?:licate|eat)?s?\W*\d+|atac(?:\W?seq)?|rna\W?seq|tde1|tn5)\W*",
    re.I,
)

# Fields that say the same as another, cleared with it.
SAME_FIELD = {"tissue": ("tissue_type", "cell type", "cell_type", "source_name")}


@cache
def _sample_codes() -> dict[str, dict[str, list[SampleCode]]]:
    data = yaml.safe_load((DATA / "sample_codes.yaml").read_text()) or {}
    return {
        folder: {
            study: [
                SampleCode(
                    re.compile(entry.pop("match", "")),
                    frozenset(entry.pop("runs", ())),
                    entry.pop("instead", False),
                    entry,
                )
                for entry in entries
            ]
            for study, entries in studies.items()
        }
        for folder, studies in data.items()
    }


def sample_codes(folder: str, sample: Sample, run: Run) -> dict[str, tuple[str, bool]]:
    """Attributes the codes in the sample's title, alias, description or experiment title state
    (data/sample_codes.yaml), each with whether it stands instead of the record's own; each
    pattern is read on the first of these it matches."""
    entries = _sample_codes().get(folder, {}).get(run.get("study_accession", ""), [])
    if not entries:
        return {}
    texts = (
        sample.title or run.get("sample_title") or "",
        run.get("sample_alias") or "",
        sample.description or "",
        run.get("experiment_title") or "",
    )
    found: dict[str, tuple[str, bool]] = {}
    for code in entries:
        if code.runs and run.get("run_accession") not in code.runs:
            continue
        match = next((m for m in map(code.match.search, texts) if m), None)
        if match:
            for name, value in code.values.items():
                found[name] = (match.expand(value), code.instead)
    return found


# In data/treatments.yaml: the runs are the study's untreated controls, whatever their text says.
CURATED_CONTROL = "control"
NO_TREATMENT = "none"  # the study compares no treatment for these runs


@cache
def curated_treatments(folder: str) -> dict[str, str]:
    """data/treatments.yaml for one species: run or study accession -> treatment."""
    data = yaml.safe_load((DATA / "treatments.yaml").read_text()) or {}
    table: dict[str, str] = {}
    for entry in data.get(folder) or []:
        for key in entry.get("runs") or [entry["study"]]:
            table[key] = entry["treatment"]
    return table


@cache
def study_treatments(folder: str) -> dict[str, tuple[str, str]]:
    """data/study_treatments.tsv for one species: run -> (treatment, stimulus). The treatment is
    "control", "none" where the study compares no treatment, or its name; the stimulus is its
    ontology term, empty where the name is read as any other text. The records of these runs
    leave their treatment open or name the study's for its controls too; each was settled on
    the whole study, whose words the table quotes."""
    with (DATA / "study_treatments.tsv").open(newline="") as handle:
        rows = [r for r in csv.DictReader(handle, delimiter="\t") if r["species"] == folder]
    return {run: (row["treatment"], row["stimulus"]) for row in rows for run in row["runs"].split()}


class StudyLabel(NamedTuple):
    """A tissue or line of data/study_labels.tsv: its class and its name in the source's words."""

    kind: str
    value: str
    instead: bool = False


@cache
def study_labels(folder: str) -> dict[str, dict[str, StudyLabel]]:
    """data/study_labels.tsv for one species: run -> {"tissue" or "genotype": label}. The archive
    records of these runs name no tissue or no line; the paper, a sample table or the study's
    own sample names do, and the table quotes them. A label replaces what a record says only
    when `instead` is yes: the record contradicts its own title or the paper (a tissue field
    that says leaf for "45min_root_N_Rep3", a cultivar field that holds the sample's code).
    A line with another parent's DNA is an "other line", also when its name holds the
    reference's ("B73-QTL", "Col-0 × Tsu-1")."""
    table: dict[str, dict[str, StudyLabel]] = {}
    with (DATA / "study_labels.tsv").open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            if row["species"] == folder:
                label = StudyLabel(row["class"], row["value"], row["instead"] == "yes")
                for run in row["runs"].split():
                    table.setdefault(run, {})[row["field"]] = label
    return table


@cache
def _named_by_study() -> dict[str, dict[str, str]]:
    """run -> {"tissue", "genotype" or "treatment": name} of data/study_labels.tsv and
    data/study_treatments.tsv, whatever the species."""
    table: dict[str, dict[str, str]] = {}
    with (DATA / "study_treatments.tsv").open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            for run in row["runs"].split():
                table.setdefault(run, {})["treatment"] = row["treatment"]
    with (DATA / "study_labels.tsv").open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            for run in row["runs"].split():
                table.setdefault(run, {})[row["field"]] = row["value"]
    return table


def shared_biosamples(rows: Iterable[Mapping[str, str]]) -> set[str]:
    """BioSamples that stand for several samples: the study names more than one line, tissue
    or treatment for the runs of one record (litchi SAMD01666224 holds 36 runs of two cultivars,
    melon SAMN02837591 runs with and without iron)."""
    names: dict[tuple[str, str], set[str]] = defaultdict(set)
    for row in rows:
        for field, value in _named_by_study().get(row.get("run", ""), {}).items():
            names[(row.get("sample") or "").strip(), field].add(value)
    return {sample for (sample, _), values in names.items() if sample and len(values) > 1}


UNNAMED_LINE = frozenset({"not stated", "wild type, accession not stated"})


def line_name(folder: str, study: str, value: str) -> str:
    """A line's name for the genotype text. A code (48, L443, V3) means a line only within its
    study, so the study is written beside it: line 48 of two studies is not one line."""
    code = any(c.isdigit() for c in value) or len(value) <= 3
    if not study or not code or genotype_terms.accession(folder, value)[0]:
        return value
    return f"{value} ({study})"


def curated_treatment(folder: str, run: Run) -> str:
    """A treatment that only the study text states, from data/treatments.yaml, or ''."""
    table = curated_treatments(folder)
    return table.get(run.get("run_accession", ""), "") or table.get(
        run.get("study_accession", ""), ""
    )


@cache
def curated_stimuli(folder: str) -> dict[str, str]:
    """data/treatments.yaml for one species: run or study accession -> the stimulus an entry
    names, for a treatment whose text the cached model answer and the patterns misread."""
    data = yaml.safe_load((DATA / "treatments.yaml").read_text()) or {}
    known = treatment_ontology.term_ids() | {"other", CURATED_CONTROL}
    table: dict[str, str] = {}
    for entry in data.get(folder) or []:
        if not (stimulus := entry.get("stimulus")):
            continue
        parts = stimulus.split("+")
        if not known.issuperset(parts) or (CURATED_CONTROL in parts and len(parts) > 1):
            raise ValueError(f"treatments.yaml: unknown stimulus {stimulus!r} ({entry['study']})")
        for key in entry.get("runs") or [entry["study"]]:
            table[key] = stimulus
    return table


def curated_stimulus(folder: str, run: Run) -> str:
    """The stimulus data/treatments.yaml names for the run, or ''."""
    table = curated_stimuli(folder)
    return table.get(run.get("run_accession", ""), "") or table.get(
        run.get("study_accession", ""), ""
    )


def stated_genotype_class(species: Species, rules: str, stated: genotype_terms.Terms) -> str:
    """The genotype class given the rules' class and the model's reading of the same text
    (genotype_terms.lookup). The model finds mutants the rules took for cultivars (pifq, ap1cal)
    and fields that state no genotype (Tolerant, sweet sorghum). It never clears a mutant the
    rules found, unless the text is a cross that names no gene (LerxC24), nor a reference:
    either may rest on a title the model has not read."""
    kind = stated.kind
    if kind == genotype_terms.KIND_MUTANT:
        return "mutant / transgenic"
    if kind == genotype_terms.KIND_CROSS:
        keep = rules == "mutant / transgenic" and bool(stated.gene_names)
        return rules if keep else ECOTYPE_CLASS
    if rules not in {ECOTYPE_CLASS, "wild type, accession not stated", "not stated"}:
        return rules
    if kind == genotype_terms.KIND_ACCESSION:
        named = stated.accession
        if named == species.reference_genotype or species.reference.search(named):
            return f"reference ({species.reference_genotype})"
        return ECOTYPE_CLASS
    if kind == genotype_terms.KIND_WILD_TYPE:
        return "wild type, accession not stated"
    if kind == genotype_terms.KIND_NONE and rules == ECOTYPE_CLASS:
        return "not stated"
    return rules


def is_reference(value: SampleClass) -> bool:
    return value.genotype.startswith("reference")


UNCERTAIN = "uncertain (title suggests mutant)"
# The run's only sign of a treatment is that its title lacks the control word of the study's other
# titles. In a study of lines, organs or stages with a few "CK" or "0h" samples that says nothing:
# in 60 studies drawn from the sheets of Dec 2026 about a third were not treatments at all.
# Neither does a bare time ("24h"): it may be a stage, a time of day or a mock sample's.
UNCERTAIN_TREATMENT = "uncertain (title suggests treatment)"
TITLE_TREATED = re.compile(r"title: treat\w*", re.I)  # "treated with 10 mM MgCl2" names a mock
TITLE_TIME = re.compile(r"title: \d+ ?(?:h|hr|min)", re.I)
LACKS_CONTROL = "title lacks the control marker of the study's other titles"
UNRESOLVED_METADATA: frozenset[str] = frozenset(
    {"", "not stated", "uncertain", UNCERTAIN_TREATMENT}
)
UNRESOLVED_GENOTYPES: frozenset[str] = frozenset(
    {
        "",
        "uncertain",
        "not stated",
        "wild type, accession not stated",
        UNCERTAIN,
    }
)


def genotype_label(
    value: SampleClass | None, curated: str = "", flags: Sequence[str] = ()
) -> tuple[str, str]:
    """The run's genotype label and the evidence behind it, for the runs-qc columns
    `genotype_class` and `genotype_note`. Genotype labels runs and does not leave them out
    (policy 2026-11-30): mutants, transgenics, other accessions and genotypes nobody states
    are kept and marked. A curated genotype exception ("genotype: mutant / transgenic (...)")
    sets the label; a reference sample whose titles or alias suggest a mutant or transgene
    (`flags`: StudyTitles.flag, transgene_flag, alias_flag) is labelled UNCERTAIN."""
    if curated.startswith("genotype: "):
        return curated.removeprefix("genotype: ").split(" (")[0], curated
    if value is None:
        return "", ""
    if not is_reference(value):
        return value.genotype, value.genotype_text
    if value.genotype_settled:
        return "reference", ""
    reporter = neutral_reporter_label(value.genotype_text)
    if reporter:
        return "reference", f"neutral reporter line ({reporter})"
    flag = next((f for f in flags if f), "")
    return (UNCERTAIN, flag) if flag else ("reference", "")


def titles(run: Run) -> str:
    return f"{run.get('experiment_title', '')} | {run.get('sample_title', '')}"


def assay_flag(run: Run) -> str:
    """'not standard RNA-seq (...)' when the library selection or the run's own titles name
    another assay, or ''."""
    if run.get("library_selection") in OTHER_SELECTIONS:
        return f"not standard RNA-seq (selection {run['library_selection']})"
    text = titles(run)
    for pattern, label in ASSAYS:
        if pattern.search(text):
            return f"not standard RNA-seq ({label})"
    if SHAPE.search(text):
        return "not standard RNA-seq (RNA structure)"
    if SPATIAL_STUDY.search(run.get("study_title", "")):
        return "not standard RNA-seq (spatial transcriptomics)"
    if POLYSOME_STUDY.search(run.get("study_title", "")) and POLYSOME_ABBREV.search(text):
        return "not standard RNA-seq (polysome)"
    return ""


def atac_assay_flag(run: Run, *titles: str) -> str:
    """'not bulk ATAC (...)' when the library source or selection, the run's titles (plus
    `titles`, such as the sample's own title) or the study title name another design, or ''."""
    if "SINGLE CELL" in run.get("library_source", ""):
        return f"not bulk ATAC (library_source {run['library_source']})"
    if run.get("library_selection") in ATAC_SELECTIONS:
        return f"not bulk ATAC (selection {run['library_selection']})"
    text = joined(
        run.get("experiment_title"), run.get("sample_title"), run.get("sample_alias"), *titles
    )
    match = ATAC_ASSAY.search(text) or GLUED_GDNA.search(text)
    if match:
        return f"not bulk ATAC (title: {match.group(1)})"
    if re.search(r"capture ATAC", run.get("study_title", ""), re.I):
        return "not bulk ATAC (study: capture ATAC)"
    return ""


def stated_genotype(sample: Sample) -> str:
    """The sample's own genotype or isolate field ("WT biorep 3", "pgdh3-1"), or ''."""
    a = sample.attributes
    return joined(a.get("genotype"), a.get("isolate"))


def states_wild_type(genotype: str) -> bool:
    """A genotype field that says wild type and names no transgene."""
    return bool(re.search(TITLE_WILD_TYPE, genotype, re.I)) and not TRANSGENE.search(genotype)


def transgene_flag(run: Run, reference: re.Pattern[str], genotype: str = "") -> str:
    """A transgene or mutant word in the run's titles. Titles often describe the
    whole study ("RNA-seq of rog mutants"), so a title word does not count when:
    - the sample's own genotype field (`genotype`) says wild type and names no transgene;
    - it is found only in the experiment title and the sample title names the reference or
      wild type (`reference`);
    - it is found only in the sample title, which also names wild type ("WT, arp6 and klu
      mutants"), and the experiment title names wild type without one."""
    if states_wild_type(genotype):
        return ""
    sample_title = run.get("sample_title", "")
    experiment_title = run.get("experiment_title", "")
    sample = TRANSGENE.search(sample_title)
    study = TRANSGENE.search(experiment_title)
    if sample and not study and reference.search(sample_title):
        sample = None if reference.search(experiment_title) else sample
    match = sample or (study if not reference.search(sample_title) else None)
    return f"title suggests a transgene or mutant ({match.group(1)})" if match else ""


def alias_flag(run: Run, reference: re.Pattern[str]) -> str:
    """A transgene word in the sample alias, which submitters often use for the line name
    ("bon123pad4-1_MOCK1", "OE-E2Fa-DPa-3") while the genotype field gives the background. An
    alias that names the reference or wild type, or is an accession, does not count."""
    alias = run.get("sample_alias", "").strip()
    if not alias or ACCESSION_ALIAS.match(alias):
        return ""
    # A promoter fusion names a transgene even beside the background ("WT/p35S::CUC2:GR").
    if "::" in alias:
        return "sample alias suggests a transgene or mutant (::)"
    if reference.search(alias):
        return ""
    # Irradiation and EMS name a treatment of the sample ("Irradiated or unirradiated").
    words = (m for m in TRANSGENE.finditer(alias) if not re.match(r"(?i)irradiat|ems$", m.group(1)))
    match = next(words, None) or ALIAS_ALLELE.search(alias)
    # An allele-like code ("we12-1": WT embryo, 12 h) does not count when the run's own title
    # says wild type and names neither a mutant nor the code's stem (rice, PRJNA1155004). A
    # study title listing "nrp1 nrp2, mrg1 mrg2 ... and WT" names the stem, so nrp2-1 counts.
    if match and match.re is ALIAS_ALLELE:
        stem = re.sub(r"-\d+$", "", match.group(1))
        for field in ("sample_title", "experiment_title"):
            text = run.get(field, "")
            if states_wild_type(text) and not re.search(rf"mutant|{stem}", text, re.I):
                return ""
    return f"sample alias suggests a transgene or mutant ({match.group(1)})" if match else ""


# Protoplasts and callus named outside the tissue fields ("Pooled protoplasts from ... leaf",
# "At_root_proto_RNA", "Callus_0day_WT", dev_stage "after protoplast"); gold v6.
PROCESSED_CELLS = re.compile(
    r"(?<![a-z])(?:protoplast\w*|proto(?=[_\W])|call(?:us|i))(?![a-z])", re.I
)
# Bulk controls of protoplasting studies, and callus induction on explants (a treatment).
INTACT_TISSUE = re.compile(
    r"before protoplast|without protoplast|no protoplast|non-?dissociat|\bbulk\b|callus[ _-]induc",
    re.I,
)


def cell_culture_flag(run: Run) -> str:
    """Protoplasts or callus named in the sample alias, sample title, experiment title or
    dev_stage of a run whose tissue field names an organ. Protocol text is not read: one
    protocol often describes both the protoplasts and the bulk tissue of a study."""
    for field in ("sample_alias", "sample_title", "experiment_title", "dev_stage"):
        text = run.get(field, "")
        if (
            PROCESSED_CELLS.search(text)
            and not INTACT_TISSUE.search(text)
            and not ORGAN_POOL.search(text)
        ):
            return f"{field}: {text[:80]}"
    return ""


def alias_candidates(study_runs: Sequence[Run], reference: re.Pattern[str]) -> set[str]:
    """Runs of one study whose sample alias and sample title both lack the wild-type marker
    that other aliases of the study carry ("hda19-3_rep1" next to "Col-0_rep1"). About 3 in
    4 such runs are mutant or transgenic lines (gold v3); the rest are treated wild type
    ("PFBS_treated_1"), so these runs go to the metadata review, not straight out."""

    def named(run: Run) -> str:
        alias = run.get("sample_alias", "").strip()
        return "" if not alias or ACCESSION_ALIAS.match(alias) else alias

    if not any(named(run) and reference.search(named(run)) for run in study_runs):
        return set()
    return {
        run["run_accession"]
        for run in study_runs
        if named(run)
        and not reference.search(named(run))
        and not reference.search(run.get("sample_title", ""))
    }


def title_label(run: Run) -> str:
    return f"{SEQUENCING_PREFIX.sub('', run.get('experiment_title', ''))} | " + run.get(
        "sample_title", ""
    )


TITLE_CONTROL = re.compile(
    r"(?:(?<![a-z])(control|cont|ctrl|ck\d*|mock|un-?treated|normal|"
    r"(?:no|non|un)[-_ ]?stress(?:ed)?(?![-_ ]prim)|(?:day ?0+|t0+)(?!\d))|"
    r"(?<![a-z0-9.])0+ ?(h|d|w|min|hr|day))"  # time zero, not the end of "10d" or "0.0 h"
    r"(?![a-z])",
    re.I,
)
# "uninfected_3", "gsnor1 without infection 2": the healthy samples of an infection study. An
# "uninfected adjacent leaf" is on an infected plant.
TITLE_UNINFECTED = re.compile(
    r"(?<![a-z])(un[- ]?infected|non[- ]?infected|un[- ]?inoculated|non[- ]?inoculated|"
    r"without (?:infection|inoculation))(?![a-z])(?!\s+(?:adjacent|distal|systemic|lea))",
    re.I,
)
TITLE_TREATMENT = re.compile(
    r"(?<![a-z])(heat|cold|drought|salt|nacl|aba|mej?a|lethal|recovery|"
    r"(?<!no[-_ ])(?<!non[-_ ])(?<!un-)stress|(?<!un-)treat\w*|"
    r"infect\w*|case|\d+ ?(h|hr|hpi|dpi|min))(?![a-z])",
    re.I,
)


TITLE_INFECTED = re.compile(r"(?<![a-z])(infect\w*)", re.I)
TITLE_MOCK = re.compile(r"(?<![a-z])mock(?![a-z])", re.I)
TITLE_CONTROL_WORD = re.compile(r"(?<![a-z])(control|ctrl|untreated)(?![a-z])", re.I)


def infection_cell(label: str) -> tuple[bool, bool] | None:
    """(names a control word, infected) for a title that says whether it was infected."""
    healthy = bool(TITLE_UNINFECTED.search(label))
    if not healthy and not TITLE_INFECTED.search(label):
        return None
    return bool(TITLE_CONTROL_WORD.search(label)), not healthy


def other_treatment(text: str) -> str:
    """A treatment `text` names besides an infection or a time point: "Non-inoculated + water
    deficit stress" was not infected but was drought-treated."""
    for named in TITLE_TREATMENT.finditer(TITLE_UNINFECTED.sub(" ", text)):
        if not re.match(r"infect|\d", named.group(1), re.I):
            return named.group(1)
    return ""


# "wild-type T locus control for cbp80 mutant": the wild type of a mutant experiment.
WILD_TYPE_CONTROL_FOR = re.compile(
    r"(?<![a-z])(wt|wild[- ]?type|wildtype)(?![a-z]).*\bcontrols? (for|of)\b", re.I
)


class StudyTitles:
    """Within-study title rules: a run is flagged when other titles of its study carry a
    wild-type marker that its own title lacks, or when its own title names a mutant or
    transgene. Treatments are kept (issue #13): `record` adds a treatment that only the
    titles show (a treatment word, or no control marker where the study's other titles
    have one) to the run's sample class."""

    def __init__(
        self,
        species: Species,
        study_runs: Sequence[Run],
        label: Callable[[Run], str] = title_label,
    ) -> None:
        self.wild_type = re.compile(
            f"{TITLE_WILD_TYPE}|{species.title_marker.pattern}", re.I | species.title_marker.flags
        )
        self.label = label
        labels = [label(run) for run in study_runs]
        self.study_wild_type = any(self.wild_type.search(label) for label in labels)
        self.study_control = any(TITLE_CONTROL.search(label) for label in labels)
        # PsJN or control, each with or without Botrytis (A. thaliana PRJNA1177658): titles with
        # and without a control word each come infected and not infected, so the control word
        # speaks for one factor and the infection words for the other.
        self.factorial = len({infection_cell(label) for label in labels} - {None}) == 4
        # Sample titles or aliases every run of a multi-run study shares describe the study
        # ("RNA-seq analysis of WT, pskr1 and stop1"), not the sample.
        self.shared = {
            field: values.pop()
            for field in ("sample_title", "sample_alias", "experiment_title")
            if len(study_runs) > 1
            and len(values := {run.get(field, "") for run in study_runs}) == 1
        }

    def treatment(self, run: Run, sample_text: str = "") -> str:
        """A treatment the titles show, or ''. A sample titled uninfected is a control unless its
        title or its own treatment text (`sample_text`) names another treatment."""
        label = self.label(run)
        title = run.get("sample_title", "")
        healthy = TITLE_UNINFECTED.search(title)
        if healthy and not self.factorial and not other_treatment(f"{title} | {sample_text}"):
            return f"title: {healthy.group(1)}"
        if TITLE_CONTROL.search(label):
            # In a factorial study, "control Bc infected" was infected; a mock infection is not.
            infected = self.factorial and not TITLE_MOCK.search(label)
            named = infected and TITLE_INFECTED.search(TITLE_UNINFECTED.sub(" ", label))
            return f"title: {named.group(1)}" if named else ""
        named = TITLE_TREATMENT.search(TITLE_UNINFECTED.sub(" ", label))
        if named:
            return f"title: {named.group(1)}"
        return LACKS_CONTROL if (self.study_control) else ""

    def record(self, value: SampleClass, run: Run) -> SampleClass:
        """The sample class with a treatment from the titles added, when the sample record
        states none."""
        if value.treatment_basis == treatment_ontology.BASIS_CURATED:
            return value  # a control named in data/treatments.yaml, whatever its title says
        found = self.treatment(run, value.treatment_text) if value.treatment != "treated" else ""
        if not found:
            return value
        weak = found == LACKS_CONTROL or bool(TITLE_TIME.fullmatch(found))
        vague = weak or bool(TITLE_TREATED.fullmatch(found))
        if vague and value.treatment_text and value.treatment != "not stated":
            # The record's own words ("1% DMSO", "10 mM MgCl2", "50 uM Ed") say more.
            named = value.treatment == "other condition" and value.treatment_canonical
            return replace(value, treatment="treated") if named else value
        new_text = joined(found, value.treatment_text)
        fallback = joined(
            run.get("sample_title"),
            run.get("experiment_title"),
            _short_sample_label(run.get("sample_description")),
        )
        if self.factorial:
            # "PsJN non infected": not infected, but not the study's control either.
            fallback = TITLE_UNINFECTED.sub(" ", fallback)
        canon = treatment_ontology.canonicalize(
            "treated",
            new_text,
            fallback_text=fallback,
            study_text=run.get("study_title", ""),
        )
        new_treatment = "control / untreated" if canon.is_control else "treated"
        unnamed = not canon.canonical and not canon.is_control
        if weak and unnamed and not self.factorial:
            new_treatment = UNCERTAIN_TREATMENT
        return replace(
            value,
            treatment=new_treatment,
            treatment_text=new_text,
            treatment_canonical=canon.canonical,
            treatment_basis=canon.basis,
            treatment_dose=canon.dose,
            treatment_timepoint=canon.timepoint,
        )

    def flag(self, run: Run) -> str:
        label = self.label(run)
        # The run's own sample title and alias. When they say wild type, a mutant word in the
        # experiment title ("mRNAseq of a GatCAB mutant", shared by WT-1 and gatb_1-1) or a
        # "control for <mutant>" phrase does not make it a mutant (duplicate-pair review).
        title, alias = (
            run.get(field, "") if self.shared.get(field) != run.get(field, "") else ""
            for field in ("sample_title", "sample_alias")
        )
        own = f"{title} | {alias}"
        # A run-specific experiment title naming a mutant ("pgdh x s1 mutant aerial part 1"
        # under a sample titled "WT A") still counts unless it also says wild type.
        experiment = run.get("experiment_title", "")
        own_wild_type = (
            bool(re.search(TITLE_WILD_TYPE, own, re.I))
            and (not TITLE_MUTANT.search(own) or bool(WILD_TYPE_CONTROL_FOR.search(own)))
            and (
                not TITLE_MUTANT.search(experiment)
                or self.shared.get("experiment_title") == experiment
                or bool(re.search(TITLE_WILD_TYPE, experiment, re.I))
            )
        )
        reasons = []
        if (
            self.study_wild_type
            and not self.wild_type.search(label)
            and not self.wild_type.search(alias)
        ):
            reasons.append("no wild-type marker, which other titles of the study have")
        mutant = TITLE_MUTANT.search(label)
        if mutant and not own_wild_type:
            reasons.append(f"names a mutant or transgene ({mutant.group(1)})")
        return "sample title suggests a mutant: " + "; ".join(reasons) if reasons else ""


def tissue_label(tissue: str) -> str:
    """Tissue as written in sample ids: 'whole plant' -> 'whole-plant'."""
    return re.sub(r"\W+", "-", tissue)


def classify_tissue(sources: Sequence[str], species: str = "") -> str:
    return tissue_match(sources, species)[0]


# "Shoots of two-week-old seedlings" is a shoot: the seedling is the plant it was cut from.
SEEDLING_ORGAN = re.compile(
    r"^\W*(?:whole )?(shoot|root|lea(?=f|ves))\w*(?: tissues?)? (?:of|from) [^|,;&]*\bseedlings?\b"
    r"(?![^|]* and )",
    re.I,
)


def tissue_match(sources: Sequence[str], species: str = "") -> tuple[str, str, str]:
    """Tissue class, Plant Ontology term and basis from prioritized metadata sources (tissue,
    source, stage, titles).

    Each field is read, before the next, by (issue #50) the Plant Ontology names and synonyms
    and curated words of `tissue_terms` (structured fields only), then the cached model answer
    for the field value, then the tissue patterns below, which place only texts not yet
    normalized. A plant at most 14 days old that would be 'whole plant' or 'not stated' is a
    seedling (issue #49)."""
    tissue, term, basis = _source_tissue(sources, species)
    if tissue in ("whole plant", "not stated") and term not in tissue_terms.GAMETOPHYTE:
        days = tissue_terms.young_plant_days(sources)
        if days is not None and days <= tissue_terms.SEEDLING_MAX_DAYS:
            return "seedling", tissue_terms.CLASS_PO["seedling"], basis or "age"
    return tissue, term, basis


def _seed_plant(species: str) -> bool:
    """A species in the table that is no moss or liverwort."""
    entry = species_catalog().get(species)
    return entry is not None and not entry.gametophyte_plant


def _source_tissue(sources: Sequence[str], species: str) -> tuple[str, str, str]:
    # A 'whole plant' ("plant", "whole organism") yields to a later field that names a tissue
    # ("plant | ... seedlings").
    weak: tuple[str, str, str] | None = None
    # A moss or liverwort word in a seed plant's record ("Gemmalings" for 8-day-old A. thaliana
    # seedlings, PRJNA917430) names nothing: the reviewed or model answer stands.
    seed = _seed_plant(species)

    def plant(found: tuple[str, str]) -> tuple[str, str]:
        return ("", "") if seed and found[1] in tissue_terms.GAMETOPHYTE else found

    for idx, raw in enumerate(sources):
        if not raw:
            continue
        if idx < 2 and (part := SEEDLING_ORGAN.match(raw)):
            name = "leaf" if part.group(1).lower().startswith("lea") else part.group(1).lower()
            return name, tissue_terms.CLASS_PO[name], tissue_terms.BASIS_PATTERN
        source = GENERIC_TISSUE_BOILERPLATE.sub(" ", raw).strip()
        if not source:
            continue
        # Explicit multi-organ pools in tissue/source fields (combining roots + above-ground organs,
        # or N-organ mixtures) are whole-plant pools unless explicitly labeled as a seedling.
        if (
            idx < 2
            and MULTI_ORGAN_POOL.search(source)
            and not re.search(r"seedling|seeding\b", source, re.I)
        ):
            return "whole plant", tissue_terms.CLASS_PO["whole plant"], tissue_terms.BASIS_POOL
        found = plant((idx < 3 and tissue_terms.term_match(source, exact=True)) or ("", ""))
        basis = tissue_terms.BASIS_ONTOLOGY
        if not found[0]:
            found, basis = plant(tissue_terms.model_match(species, raw)), tissue_terms.BASIS_MODEL
        if found[0] and found[0] != "whole plant":
            return found[0], found[1], basis
        for name, pattern in TISSUES:
            if pattern.search(source) and not (
                name == "cell culture" and ORGAN_POOL.search(source)
            ):
                return name, tissue_terms.CLASS_PO[name], tissue_terms.BASIS_PATTERN
        if idx < 2 and SAM_TISSUE.search(source):
            return "shoot", "PO:0020148", tissue_terms.BASIS_PATTERN  # shoot apical meristem
        # Terms read by a phrase's last words: a guess until the model reads the text.
        if not found[0] and idx < 3:
            found, basis = plant(tissue_terms.term_match(source)), tissue_terms.BASIS_PATTERN
            if found[0] and found[0] != "whole plant":
                return found[0], found[1], basis
        if found[0]:
            weak = weak or (found[0], found[1], basis)
    return weak or ("not stated", "", "")


def nuclei_tissue_flag(sample: Sample, run: Run) -> bool:
    """True when structured tissue/cell-type fields explicitly name isolated nuclei."""
    a = sample.attributes
    structured = joined(
        a.get("tissue"),
        a.get("tissue_type"),
        run.get("tissue_type"),
        a.get("cell type"),
        run.get("cell_type"),
        a.get("source_name"),
    )
    return bool(structured and NUCLEI_TISSUE.search(structured))


EXCLUDED_TISSUES: frozenset[str] = frozenset({"whole plant"})
UNSTATED_TISSUES: frozenset[str] = frozenset({"", "not stated", "uncertain"})


def tissue_exclusion_reason(
    tissue: str,
    tissue_po: str = "",
    *,
    exclude_whole_plant: bool = True,
    exclude_not_stated: bool = True,
) -> str:
    """Return an exclusion reason if `tissue` is excluded ('whole plant' or 'not stated'). A
    moss or liverwort body (`tissue_po`: thallus, protonema) is one tissue, not a mixture."""
    value = (tissue or "").strip().lower()
    whole = value in EXCLUDED_TISSUES and tissue_po not in tissue_terms.GAMETOPHYTE
    if exclude_whole_plant and whole:
        return f"excluded tissue ({value})"
    if exclude_not_stated and value in UNSTATED_TISSUES:
        return "excluded tissue (not stated)"
    return ""


def filter_tissues(
    candidates: Iterable[Any],
    *,
    exclude_whole_plant: bool = True,
    exclude_not_stated: bool = True,
) -> int:
    """Mark kept candidates with excluded tissues ('whole plant', 'not stated') as left out."""
    dropped = 0
    for item in candidates:
        if getattr(item, "reason", ""):
            continue
        sample = getattr(item, "sample", None)
        if sample is None:
            continue
        reason = tissue_exclusion_reason(
            getattr(sample, "tissue", ""),
            getattr(sample, "tissue_po", ""),
            exclude_whole_plant=exclude_whole_plant,
            exclude_not_stated=exclude_not_stated,
        )
        if reason:
            item.reason = reason
            dropped += 1
    return dropped


ECOTYPE_CLASS = "other accession / cultivar"
ECOTYPE_LEFT_OUT = f"excluded ecotype / cultivar ({ECOTYPE_CLASS})"
UNNAMED_MUTANT_LEFT_OUT = "excluded unnamed mutant (mutant gene not stated)"
BIOSAMPLE_CONFLICT_LEFT_OUT = "conflicting runs share one BioSample"

_MUTANT_FIELD_PREFIX = re.compile(
    r"^(?:isolate|ecotype|cultivar|genotype|strain|line)\s*:\s*", re.I
)
_MUTANT_EMPTY_VALUE = re.compile(
    r"\b(?:not\s+applicable|not\s+collected|not\s+provided|missing|unknown|none|n/?a)\b", re.I
)
_MUTANT_BACKGROUND = re.compile(
    r"(?<!\bx\s)(?<!×\s)\b(?:col(?:[-_ ]?0|-[34])?|columbia(?:[-_ ]?[034])?|landsberg\s+erecta|"
    r"ler[-_ ]?0?|wassilewskija|ws[-_ ]?[024]?|nipponbare|btx623|b73|wild[- ]?type|wt)\b"
    r"(?!\s*(?:x\b|×))",
    re.I,
)
_MUTANT_GENERIC_WORDS = re.compile(
    r"\b(?:in\s+(?:a\s+)?background|background|ecotype|accession|cultivar|homozygous|"
    r"heterozygous|t-?dna\s+(?:insertion\s+)?(?:line|mutant|knock[- ]?out)|"
    r"t-?dna|mutants?|mut|mt|transgenics?|transgene|knock[- ]?outs?|ko|knock[- ]?downs?|kd|"
    r"overexpress(?:ion|or|ing)?|oe|ox|crispr|cas9|rnai|amirna|ems|lines?|seedlings?|"
    r"plants?|leaves?|roots?|shoots?|samples?|arabidopsis|thaliana|oryza|sativa|"
    r"sorghum|bicolor|zea|mays|in\s+a|in)\b",
    re.I,
)
_MUTANT_OE = re.compile(r"\b(?:overexpress(?:ion|or|ing)?|oe|ox)\b", re.I)
_MUTANT_STOCK_PAREN = re.compile(r"\((?:salk|sail|gabi|wisc|cs|gk)[^)]*\)", re.I)
_MUTANT_ZYGOSITY = re.compile(r"\(?-/-?\)?")
_MUTANT_NOTE_BOILERPLATE = re.compile(
    r"^(?:metadata\s+review\s*:\s*|genotype\s*:\s*mutant\s*/\s*transgenic\s*)"
    r"|\bnamed\s+in\s+the\s+sample\s+alias\b"
    r"|\bsample\s+title\s+suggests\s+a\s+mutant\b[^;]*"
    r"|\bno\s+wild[- ]?type\s+marker\b[^;]*",
    re.I,
)


def neutral_reporter_label(text: str) -> str:
    """Return the neutral reporter construct name if `text` describes a reporter-only line in
    a reference/WT background (no mutant allele, functional gene OE, inducible TF, non-reference
    background, or unexplained residual gene/mutant tokens), else ''."""
    if not text:
        return ""
    cleaned = " | ".join(
        _MUTANT_FIELD_PREFIX.sub("", part.strip()) for part in text.split("|") if part.strip()
    )
    if not cleaned or REPORTER_DISQUALIFIER.search(cleaned):
        return ""
    matches = list(NEUTRAL_REPORTER_CONSTRUCT.finditer(cleaned))
    if not matches:
        return ""
    residual = NEUTRAL_REPORTER_CONSTRUCT.sub(" ", cleaned)
    residual = _REPORTER_ALLOWED_RESIDUAL.sub(" ", residual)
    # Reject if any extra gene, mutant, accession, or construct token remains (e.g. "hy5 35S:GFP",
    # "rhd6 WER::GFP", "PDLP1:YFP | Kitaake", "pATML1::GFP+CSLD5-csld5").
    if re.search(r"[a-zA-Z0-9]", residual):
        return ""
    return matches[0].group(0).strip()


def normalize_mutant_key(text: str) -> str:
    """Canonical comparable key for a named mutant/transgenic line, stripping background
    accessions, zygosity, stock-ID parentheticals, and generic mutant/line noise words while
    preserving allele numbers and distinguishing overexpression ('oe') from knockouts."""
    if not text:
        return ""
    is_oe = bool(_MUTANT_OE.search(text))
    cleaned_parts: list[str] = []
    for raw in text.split("|"):
        part = _MUTANT_FIELD_PREFIX.sub("", raw.strip())
        part = _MUTANT_EMPTY_VALUE.sub(" ", part)
        part = _MUTANT_STOCK_PAREN.sub(" ", part)
        part = _MUTANT_ZYGOSITY.sub(" ", part)
        part = _MUTANT_BACKGROUND.sub(" ", part)
        part = _MUTANT_GENERIC_WORDS.sub(" ", part)
        part = re.sub(r"[,;/+]+", " ", part)
        tokens = [
            tok.strip(" -_.:()[]{}").lower() for tok in part.split() if tok.strip(" -_.:()[]{}")
        ]
        # Drop stray single-character tokens like lone 'x' left after stripping background.
        tokens = [t for t in tokens if len(t) > 1 or t.isdigit()]
        if tokens:
            cleaned_parts.extend(tokens)
    unique = sorted(set(cleaned_parts))
    if unique and is_oe and not any(t.startswith("35s:") for t in unique):
        unique.append("oe")
    return " ".join(unique)


def clean_mutant_note(note: str) -> str:
    """Strip boilerplate prefixes/phrases from a `genotype_note` before key normalization."""
    return _MUTANT_NOTE_BOILERPLATE.sub(" ", note or "").strip(" ()")


def extract_named_mutant_from_text(text: str) -> str:
    """Extract identifiable mutant gene/allele/construct token(s) from free-text sample titles
    or descriptions (ignoring sequencing-platform tails and generic words), or '' if none."""
    if not text:
        return ""
    cleaned = _DESC_SEQ_TAIL.sub("", text)
    found: list[str] = []
    for match in _FREE_TEXT_MUTANT_TOKEN.finditer(cleaned):
        token = match.group(0).strip(" -_.:()[]{}").lower()
        if token and token not in _GENERIC_BEFORE_MUTANT and token not in found:
            found.append(token)
    for match in _WORD_AFTER_MUTANT.finditer(cleaned):
        token = match.group(1).lower()
        if token not in _GENERIC_BEFORE_MUTANT and token not in found:
            found.append(token)
    for match in _WORD_BEFORE_MUTANT.finditer(cleaned):
        token = match.group(1).strip(" -_.:()[]{}").lower()
        if (
            token
            and len(token) > 1
            and token not in _GENERIC_BEFORE_MUTANT
            and not any(token == existing or existing.startswith(token) for existing in found)
        ):
            found.append(token)
    return " ".join(found)


def is_unnamed_mutant(
    genotype_class: str,
    genotype_text: str,
    genotype_note: str = "",
    *,
    fallback_text: str = "",
    study_text: str = "",
) -> bool:
    """True when a run is classified `mutant / transgenic` without any identifiable gene,
    allele, or construct name in `genotype_text`, `genotype_note`, `fallback_text` (the
    sample's alias and titles) or, by strict gene-symbol patterns only, `study_text`."""
    if (genotype_class or "").strip() != "mutant / transgenic":
        return False
    if normalize_mutant_key(genotype_text):
        return False
    if "named in the sample alias" in (genotype_note or "").lower():
        return False
    if normalize_mutant_key(clean_mutant_note(genotype_note)):
        return False
    if extract_named_mutant_from_text(fallback_text):
        return False
    if _SAMPLE_NAME_TOKEN.search(_DESC_SEQ_TAIL.sub("", fallback_text or "")):
        return False
    return not _STRICT_GENE_TOKEN.search(study_text or "")


def _candidate_mutant_fallback(item: object) -> str:
    """Sample-level title/alias/description text on a build candidate for mutant-name lookup."""
    parts: list[str] = []
    run = getattr(item, "run", None)
    if isinstance(run, Mapping):
        alias = (run.get("sample_alias") or "").strip()
        if alias and not ACCESSION_ALIAS.match(alias):
            parts.append(alias)
        for key in ("sample_title", "sample_description"):
            val = (run.get(key) or "").strip()
            if val:
                parts.append(val)
        # "Illumina NovaSeq 6000 sequencing: GSM123: RNA-Seq of SAM from par1 mutant"
        experiment = SEQUENCING_PREFIX.sub("", run.get("experiment_title") or "").strip()
        if experiment:
            parts.append(experiment)
    sample = getattr(item, "sample", None)
    if sample is not None and not getattr(sample, "genotype_text", ""):
        tissue_text = (getattr(sample, "tissue_text", "") or "").strip()
        if tissue_text:
            parts.append(tissue_text)
    return " | ".join(parts)


def candidate_is_unnamed_mutant(item: object) -> bool:
    """True when a build candidate is `mutant / transgenic` with no identifiable gene, allele
    or construct name in its genotype fields, note, sample alias or titles."""
    sample = getattr(item, "sample", None)
    return is_unnamed_mutant(
        getattr(item, "genotype_class", ""),
        getattr(sample, "genotype_text", "") if sample is not None else "",
        getattr(item, "genotype_note", ""),
        fallback_text=_candidate_mutant_fallback(item),
        study_text=_candidate_study_title(item),
    )


def _candidate_study_title(item: object) -> str:
    run = getattr(item, "run", None)
    return (run.get("study_title") or "") if isinstance(run, Mapping) else ""


def unnamed_mutant_label(item: object) -> str:
    """The runs-qc `unnamed_mutant` column: 'yes' for an unnamed mutant, otherwise ''."""
    return "yes" if candidate_is_unnamed_mutant(item) else ""


def filter_unnamed_mutants(candidates: Iterable[Any], *, exclude: bool = True) -> int:
    """Mark kept `mutant / transgenic` candidates with no identifiable gene/allele name as
    left out when `exclude` is True. Full sheets keep them, labelled in the runs-qc
    `unnamed_mutant` column (policy 2026-12-20, issue #51)."""
    if not exclude:
        return 0
    dropped = 0
    for item in candidates:
        if getattr(item, "reason", ""):
            continue
        if candidate_is_unnamed_mutant(item):
            item.reason = UNNAMED_MUTANT_LEFT_OUT
            dropped += 1
    return dropped


def is_ecotype(genotype_class: str, genotype: str = "") -> bool:
    """True when a sample is a non-reference ecotype, accession, cultivar, or cross."""
    label = (genotype_class or genotype or "").strip()
    return label == ECOTYPE_CLASS


def filter_ecotypes(candidates: Iterable[Any], *, exclude: bool = True) -> int:
    """Mark kept non-reference accession/cultivar candidates as left out when `exclude` is True."""
    if not exclude:
        return 0
    dropped = 0
    for item in candidates:
        if getattr(item, "reason", ""):
            continue
        sample = getattr(item, "sample", None)
        genotype_class = getattr(item, "genotype_class", "")
        genotype = getattr(sample, "genotype", "") if sample is not None else ""
        if is_ecotype(genotype_class, genotype):
            item.reason = ECOTYPE_LEFT_OUT
            dropped += 1
    return dropped


def _biosample_signature(
    *,
    run: str,
    genotype_class: str,
    genotype: str,
    genotype_text: str,
    genotype_note: str,
    tissue: str,
    treatment: str,
    treatment_canonical: str,
) -> tuple[tuple[str, ...], str, tuple[str, str]]:
    """Comparable `(genotype, tissue, treatment)` signature for BioSample consistency. A name
    read in the study (data/study_labels.tsv, data/study_treatments.tsv) tells the runs of a
    record apart; it does not contradict the record."""
    gcls = (genotype_class or genotype or "").strip()
    if gcls.startswith("reference"):
        geno_sig: tuple[str, ...] = ("reference",)
    elif gcls == "mutant / transgenic":
        if neutral_reporter_label(genotype_text) or neutral_reporter_label(genotype_note):
            geno_sig = ("reference",)
        else:
            mut = normalize_mutant_key(genotype_text) or normalize_mutant_key(
                clean_mutant_note(genotype_note)
            )
            geno_sig = ("mutant / transgenic", mut)
    elif gcls == ECOTYPE_CLASS:
        geno_sig = (ECOTYPE_CLASS, (genotype_text or "").strip().lower())
    else:
        geno_sig = (gcls,)

    tr = (treatment or "").strip().lower()
    can = (treatment_canonical or "").strip().lower()
    if tr == "control / untreated" or can == "control":
        tr_sig = ("control", "control")
    else:
        tr_sig = (tr, can)

    named = _named_by_study().get(run, {})
    if "genotype" in named:
        geno_sig = ("",)
    if "treatment" in named:
        tr_sig = ("", "")
    return (geno_sig, "" if "tissue" in named else (tissue or "").strip().lower(), tr_sig)


_UNKNOWN_GENOTYPES = {"", "not stated", "uncertain (title suggests mutant)"}
_UNKNOWN_VALUES = {"", "not stated", UNCERTAIN_TREATMENT}
_TREATED = {"treated", "other condition"}


def _known_genotypes(values: set[tuple[str, ...]]) -> set[tuple[str, ...]]:
    known = {v for v in values if v[0] not in _UNKNOWN_GENOTYPES}
    if any(v[0] == "mutant / transgenic" and v[1:] != ("",) for v in known):
        known.discard(("mutant / transgenic", ""))  # an unnamed mutant fits a named one
    return known


def _known_treatments(values: set[tuple[str, str]]) -> set[tuple[str, str]]:
    known = {v for v in values if v[0] not in _UNKNOWN_VALUES}
    named = {v[0] for v in known if v[0] in _TREATED and v[1]}
    return {v for v in known if v[1] or v[0] not in named}  # "treated" fits a named treatment


def _find_conflicts(
    by_biosample: dict[str, list[tuple[tuple[str, ...], str, tuple[str, str]]]],
) -> dict[str, list[str]]:
    """Fields on which a BioSample's runs disagree. A run whose field is unknown (not stated,
    or a treatment or mutant without a name) fits any known value: one run's record or review
    can say less than another's, and the runs are still the same sample."""
    conflicts: dict[str, list[str]] = {}
    for bs in sorted(by_biosample):
        sigs = by_biosample[bs]
        if len(sigs) < 2:
            continue
        diffs: list[str] = []
        if len(_known_genotypes({s[0] for s in sigs})) > 1:
            diffs.append("genotype")
        if len({s[1] for s in sigs} - _UNKNOWN_VALUES) > 1:
            diffs.append("tissue")
        if len(_known_treatments({s[2] for s in sigs})) > 1:
            diffs.append("treatment")
        if diffs:
            conflicts[bs] = diffs
    return conflicts


def biosample_conflicts(rows: Iterable[Mapping[str, str]]) -> dict[str, list[str]]:
    """Return `{biosample: [conflicting_fields]}` for runs-qc rows sharing a BioSample whose
    runs disagree on genotype, tissue, or treatment (reusing one BioSample across BioProjects
    with consistent metadata is not a conflict)."""
    by_bs: dict[str, list[tuple[tuple[str, ...], str, tuple[str, str]]]] = defaultdict(list)
    for row in rows:
        bs = (row.get("sample") or "").strip()
        if not bs:
            continue
        tr = (row.get("treatment") or "").strip()
        if "treatment_canonical" in row:
            can = (row.get("treatment_canonical") or "").strip()
        elif tr in ("treated", "other condition"):
            can = treatment_ontology.canonicalize(
                tr,
                row.get("treatment_text", ""),
                study_text=row.get("ena_study_title", ""),
            ).canonical
        else:
            can = ""
        by_bs[bs].append(
            _biosample_signature(
                run=row.get("run", ""),
                genotype_class=row.get("genotype_class", ""),
                genotype=row.get("genotype", ""),
                genotype_text=row.get("genotype_text", ""),
                genotype_note=row.get("genotype_note", ""),
                tissue=row.get("tissue", ""),
                treatment=tr,
                treatment_canonical=can,
            )
        )
    return _find_conflicts(by_bs)


def filter_conflicting_biosamples(
    candidates: Iterable[Any], *, exclude: bool = True
) -> tuple[dict[str, list[str]], int]:
    """Detect BioSamples whose assay-valid runs disagree on genotype, tissue, or treatment,
    and mark any still-kept runs of those BioSamples as left out when `exclude` is True.
    Returns `(conflicts, excluded_run_count)`."""
    items = list(candidates)
    by_bs: dict[str, list[tuple[tuple[str, ...], str, tuple[str, str]]]] = defaultdict(list)
    for item in items:
        sample = getattr(item, "sample", None)
        if sample is None:
            continue
        reason = getattr(item, "reason", "")
        if reason and not reason.startswith("unresolved"):
            continue
        run = getattr(item, "run", None) or {}
        bs = (run.get("sample_accession") or "").strip()
        if not bs:
            continue
        by_bs[bs].append(
            _biosample_signature(
                run=run.get("run_accession") or "",
                genotype_class=getattr(item, "genotype_class", ""),
                genotype=getattr(sample, "genotype", ""),
                genotype_text=getattr(sample, "genotype_text", ""),
                genotype_note=getattr(item, "genotype_note", ""),
                tissue=getattr(sample, "tissue", ""),
                treatment=getattr(sample, "treatment", ""),
                treatment_canonical=getattr(sample, "treatment_canonical", ""),
            )
        )
    conflicts = _find_conflicts(by_bs)
    dropped = 0
    if exclude and conflicts:
        for item in items:
            if getattr(item, "reason", ""):
                continue
            run = getattr(item, "run", None) or {}
            bs = (run.get("sample_accession") or "").strip()
            if bs in conflicts:
                item.reason = f"{BIOSAMPLE_CONFLICT_LEFT_OUT} ({', '.join(conflicts[bs])})"
                dropped += 1
    return conflicts, dropped
