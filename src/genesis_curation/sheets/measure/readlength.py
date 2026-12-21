"""Runs with reads too long for the aligner.

STAR stops on a read longer than 650 bases (its compiled limit). ENA's counts give only a run's
mean read length, so a run with a few very long reads looks normal: PRJNA560045's 2x76 bp runs
hold 2-6 reads of 742-828 bases each. SRA stores such runs as alignments (a submitted BAM) and
rebuilds their reads from it. The screen asks SRA, first, whether it stores a run as
alignments (`sra-stat --quick`, its precomputed metadata, about a second a run), then, for
those runs only, the length of every read (`vdb-dump -C READ_LEN`, about a minute a run).
Results are cached per run in a TSV, so an interrupted screen resumes.
"""

from __future__ import annotations

import subprocess
import threading
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

STAR_MAX_READ = 650
COLUMNS = ("run", "stored", "spots", "longest", "reads_over_limit")

Stat = Callable[[str], str]  # run -> `sra-stat --quick --xml` output
Lengths = Callable[[str], Iterable[str]]  # run -> `vdb-dump -C READ_LEN -f tab` lines


@dataclass(frozen=True)
class Screen:
    run: str
    stored: str  # "alignments", "reads" or "error: <message>"
    spots: int = 0
    longest: int = 0
    reads_over_limit: int = 0

    @property
    def too_long(self) -> bool:
        return self.reads_over_limit > 0

    def line(self) -> str:
        values = (self.run, self.stored, self.spots, self.longest, self.reads_over_limit)
        return "\t".join(str(value).replace("\t", " ") for value in values)


def screen(run: str, stat: Stat, lengths: Lengths) -> Screen:
    """One run: its reads' lengths, read only if SRA stores the run as alignments."""
    try:
        if "<Ref seqId" not in stat(run):  # an empty <AlignInfo> means stored as reads
            return Screen(run, "reads")
        spots = longest = over = 0
        for line in lengths(run):
            spots += 1
            for value in line.split(","):
                length = int(value)
                longest = max(longest, length)
                over += length > STAR_MAX_READ
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return Screen(run, f"error: {str(error)[-200:]}")
    return Screen(run, "alignments", spots, longest, over)


def load(cache: Path) -> dict[str, Screen]:
    found: dict[str, Screen] = {}
    if cache.exists():
        for line in cache.read_text().splitlines()[1:]:
            run, stored, spots, longest, over = line.split("\t")
            if not stored.startswith("error"):  # errors are asked again
                found[run] = Screen(run, stored, int(spots), int(longest), int(over))
    return found


def screen_runs(
    runs: Iterable[str],
    cache: Path,
    stat: Stat,
    lengths: Lengths,
    *,
    workers: int = 8,
    log: Callable[[str], None] = lambda _: None,
) -> dict[str, Screen]:
    """Screen every run not yet in `cache`, appending each result as it comes."""
    found = load(cache)
    todo = sorted(set(runs) - set(found))
    log(f"read lengths: {len(found)} runs cached, {len(todo)} to screen")
    cache.parent.mkdir(parents=True, exist_ok=True)
    if not cache.exists():
        cache.write_text("\t".join(COLUMNS) + "\n")
    lock = threading.Lock()
    with cache.open("a") as out, ThreadPoolExecutor(max_workers=workers) as pool:
        for done, result in enumerate(pool.map(lambda r: screen(r, stat, lengths), todo), 1):
            with lock:
                out.write(result.line() + "\n")
                out.flush()
                found[result.run] = result
            if done % 1000 == 0:
                log(f"read lengths: {done}/{len(todo)} screened")
    return found


def sra_stat(executable: str) -> Stat:
    def stat(run: str) -> str:
        result = subprocess.run(
            [executable, "--quick", "--xml", run],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        if result.returncode:
            lines = result.stderr.strip().splitlines() or [f"exit {result.returncode}"]
            raise OSError(lines[-1][-300:])
        return result.stdout

    return stat


def read_lengths(executable: str) -> Lengths:
    def lengths(run: str) -> Iterator[str]:
        with subprocess.Popen(
            [executable, run, "-C", "READ_LEN", "-f", "tab"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as process:
            assert process.stdout is not None and process.stderr is not None
            for line in process.stdout:
                if line.strip():
                    yield line.strip()
            error = process.stderr.read()
            if process.wait():
                raise OSError((error.strip().splitlines() or ["vdb-dump failed"])[-1][-300:])

    return lengths
