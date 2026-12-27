"""PECO-aligned canonical plant treatment, dose, and timepoint normalization.

Species- and modality-agnostic: shared by deterministic sample classification (`classify.py`),
LLM adjudication / paper glossaries (`adjudicate.py`, `paper_glossary.py`), and low-replicate
grouping (`lowrep.py`).

Design rules:
- Canonical stimulus slugs come from `data/treatment_ontology.yaml` (with optional pathogen
  sub-slugs like `bacterial_pathogen:pseudomonas_syringae`). Multi-stimulus samples join
  deterministically in sorted order (`drought+heat`).
- Doses and timepoints are normalized into canonical SI units and preserved separately so
  dose- and time-dependent responses stay distinct for downstream modeling while spelling and
  unit variants (`100mM`, `100 mM`, `0.1 M`; `10 µM`, `10uM`; `60 min`, `1h`, `1 hour`) merge.
- Routine growth-chamber photoperiods (`16h light / 8h dark`, `22 C`, `white light`, `LD`),
  solvent/mock controls (`DMSO`, `CK`, `uninfected`), and zero doses/timepoints (`0 mM`,
  `0 hpi`) map to `control` rather than false-positive treatments.
"""

from __future__ import annotations

import csv
import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field, replace
from functools import cache, lru_cache, partial
from typing import Any

import yaml

from .species import DATA

ONTOLOGY_PATH = DATA / "treatment_ontology.yaml"
NORMALIZED_PATH = DATA / "normalized" / "treatment.tsv"
BASIS_MODEL = "model"
BASIS_PATTERN = "pattern"
# A stimulus named in data/treatments.yaml with its evidence (classify.curated_stimulus).
BASIS_CURATED = "curated"
# The kinds of treatment text the model tells apart (`normalize`).
KIND_CONTROL, KIND_TREATMENT, KIND_NONE = "control", "treatment", "none"
PECO_PATH = DATA / "peco_terms.tsv"
# PECO "control exposure": the untreated baseline a study compares a treatment with.
PECO_CONTROL = "PECO:0001062"
UNRESOLVED = {"", "not stated", "uncertain"}

# Known unhelpful treatment buckets excluded from all curated and low-replicate sheets:
# - 'inducible_chemical': DEX / estradiol transgenic induction reagents (do nothing in WT)
# - 'selection_marker': plate antibiotic selection (kanamycin / hygromycin)
# - 'circadian_photoperiod': routine time-of-day / continuous-light sampling
EXCLUDED_TREATMENTS: frozenset[str] = frozenset(
    {
        "inducible_chemical",
        "selection_marker",
        "circadian_photoperiod",
    }
)
# Unmapped free-text treatments ('other'): excluded in low-replicate subsets and after
# adjudication/paper lookup (kept before adjudication so paper lookup can still resolve them).
UNMAPPED_TREATMENTS: frozenset[str] = frozenset({"other"})
# Unusual / niche perturbations excluded by default via --exclude-weird-treatment
# (opt back in with --no-exclude-weird-treatment).
WEIRD_TREATMENTS: frozenset[str] = frozenset(
    {
        "microgravity_spaceflight",
    }
)

