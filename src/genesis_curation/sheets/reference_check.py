"""Problems in a genome and its annotation that only show later, as reads lost or mislabelled.

`check(fasta, gff)` reports:
- features on sequences the FASTA lacks, or past their end;
- transcripts with coding parts and no exon (featureCounts then counts no read), and exons that
  run across the introns their coding parts show (introns are then counted, and the aligner is
  given no splice sites);
- exons that hang on the gene itself, as in RefSeq pseudogenes: gffread writes them without a
  `gene_id`, and featureCounts then stops for every sample;
- coding sequences that hold inner stops: the gene models belong to another assembly, are
  shifted, or sit on a chromosome that was turned around. This is judged by sequence, since one
  bad chromosome hides in a genome-wide mean. Few starts with ATG but no inner stops are
  partial gene models, given in `notes`;
- the same sequence twice, and genomes that hold every chromosome several times (each allele of
  an autopolyploid): reads then map to several places and unique counting loses them.
"""

from __future__ import annotations

import gzip
import hashlib
import re
import zlib
from collections import Counter, defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO

MIN_START = 0.85  # share of coding sequences that start with ATG
MAX_STOP = 0.10  # share that hold an inner stop
MIN_MODELS = 50  # coding sequences needed to judge one sequence
MIN_REPEATED = 0.3  # share of coding sequences with two or more near-identical copies
WORD = 31
MAX_JOINED = 0.1  # share of spliced transcripts whose exon runs across the introns
COMPLEMENT = str.maketrans("ACGTN", "TGCAN")
STOPS = {"TAA", "TAG", "TGA"}
PARENT = re.compile(r"(?:^|;)\s*Parent=([^;]+)")
IDENTIFIER = re.compile(r"(?:^|;)\s*ID=([^;]+)")
EXCEPTION = re.compile(r"(?:^|;)\s*(?:pseudo=true|exception=|partial=true)")


def opened(path: Path) -> TextIO:
    return gzip.open(path, "rt") if path.suffix == ".gz" else path.open()


def sequences(path: Path) -> Iterator[tuple[str, str]]:
    name, parts = "", []
    with opened(path) as handle:
        for line in handle:
            if line.startswith(">"):
                if name:
                    yield name, "".join(parts).upper()
                name, parts = line[1:].split()[0], []
            else:
                parts.append(line.strip())
    if name:
        yield name, "".join(parts).upper()


def coding(sequence: str, parts: list[tuple[int, int, str, str]]) -> str:
    """The coding sequence of one transcript, from its first whole codon."""
    parts = sorted(parts)
    text = "".join(sequence[start - 1 : end] for start, end, _, _ in parts)
    first = parts[0]
    if first[2] == "-":
        text, first = text.translate(COMPLEMENT)[::-1], parts[-1]
    return text[int(first[3]) if first[3] in "012" else 0 :]


def sketch(text: str) -> int:
    """The smallest checksum of the sequence's 31-base words. Alleles, about 99% identical,
    mostly share it; the genes of a family or of two subgenomes mostly do not."""
    return min(zlib.crc32(text[i : i + WORD].encode()) for i in range(len(text) - WORD + 1))


def check(fasta: Path, gff: Path, organelles: tuple[str, ...] = ("Mt", "Pt")) -> dict[str, Any]:
    """Counts and a list of `problems` ([] when none is found)."""
    parts: dict[str, dict[str, list[tuple[int, int, str, str]]]] = defaultdict(
        lambda: defaultdict(list)
    )
    ends: Counter[str] = Counter()
    exons: Counter[str] = Counter()  # by transcript, and by the gene of the transcript
    genes_of: dict[str, str] = {}
    odd: set[str] = set()
    gene_names: set[str] = set()
    genes = 0
    with opened(gff) as handle:
        for line in handle:
            if line.startswith("##FASTA"):
                break
            cells = line.rstrip("\n").split("\t")
            if line.startswith("#") or len(cells) != 9:
                continue
            name, _, kind, start, end, _, strand, phase, notes = cells
            ends[name] = max(ends[name], int(end))
            genes += kind == "gene"
            own = IDENTIFIER.search(notes)
            if own and kind.endswith("gene"):
                gene_names.add(own[1])
            if own and EXCEPTION.search(notes):
                odd.add(own[1])
            parent = PARENT.search(notes)
            if own and parent and kind not in ("exon", "CDS"):
                genes_of[own[1]] = parent[1]
            for transcript in parent[1].split(",") if parent else ():
                if kind == "exon":
                    exons[transcript] += 1
                elif kind == "CDS":
                    parts[name][transcript].append((int(start), int(end), strand, phase))
                    if EXCEPTION.search(notes):
                        odd.add(transcript)
    problems: list[str] = []
    notes: list[str] = []  # worth knowing, no reason to stop
    copies: dict[str, list[str]] = defaultdict(list)
    models: dict[int, set[int]] = defaultdict(set)
    lengths: dict[str, int] = {}
    total = starts = stops = 0
    for name, sequence in sequences(fasta):
        lengths[name] = len(sequence)
        copies[hashlib.md5(sequence.encode()).hexdigest()].append(name)
        good = bad = count = 0
        for transcript, pieces in parts.get(name, {}).items():
            if name in organelles or transcript in odd:
                continue  # RNA editing, trans-splicing and stated exceptions
            text = coding(sequence, pieces)
            if len(text) < 90:
                continue
            count += 1
            good += text.startswith("ATG")
            bad += any(text[i : i + 3] in STOPS for i in range(0, len(text) - 5, 3))
            place = min(start for start, _, _, _ in pieces) // 10_000
            models[sketch(text)].add(hash((name, place)))  # one per locus, not per isoform
        total, starts, stops = total + count, starts + good, stops + bad
        if count >= MIN_MODELS and bad / count > MAX_STOP:
            problems.append(
                f"{name}: {good / count:.0%} of {count} coding sequences start with ATG and"
                f" {bad / count:.0%} hold a stop: gene models and sequence do not match"
            )
    if total >= MIN_MODELS and starts / total < MIN_START and stops / total <= MAX_STOP:
        notes.append(
            f"{starts / total:.0%} of coding sequences start with ATG: partial gene models"
        )
    if absent := sorted(ends.keys() - lengths.keys()):
        problems.append(f"{len(absent)} annotated sequences not in the FASTA: {absent[:5]}")
    if past := sorted(
        n for n, end in ends.items() if n not in organelles and end > lengths.get(n, end)
    ):
        problems.append(f"features past the end of {len(past)} sequences: {past[:5]}")
    if repeated := [names for names in copies.values() if len(names) > 1]:
        problems.append(f"{len(repeated)} sequences present more than once: {repeated[:3]}")
    if direct := exons.keys() & gene_names:
        problems.append(
            f"{len(direct)} genes hold their exons themselves, with no transcript between:"
            " featureCounts stops on the exons gffread leaves without a gene_id; add a transcript"
        )
    # Coding parts may hang on the gene itself (genomes annotated at EMBL).
    for transcript, count in list(exons.items()):
        if gene := genes_of.get(transcript):
            exons[gene] = max(exons[gene], count)
    pieces_of = {t: len(pieces) for rows in parts.values() for t, pieces in rows.items()}
    transcripts = pieces_of.keys()
    if not transcripts:
        problems.append("no coding sequences under transcripts")
    spliced = [t for t, count in pieces_of.items() if count > 1 and t in exons]
    joined = [t for t in spliced if exons[t] == 1]
    if len(spliced) >= MIN_MODELS and len(joined) / len(spliced) > MAX_JOINED:
        problems.append(
            f"{len(joined)} of {len(spliced)} spliced coding transcripts have one exon that runs"
            " across their introns: rebuild the exons from the coding parts and UTRs"
        )
    if bare := transcripts - exons.keys():
        problems.append(f"{len(bare)} of {len(transcripts)} coding transcripts have no exon")
    loci = sum(len(places) for places in models.values())
    many = sum(len(places) for places in models.values() if len(places) > 2) / max(loci, 1)
    if total >= MIN_MODELS and many > MIN_REPEATED:
        problems.append(
            f"{many:.0%} of coding sequences have two or more near-identical copies: the"
            " FASTA may hold every allele of each chromosome; keep one set"
        )
    return {
        "sequences": len(lengths),
        "bases": sum(lengths.values()),
        "genes": genes,
        "coding_transcripts": len(transcripts),
        "start_with_atg": round(starts / total, 4) if total else None,
        "inner_stops": round(stops / total, 4) if total else None,
        "repeated_genes": round(many, 4),
        "notes": notes,
        "problems": problems,
    }