# Routine photoperiod / ambient growth clauses stripped before stimulus & timepoint matching.
PHOTOPERIOD_CLAUSE = re.compile(
    r"\b\d+(?:\.\d+)?\s*h(?:ours?|rs?)?\s*(?:light|day)\s*[/,;:\- ]+\s*"
    r"\d+(?:\.\d+)?\s*h(?:ours?|rs?)?\s*(?:dark(?:ness)?|night)\b"
    r"|\b(?:16|14|12|10|8)\s*/\s*(?:8|10|12|14|16)\s*h?\s*(?:light|dark|l/?d|photoperiod)\b"
    r"|\b\d+(?:\.\d+)?\s*h\s*(?:light|dark)\b(?=\s*[,/;]\s*\d+(?:\.\d+)?\s*h\s*(?:dark|light))"
    r"|\b(?:grown\s+under\s+)?(?:long|short)[- ]?day\s+conditions?\b"
    r"|\b(?:full\s+day\s+time\s+course|long[- ]?day|short[- ]?day)\b",
    re.I,
)
AMBIENT_TEMP_ONLY = re.compile(r"^\s*(?:19|2[0-4])(?:\.\d+)?\s*(?:°|degrees?\s*)?c\s*$", re.I)
# Routine MS-agar / plate-growth medium clauses (0.5 MS / 0.8% agar / 1% sucrose) that should
# not trigger `carbon_sugar` on standard plate-grown seedlings.
ROUTINE_MEDIUM_CLAUSE = re.compile(
    r"\b(?:(?:0\.5|1/2|half[- ]?|1x)\s*)?ms\b[^|;\n]{0,60}\b(?:sucrose|agar)\b"
    r"|\b\d+(?:\.\d+)?\s*%\s*(?:\([wv]/[wv]\)\s*)?(?:agar|phytoagar|gelrite)\s*"
    r"(?:and|/|,)\s*\d+(?:\.\d+)?\s*%\s*(?:\([wv]/[wv]\)\s*)?sucrose\b"
    r"|\b\d+(?:\.\d+)?\s*%\s*(?:\([wv]/[wv]\)\s*)?sucrose\b(?=\s*(?:and|/|,)\s*"
    r"(?:\d+(?:\.\d+)?\s*%\s*(?:agar|dmso)|(?:ms|agar|liquid)))",
    re.I,
)
# Plant developmental age clauses stripped before extracting treatment durations/timepoints.
PLANT_AGE = re.compile(
    r"\b\d+(?:\.\d+)?\s*[- ]?(?:day|week|month|d|wk|w)s?[- ]?old\b"
    r"|\b\d+(?:\.\d+)?\s*(?:dag|das|dap|dae|dpg|dps)\b"
    r"|\b(?:day|week)\s+\d+\s+(?:seedling|plant|leaf|rosette)\b",
    re.I,
)
# Routine growth or explicit baseline/solvent control labels that should canonicalize to control.
CONTROL_LABEL = re.compile(
    r"^\s*(?:control|ctrl|cntr|ctl|con|ck|mock|untreated|non[- ]?treated|un[- ]?treated|unstressed|"
    r"uninfected|non[- ]?infected|un[- ]?inoculated|uninoculated|non[- ]?inoculated|not inoculated|"
    r"uninfested|unwounded|non[- ]?wounded|non[- ]?saline|well[- ]?watered|ww|"
    r"ground|ground[- ]?control|earth[- ]?control|1\s*g[- ]?control|"
    r"normal|standard|ambient|baseline|none|no|no treatment|n/?a|t0|dmso|ethanol|etoh|"
    r"dmso\s+treatment(?:\s+for\s+[^;]+)?|"
    r"pbs|buffer|water|h2o|ddh2o|air|ld|ld conditions|sd|white light|replete media|"
    r"field|field[- ]?grown|plate[- ]?grown|hydroponics?|"
    r"transposase\s+treatment\s+for\s+atac[- ]?seq|"
    r"plusmg|pgr[- ]?free|pi[- ]?sufficien\w*|"
    r"(?:(?:0\.5x?|1/2x?|half[- ]?|1x)\s*)?ms(?:\s+(?:medium|media|agar|plates?))?|"
    r"wt|wild[- ]?type|biological\s+replicate\s*\d+|"
    r"(?:seedlings?|plants?|leaves?)\s+treated\s+with\s+(?:h2o|water|ddh2o)|"
    r"watered daily[^;]*)\s*(?:\([^)]*\))?\s*$",
    re.I,
)
CONTROL_WORD = re.compile(
    r"\b(?:control|ctrl|cntr|mock|untreated|non[- ]?treated|unstressed|uninfected|"
    r"non[- ]?infected|uninoculated|non[- ]?inoculated|not inoculated|uninfested|"
    r"unwounded|non[- ]?wounded|non[- ]?saline|well[- ]?watered|ground[- ]?control|"
    r"earth[- ]?control|1\s*g[- ]?control|"
    r"iss\s+environment\s+simulator|isses|kennedy\s+space\s+center|"
    r"transposase\s+treatment\s+for\s+atac[- ]?seq|"
    r"pgr[- ]?free|pi[- ]?sufficien\w*|plusmg|solvent only|vehicle only|buffer only|"
    r"water only|no treatment|treated with (?:h2o|water|ddh2o))\b",
    re.I,
)
# Negated stress/treatment phrases ("no heat", "no stress", "non-inoculated", "without salt")
# that indicate untreated controls rather than active stresses (explicitly excludes nutrient
# deficiencies such as "no nitrogen" or "no Pi").
NEGATED_TREATMENT = re.compile(
    r"\b(?:no|not|non[- ]?|without|un[- ]?)\s*"
    r"(?:heat(?:ed|[- ]?(?:stress|shock|treat\w*))?|"
    r"cold(?:[- ]?(?:stress|shock|treat\w*))?|"
    r"salt(?:[- ]?(?:stress|treat\w*))?|saline|"
    r"drought(?:[- ]?stress)?|"
    r"osmotic(?:[- ]?stress)?|"
    r"oxidative(?:[- ]?stress)?|"
    r"stress(?:ed)?|"
    r"treat(?:ed|ment)?|"
    r"inoculat(?:ed|ion)?|"
    r"infect(?:ed|ion)?|"
    r"infest(?:ed|ation)?|"
    r"wound(?:ed|ing)?|"
    r"irradiat(?:ed|ion)?|"
    r"uv(?:[- ]?[ab])?)\b",
    re.I,
)
# Phrases where "control"/"mock" refers to a promoter or study comparison, not this sample.
_NON_CONTROL_CONTEXT = re.compile(
    r"\b(?:under\s+(?:the\s+)?control\s+of|"
    r"(?:vs\.?|versus|compared\s+(?:to|with)|relative\s+to)\s+(?:the\s+)?(?:mock|control|untreated))\b",
    re.I,
)
# Internal classifier marker stating a sample is treated (NOT a control — strip before matching).
TITLE_LACKS_CONTROL = re.compile(
    r"\btitle lacks the control marker of the study's other titles\b\s*\|?\s*",
    re.I,
)
# The same marker, or a bare time or "treated" from the title, before a sample's own text.
TITLE_NOTE = re.compile(
    r"^(?:title lacks the control marker of the study's other titles|"
    r"title: (?:\d+ ?(?:h|hr|min)|treat\w*)) \| ",
    re.I,
)
# Zero-concentration non-nutrient chemical clauses (e.g. "0 uM AlCl3" in a pH 4.5 control buffer).
ZERO_STRESS_CLAUSE = re.compile(
    r"\b0(?:\.0+)?\s*(?:[pnuµμm])?m\s+(?:alcl3|al3\+|aluminum|aluminium|"
    r"cdcl2|cadmium|cd|nacl|aba|iaa|meja|ja|sa|mannitol|sorbitol|peg)\b",
    re.I,
)
# Tokens carrying no stimulus identity on their own (timepoint-only or generic status words).
GENERIC_TOKEN = re.compile(
    r"^(?:treated|treatment|stress|stressed|condition|other|sample|experiment|"
    r"time|course|timecourse|timepoint|infected|inoculated|exposed|induced|title|"
    r"\d+(?:\.\d+)?(?:min(?:ute)?s?|h(?:our|r)?s?|hpi|dpi|d(?:ay)?s?|w(?:eek)?s?)?|"
    r"zt\d+|min(?:ute)?s?|h(?:our|r)?s?|hpi|dpi|d(?:ay)?s?|w(?:eek)?s?)$",
    re.I,
)
# Only a time ("12 hours"); "24 hpi" is not one: it says that the plant was inoculated.
TIME_ONLY = re.compile(
    r"\d+(?:\.\d+)? ?(?:min(?:ute)?s?|h(?:(?:ou)?rs?)?|d(?:ays?)?|w(?:eeks?)?)", re.I
)
TITLE_PREFIX = re.compile(r"^(?:title:\s*|title lacks[^|]*\|?\s*)", re.I)
NON_WORD_SPLIT = re.compile(r"[\s,;:|/\-()]+")

# Dose extraction patterns.
MOLAR_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(p|n|u|µ|μ|m)?\s*(?:m|mol\s*/\s*l)\b"
    r"(?!\s*(?:clean|reads?|pair|base|bp|frag|spot|tris|mes|licl|naac|edta|hepes|sds|mops|pbs)\b)",
    re.I,
)
MASS_VOL_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(n|u|µ|μ|m)?(g)\s*/\s*(m?l)\b",
    re.I,
)
PERCENT_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*%"
    r"(?!\s*(?:\([wv]/[wv]\)\s*)?(?:relative\s+humidity|humidity|rh|agar|phytoagar|gelrite|"
    r"tween|silwet|triton|dmso|ethanol|etoh|bleach|naocl|sds)\b)",
    re.I,
)
TEMP_RE = re.compile(
    r"(?<![a-z0-9.])(?<!\w-)(-?\d+(?:\.\d+)?)"
    r"(?:\s*(?:°|deg(?:rees?)?\.?)\s*c|\s+c|"
    r"(?-i:C)(?!\s*(?:nuclei|nucleus|ploidy|dna|cells?|chromatin)))\b",
    re.I,
)
_TEMP_PREFIX = re.compile(
    r"\b(?:at|to|temp\w*|cold|chill\w*|freez\w*|heat\w*|incubat\w*)\s*$", re.I
)
PPFD_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(?:u|µ|μ)mol(?:\s*m-?2\s*s-?1|\s*/\s*m2\s*/\s*s)?\b",
    re.I,
)
GRAY_RE = re.compile(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*gy\b", re.I)
PPM_RE = re.compile(r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*ppm\b", re.I)
OD_RE = re.compile(r"\bod\s*600\s*[=:]?\s*(\d+(?:\.\d+)?)\b", re.I)

# Timepoint extraction patterns (applied after stripping PHOTOPERIOD_CLAUSE and PLANT_AGE).
POST_INOC_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(hpi|dpi|h\s*post[- ]?(?:inocul\w*|infect\w*)|"
    r"hours?\s+post[- ]?(?:inocul\w*|infect\w*)|d\s*post[- ]?(?:inocul\w*|infect\w*)|"
    r"days?\s+post[- ]?(?:inocul\w*|infect\w*))\b",
    re.I,
)
DURATION_RE = re.compile(
    r"(?<![a-z0-9.])(\d+(?:\.\d+)?)\s*(min(?:ute)?s?|h(?:our|r)?s?|d(?:ay)?s?|w(?:eek)?s?)\b",
    re.I,
)
ZT_RE = re.compile(r"\bzt\s*(\d+(?:\.\d+)?)\b", re.I)

# Units / prefixes for SI normalization.
_MOLAR_TO_NM = {"p": 1e-3, "n": 1.0, "u": 1e3, "µ": 1e3, "μ": 1e3, "m": 1e6, "": 1e9}
_TEMP_STIMULI = {"heat", "cold"}
_DEFICIENCY_STIMULI = {
    "nitrogen_deficiency",
    "phosphate_deficiency",
    "iron_deficiency",
    "potassium_deficiency",
    "sulfur_deficiency",
}


DEFAULT_PEAK_HOURS: tuple[float, float] = (6.0, 24.0)
_TIMEPOINT_PARSE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(min|hpi|h|dpi|d|wk)\s*$", re.I)
_DOSE_PARSE = re.compile(
    r"^\s*(?:OD600=)?(-?\d+(?:\.\d+)?)\s*"
    r"(pM|nM|uM|mM|M|ng/mL|ug/mL|mg/L|g/L|%|C|Gy|ppm|umol/m2/s)?\s*$"
)
_UNIT_HOURS = {"min": 1.0 / 60.0, "h": 1.0, "hpi": 1.0, "d": 24.0, "dpi": 24.0, "wk": 168.0}


@dataclass(frozen=True)
class TermRule:
    id: str
    peco: str
    category: str
    peco_broader: bool
    pattern: re.Pattern[str]
    peak_hours: tuple[float, float] = DEFAULT_PEAK_HOURS
    subterms: tuple[tuple[str, re.Pattern[str]], ...] = ()


@dataclass(frozen=True)
class CanonicalTreatment:
    """Normalized treatment identity, dose, and timepoint."""

    canonical: str  # ontology slug (or sorted '+' join), "control", "other", or ""
    dose: str = ""
    timepoint: str = ""
    is_control: bool = False
    # What decided `canonical` (runs-qc `treatment_basis`): "model" for the cached model answer
    # for the treatment text (`genesis sheets normalize --field treatment`), "pattern" for the
    # patterns of treatment_ontology.yaml, "" when unresolved. Provenance only: two values
    # with the same treatment are equal whatever decided them.
    basis: str = field(default="", compare=False)


def _combine(patterns: list[str]) -> re.Pattern[str]:
    return re.compile("|".join(f"(?:{p})" for p in patterns), re.I)


@cache
def load_rules() -> tuple[TermRule, ...]:
    raw = yaml.safe_load(ONTOLOGY_PATH.read_text()) or {}
    rules: list[TermRule] = []
    for entry in raw.get("terms") or []:
        pats = list(entry.get("patterns") or [])
        subterms = tuple(
            (sub_id, _combine(list(sub_pats)))
            for sub_id, sub_pats in (entry.get("subterms") or {}).items()
            if sub_pats
        )
        raw_peak = entry.get("peak_hours")
        peak = (
            (float(raw_peak[0]), float(raw_peak[1]))
            if isinstance(raw_peak, list) and len(raw_peak) == 2
            else DEFAULT_PEAK_HOURS
        )
        rules.append(
            TermRule(
                id=str(entry["id"]),
                peco=str(entry.get("peco", "")),
                category=str(entry.get("category", "")),
                peco_broader=entry.get("peco_match") == "broader",
                pattern=_combine(pats),
                peak_hours=peak,
                subterms=subterms,
            )
        )
    return tuple(rules)


@cache
def _rules_by_id() -> dict[str, TermRule]:
    return {rule.id: rule for rule in load_rules()}


def timepoint_hours(timepoint: str) -> float | None:
    """Convert a normalized timepoint ('30 min', '6 h', '24 hpi', '3 d') to hours, or None."""
    if not timepoint:
        return None
    best: float | None = None
    for part in timepoint.split(";"):
        m = _TIMEPOINT_PARSE.match(part)
        if not m:
            continue
        hours = float(m.group(1)) * _UNIT_HOURS[m.group(2).lower()]
        best = hours if best is None else max(best, hours)
    return best


def peak_window(canonical: str) -> tuple[float, float]:
    """Canonical peak response window `(low_hours, high_hours)` for a stimulus slug.

    Resolves pathogen subterms (`bacterial_pathogen:pseudomonas_syringae` -> `bacterial_pathogen`)
    and multi-stress joins (`drought+heat` -> geometric mean of constituent windows).
    """
    if not canonical or canonical in ("control", "other", "not stated", "uncertain"):
        return DEFAULT_PEAK_HOURS
    by_id = _rules_by_id()
    windows: list[tuple[float, float]] = []
    for part in canonical.split("+"):
        base = part.strip().split(":")[0]
        if base in by_id:
            windows.append(by_id[base].peak_hours)
    if not windows:
        return DEFAULT_PEAK_HOURS
    if len(windows) == 1:
        return windows[0]
    low = math.exp(sum(math.log(w[0]) for w in windows) / len(windows))
    high = math.exp(sum(math.log(w[1]) for w in windows) / len(windows))
    return (low, high)


def peak_distance(canonical: str, timepoint: str) -> float:
    """Log-ratio distance of `timepoint` from `canonical`'s biological peak window.

    Returns 0.0 when `timepoint` falls inside `[low_h, high_h]`, positive values outside
    (penalizing both too-early pre-response points and chronic/senescent points), and
    `math.inf` when no timepoint is stated.
    """
    hours = timepoint_hours(timepoint)
    if hours is None or hours <= 0:
        return math.inf
    low, high = peak_window(canonical)
    if hours < low:
        return math.log(low / hours)
    if hours > high:
        return math.log(hours / high)
    return 0.0


def dose_magnitude(dose: str) -> tuple[int, float]:
    """Comparable `(has_dose, magnitude)` for ranking stronger doses within a stimulus group."""
    if not dose:
        return (0, -1.0)
    part = dose.split(";")[0].strip()
    m = _DOSE_PARSE.match(part)
    if not m:
        return (1, 0.0)
    val = float(m.group(1))
    unit = m.group(2) or ""
    molar = {"pM": 1e-3, "nM": 1.0, "uM": 1e3, "mM": 1e6, "M": 1e9}
    if unit in molar:
        return (1, val * molar[unit])
    mass = {"ng/mL": 1e-3, "ug/mL": 1.0, "mg/L": 1.0, "g/L": 1e3}
    if unit in mass:
        return (1, val * mass[unit])
    if unit == "C":
        return (1, abs(val - 22.0))
    return (1, abs(val))


@cache
def peco_terms() -> dict[str, str]:
    """PECO id -> name for every current term of the release in data/peco_terms.tsv."""
    lines = (line for line in PECO_PATH.read_text().splitlines()[2:] if line)
    return dict(line.split("\t", 1) for line in lines)


def peco(canonical: str) -> str:
    """The PECO term(s) of a canonical treatment, '+'-joined like the slugs ('drought+heat'):
    'control' is PECO control exposure; 'other', '' and unresolved values have none."""
    if canonical == "control":
        return PECO_CONTROL
    rules = _rules_by_id()
    found = [
        rules[part.split(":", 1)[0]].peco
        for part in canonical.split("+")
        if part.split(":", 1)[0] in rules
    ]
    return "+".join(found) if found and len(found) == len(canonical.split("+")) else ""


@cache
def term_ids() -> frozenset[str]:
    ids: set[str] = set()
    for rule in load_rules():
        ids.add(rule.id)
        for sub_id, _ in rule.subterms:
            ids.add(f"{rule.id}:{sub_id}")
    return frozenset(ids)


@cache
def canonical_enum() -> tuple[str, ...]:
    """Top-level ontology IDs plus control/other/not stated/uncertain for LLM schemas."""
    return (
        "control",
        *(rule.id for rule in load_rules()),
        "other",
        "not stated",
        "uncertain",
    )


def _fmt_number(value: float) -> str:
    if value == int(value):
        return str(int(value))
    return f"{value:.4g}"


def _format_molar(value: float, prefix: str) -> str:
    nm = value * _MOLAR_TO_NM[prefix.lower()]
    if nm >= 1e9:
        return f"{_fmt_number(nm / 1e9)} M"
    if nm >= 1e6:
        return f"{_fmt_number(nm / 1e6)} mM"
    if nm >= 1e3:
        return f"{_fmt_number(nm / 1e3)} uM"
    if nm >= 1.0:
        return f"{_fmt_number(nm)} nM"
    return f"{_fmt_number(nm * 1e3)} pM"


def strip_photoperiod(text: str) -> str:
    """Remove routine growth-chamber photoperiod clauses so they do not trigger false matches."""
    return PHOTOPERIOD_CLAUSE.sub(" ", text)


@lru_cache(maxsize=16384)
def normalize_dose(text: str, *, include_ambient_temp: bool = False) -> tuple[str, bool]:
    """Extract canonical SI dose string and whether an explicit zero dose (control) appeared."""
    if not text:
        return "", False
    cleaned = ROUTINE_MEDIUM_CLAUSE.sub(" ", strip_photoperiod(text))
    doses: list[str] = []
    zero = False

    for m in MOLAR_RE.finditer(cleaned):
        val = float(m.group(1))
        prefix = m.group(2) or ""
        token = m.group(0)
        if not prefix and "mol" not in token.lower():
            # Bare "M" without SI prefix: require uppercase M, whitespace (avoid "20M" reads or
            # "17M" sample IDs), and plausible biological concentration (<= 5 M).
            if "M" not in token or not re.search(r"\sM$", token) or val > 5.0:
                continue
        if val == 0:
            zero = True
            continue
        doses.append(_format_molar(val, prefix))

    for m in MASS_VOL_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        prefix = (m.group(2) or "").lower().replace("µ", "u").replace("μ", "u")
        vol = "mL" if m.group(4).lower() == "ml" else "L"
        doses.append(f"{_fmt_number(val)} {prefix}g/{vol}")

    for m in PERCENT_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        doses.append(f"{_fmt_number(val)}%")

    for m in PPFD_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        doses.append(f"{_fmt_number(val)} umol/m2/s")

    for m in GRAY_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        doses.append(f"{_fmt_number(val)} Gy")

    for m in PPM_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        doses.append(f"{_fmt_number(val)} ppm")

    for m in OD_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        doses.append(f"OD600={_fmt_number(val)}")

    for m in TEMP_RE.finditer(cleaned):
        val = float(m.group(1))
        token = m.group(0)
        # Skip bare glued ploidy counts (2C, 4C, 8C, 16C) unless degree/space/temp-context present.
        if (
            val in (2.0, 4.0, 8.0, 16.0)
            and re.fullmatch(r"\d+C", token)
            and not _TEMP_PREFIX.search(cleaned[: m.start()])
        ):
            continue
        if not include_ambient_temp and 19.0 <= val <= 24.0:
            continue
        doses.append(f"{_fmt_number(val)} C")

    unique = list(dict.fromkeys(doses))
    return "; ".join(unique[:2]), zero and not unique


@lru_cache(maxsize=16384)
def normalize_timepoint(text: str) -> tuple[str, bool]:
    """Extract canonical treatment timepoint and whether an explicit zero baseline appeared.

    Ignores routine photoperiods (`16h light / 8h dark`) and plant developmental age
    (`14-day-old`, `7 DAG`).
    """
    if not text:
        return "", False
    cleaned = PLANT_AGE.sub(" ", strip_photoperiod(text))
    points: list[str] = []
    zero = False

    for m in POST_INOC_RE.finditer(cleaned):
        val = float(m.group(1))
        if val == 0:
            zero = True
            continue
        hours = val * 24.0 if m.group(2).lower().startswith("d") else val
        points.append(f"{_fmt_number(hours)} hpi")
    cleaned_no_pi = POST_INOC_RE.sub(" ", cleaned)

    for m in DURATION_RE.finditer(cleaned_no_pi):
        val = float(m.group(1))
        raw_unit = m.group(2).lower()
        if val == 0:
            zero = True
            continue
        if raw_unit.startswith("min"):
            if val >= 60 and val % 60 == 0:
                points.append(f"{_fmt_number(val / 60)} h")
            else:
                points.append(f"{_fmt_number(val)} min")
        elif raw_unit.startswith("h"):
            points.append(f"{_fmt_number(val)} h")
        elif raw_unit.startswith("d"):
            points.append(f"{_fmt_number(val * 24.0)} h")
        elif raw_unit.startswith("w"):
            points.append(f"{_fmt_number(val * 168.0)} h")

    for m in ZT_RE.finditer(cleaned_no_pi):
        val = float(m.group(1))
        points.append(f"ZT{_fmt_number(val)}")

    unique = list(dict.fromkeys(points))
    return "; ".join(unique[:2]), zero and not unique


def _clean_for_match(text: str) -> str:
    """Strip internal title-rule boilerplate and turn underscores into spaces for \\b matching."""
    return TITLE_LACKS_CONTROL.sub("", text).replace("_", " ").strip()


def _has_control_signal(text: str) -> bool:
    cleaned = _NON_CONTROL_CONTEXT.sub(" ", text)
    return bool(CONTROL_WORD.search(cleaned) or NEGATED_TREATMENT.search(cleaned))


@lru_cache(maxsize=16384)
def _match_terms_cached(text: str) -> tuple[str, ...]:
    cleaned = NEGATED_TREATMENT.sub(
        " ",
        ZERO_STRESS_CLAUSE.sub(
            " ", ROUTINE_MEDIUM_CLAUSE.sub(" ", strip_photoperiod(_clean_for_match(text)))
        ),
    )
    found: set[str] = set()
    for rule in load_rules():
        sub_hits = [f"{rule.id}:{sub_id}" for sub_id, pat in rule.subterms if pat.search(cleaned)]
        if sub_hits:
            found.update(sub_hits)
        elif rule.pattern.search(cleaned):
            found.add(rule.id)
    # Explicit deficiency beats bare reagent supply (e.g. "0 mM KNO3" -> nitrogen_deficiency).
    if "nitrogen_deficiency" in found:
        found.discard("nitrogen_supply")
    if "phosphate_deficiency" in found:
        found.discard("phosphate_supply")
    return tuple(sorted(found))


def match_terms(text: str) -> list[str]:
    """Return sorted unique canonical ontology slugs matched in `text`."""
    if not text:
        return []
    return list(_match_terms_cached(text))


def _has_specific_phrase(text: str) -> bool:
    stripped = TITLE_PREFIX.sub("", text).strip()
    if not stripped:
        return False
    cleaned = strip_photoperiod(stripped).strip()
    if not cleaned:
        return False
    tokens = [t for t in NON_WORD_SPLIT.split(cleaned) if t]
    return bool(tokens) and not all(GENERIC_TOKEN.fullmatch(t) for t in tokens)


def normalize_canonical_label(label: str) -> str:
    """Validate and normalize a canonical slug (including sorted '+' multi-stress joins)."""
    raw = (label or "").strip().lower()
    if raw in ("control", "other", "not stated", "uncertain", ""):
        return raw
    known = term_ids()
    parts = [p.strip() for p in raw.split("+") if p.strip()]
    if parts and all(p in known for p in parts):
        return "+".join(sorted(set(parts)))
    # Fall back to matching the string through ontology rules.
    hits = match_terms(raw)
    if hits:
        return "+".join(hits)
    return ""


def text_key(text: str) -> str:
    """The comparable form of a treatment text: lower case, single spaces, at most 200 chars."""
    return " ".join(text[:200].lower().split())


@cache
def normalized() -> dict[str, tuple[str, tuple[str, ...]]]:
    """text key -> (kind, stimulus slugs) from data/normalized/treatment.tsv (issue #50)."""
    if not NORMALIZED_PATH.exists():
        return {}
    known = term_ids()
    rows: dict[str, tuple[str, tuple[str, ...]]] = {}
    with NORMALIZED_PATH.open(newline="") as handle:
        for row in csv.DictReader(handle, delimiter="\t"):
            slugs = tuple(slug for slug in row["stimuli"].split("+") if slug in known)
            rows[row["text"]] = (row["kind"], slugs)
    # "title lacks the control marker ... | <text>" and "title: 24h | <text>" were read for what
    # <text> says: their answer is also <text>'s ("HNT" alone tells a reader nothing), unless it
    # has a telling one of its own or they disagree. A bare time inherits nothing: "12 hours" behind
    # "title: treated" is a treated sample, and in another study a control.
    behind: dict[str, set[tuple[str, tuple[str, ...]]]] = {}
    for text, answer in rows.items():
        own = TITLE_NOTE.sub("", text, count=1)
        if own and own != text and not TIME_ONLY.fullmatch(own):
            behind.setdefault(own, set()).add(answer)
    for own, answers in behind.items():
        if len(answers) == 1 and rows.get(own, (KIND_NONE, ()))[0] == KIND_NONE:
            rows[own] = next(iter(answers))
    return rows


def _with_subterms(slug: str, cleaned: str) -> str:
    """'bacterial_pathogen' -> 'bacterial_pathogen:pseudomonas_syringae' when the text names it."""
    rule = _rules_by_id().get(slug)
    if rule is None:
        return slug
    hits = [f"{slug}:{sub_id}" for sub_id, pattern in rule.subterms if pattern.search(cleaned)]
    return "+".join(hits) if hits else slug


def _from_model(primary: str, answer: tuple[str, tuple[str, ...]]) -> CanonicalTreatment:
    kind, slugs = answer
    if kind == KIND_CONTROL:
        return CanonicalTreatment("control", "", "", is_control=True, basis=BASIS_MODEL)
    cleaned = _clean_for_match(primary)
    timepoint, _ = normalize_timepoint(cleaned)
    dose, _ = normalize_dose(cleaned, include_ambient_temp=bool(set(slugs) & _TEMP_STIMULI))
    parts = sorted({part for slug in slugs for part in _with_subterms(slug, cleaned).split("+")})
    return CanonicalTreatment("+".join(parts) or "other", dose, timepoint, basis=BASIS_MODEL)


# Time zero of these is not before the stimulus: the plants are already stressed or treated.
STILL_TREATED = re.compile(
    r"recover|re-?hydrat|re-?water|re-?suppl|releas|reached|elevated|pre-?treat|post[- ](?:heat|"
    r"cold|stress)|after (?:heat|cold|stress)|\bthen\b|\bfollowed\b",
    re.I,
)


def time_zero(text: str) -> bool:
    """Whether a treatment text is the baseline sampled when the treatment starts ("0 h with
    Guy11", "cordycepin 0 h"): its only time is zero and nothing came before."""
    timepoint, zero = normalize_timepoint(_clean_for_match(text))
    return zero and not timepoint and not STILL_TREATED.search(text)


def canonicalize(
    treatment: str,
    text: str = "",
    *,
    fallback_text: str = "",
    study_text: str = "",
) -> CanonicalTreatment:
    """The cached model answer for the treatment text when there is one (issue #50), else the
    patterns of treatment_ontology.yaml (`by_patterns`). Where the model names no stimulus the
    patterns still may: a treatment it gives no slug takes one the patterns read in the text,
    sample title or study title; a text it finds no condition in keeps a control the patterns
    read there (routine growth such as "16h light, 8h dark, 20C", "plusMg"), and otherwise only
    the sample and study titles are read. The model names the stimulus of a time-zero sample too,
    but that sample is the baseline (`time_zero`)."""
    primary = text.strip()
    answer = normalized().get(text_key(primary)) if primary else None
    rules = partial(by_patterns, treatment, fallback_text=fallback_text, study_text=study_text)
    if answer is None:
        found = rules(text)
    elif answer[0] == KIND_NONE:
        found = rules(text)
        if not found.is_control:
            found = rules("")
    else:
        found = _from_model(primary, answer)
        if "+" not in found.canonical and time_zero(primary):
            return CanonicalTreatment("control", "", "", is_control=True, basis=BASIS_PATTERN)
        if found.canonical == "other":
            named = rules(text)
            if named.canonical not in ("", "other", "control"):
                found = named
        if found.basis == BASIS_MODEL:
            return found
    return replace(found, basis=BASIS_PATTERN) if found.canonical else found


def by_patterns(
    treatment: str,
    text: str = "",
    *,
    fallback_text: str = "",
    study_text: str = "",
) -> CanonicalTreatment:
    """Canonicalize treatment class, stimulus slug, SI dose, and normalized timepoint.

    Resolution order for stimulus identity:
    1. Explicit `control / untreated`, solvent/baseline label, or zero dose/timepoint -> `control`.
    2. Primary `text` (structured treatment / condition attributes).
    3. `fallback_text` (sample title / description) when `text` yielded no stimulus.
    4. `study_text` (study title) when neither `text` nor `fallback_text` yielded a stimulus
       and the sample is marked treated / other condition.
    """
    raw_treatment = (treatment or "").strip()
    primary = (text or "").strip()
    primary_clean = _clean_for_match(primary)
    primary_label = TITLE_PREFIX.sub("", primary_clean).strip()
    fallback = (fallback_text or "").strip()
    fallback_clean = _clean_for_match(fallback)
    study = (study_text or "").strip()

    # 1. Explicit control class or exact baseline/solvent label in primary text.
    if raw_treatment == "control / untreated":
        return CanonicalTreatment("control", "", "", is_control=True)
    if primary_label and (
        CONTROL_LABEL.fullmatch(primary_label) or NEGATED_TREATMENT.fullmatch(primary_label)
    ):
        return CanonicalTreatment("control", "", "", is_control=True)

    # Extract timepoint strictly from sample-level text (never study title ranges).
    timepoint, zero_time = normalize_timepoint(primary_clean)
    if not timepoint and not zero_time and fallback_clean:
        timepoint, zero_time = normalize_timepoint(fallback_clean)

    # Check primary text for ontology terms.
    terms = match_terms(primary_clean)
    # Explicit control wording in primary text overrides fallback/study stimulus matching
    # (e.g. "Unwounded" in a wounding study, "Ground" in an ISS study, "not inoculated",
    # "control for 3AT, ABA, MV and SA treatments").
    if (
        primary_clean
        and _has_control_signal(primary_clean)
        and not (set(terms) & _DEFICIENCY_STIMULI)
    ):
        if (
            not terms
            or NEGATED_TREATMENT.search(primary_clean)
            or re.search(
                r"\b(?:unwounded|non[- ]?wounded|non[- ]?saline|not inoculated|uninoculated|"
                r"non[- ]?inoculated|uninfected|non[- ]?infected|uninfested|pgr[- ]?free|"
                r"pi[- ]?sufficien\w*|ground[- ]?control|plusmg|control\s+for|negative\s+control|"
                r"untreated\s+control|mock\s+control)\b",
                primary_clean,
                re.I,
            )
        ):
            return CanonicalTreatment("control", "", "", is_control=True)

    # Extract dose from primary text (deferring ambient temperature unless heat/cold matched).
    dose, zero_dose = normalize_dose(
        primary_clean, include_ambient_temp=bool(set(terms) & _TEMP_STIMULI)
    )

    # Explicit 0 mM / 0 uM / 0 hpi without another active dose/timepoint (and not a zero-nutrient
    # deficiency like "0 mM KNO3" or "0 mM Pi") -> control baseline.
    if (
        (zero_dose or zero_time)
        and not dose
        and not timepoint
        and not (set(terms) & _DEFICIENCY_STIMULI)
    ):
        return CanonicalTreatment("control", "", "", is_control=True)

    # If primary text is purely a routine photoperiod/ambient growth description (no stimulus).
    if primary_label and not terms:
        rem = strip_photoperiod(primary_label).strip(" ,;:|/-()")
        if not rem or AMBIENT_TEMP_ONLY.fullmatch(rem):
            return CanonicalTreatment("control", "", "", is_control=True)

    # 2. Fall back to sample descriptive text when primary text had no stimulus.
    if not terms and fallback_clean:
        fb_terms = match_terms(fallback_clean)
        if _has_control_signal(fallback_clean) and not (set(fb_terms) & _DEFICIENCY_STIMULI):
            return CanonicalTreatment("control", "", "", is_control=True)
        terms = fb_terms
        if not dose:
            dose, fb_zero = normalize_dose(
                fallback_clean, include_ambient_temp=bool(set(terms) & _TEMP_STIMULI)
            )
            if fb_zero and not dose and not timepoint:
                return CanonicalTreatment("control", "", "", is_control=True)

    # 3. Fall back to study title only when the run is already flagged treated/other AND the
    # study title unambiguously names a single stimulus (a multi-stress study title like
    # "cold, heat, and salt" cannot distinguish which run received which stress).
    if not terms and study and raw_treatment in ("treated", "other condition"):
        study_terms = match_terms(study)
        if len(study_terms) == 1:
            terms = study_terms

    if terms:
        # Re-check ambient temp dose if heat/cold came from fallback/study.
        if not dose and (set(terms) & _TEMP_STIMULI):
            dose, _ = normalize_dose(primary_clean or fallback_clean, include_ambient_temp=True)
        return CanonicalTreatment("+".join(terms), dose, timepoint, is_control=False)

    # No ontology term matched.
    if raw_treatment in ("not stated", "uncertain", ""):
        return CanonicalTreatment("", "", "", is_control=False)
    if _has_specific_phrase(primary):
        return CanonicalTreatment("other", dose, timepoint, is_control=False)
    # Generic "treated" / "title: 6h" with no identifiable stimulus anywhere -> unresolved.
    return CanonicalTreatment("", dose, timepoint, is_control=False)


def describe(value: CanonicalTreatment) -> str:
    """Compact human-readable summary, e.g. 'salt | 150 mM | 6 h'."""
    parts = [p for p in (value.canonical, value.dose, value.timepoint) if p]
    return " | ".join(parts)


def as_dict(value: CanonicalTreatment) -> dict[str, Any]:
    return {
        "treatment_canonical": value.canonical,
        "treatment_dose": value.dose,
        "treatment_timepoint": value.timepoint,
    }


def exclusion_reason(
    canonical: str,
    *,
    exclude_unhelpful: bool = True,
    exclude_other: bool = True,
    exclude_weird: bool = True,
) -> str:
    """Return an exclusion reason if `canonical` belongs to an excluded treatment bucket."""
    parts = [p.strip().lower() for p in (canonical or "").split("+") if p.strip()]
    if not parts:
        return ""
    if exclude_unhelpful:
        for part in parts:
            base = part.split(":", 1)[0]
            if part in EXCLUDED_TREATMENTS or base in EXCLUDED_TREATMENTS:
                return f"excluded unhelpful treatment ({part})"
    if exclude_other:
        for part in parts:
            if part in UNMAPPED_TREATMENTS:
                return f"excluded unhelpful treatment ({part})"
    if exclude_weird:
        for part in parts:
            base = part.split(":", 1)[0]
            if part in WEIRD_TREATMENTS or base in WEIRD_TREATMENTS:
                return f"excluded weird treatment ({part})"
    return ""


def filter_candidates(
    candidates: Iterable[Any],
    *,
    exclude_unhelpful: bool = True,
    exclude_other: bool = True,
    exclude_weird: bool = True,
) -> int:
    """Mark kept candidates with excluded unhelpful or weird treatments as left out."""
    dropped = 0
    for item in candidates:
        if getattr(item, "reason", ""):
            continue
        sample = getattr(item, "sample", None)
        if sample is None:
            continue
        reason = exclusion_reason(
            getattr(sample, "treatment_canonical", ""),
            exclude_unhelpful=exclude_unhelpful,
            exclude_other=exclude_other,
            exclude_weird=exclude_weird,
        )
        if reason:
            item.reason = reason
            dropped += 1
    return dropped
