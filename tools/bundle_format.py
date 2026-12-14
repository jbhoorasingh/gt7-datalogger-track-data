"""The track bundle format, version 5 — this repository's own copy.

The app defines v5 too: since datalogger 0.5 its `app/processing/track_bundle.py`
reads and writes the same documents (v4 then, v5 since 0.7), and its import
endpoint accepts every version from 1 up, upgrading in place. (Earlier revisions of this header
predate that — the format landed here first, and the app adopted it.) The
definition is still duplicated here on purpose: this repository's whole
toolchain is standard-library Python, and making "open a pull request"
require a datalogger checkout would be the wrong dependency in the wrong
direction. If the two implementations ever disagree, the app's module is
what the app does, and this module is what this repository accepts.

v4 exists because v3 cannot describe what a shared repository needs:

  * **Votes are keyed by source first.** In v3 a cell's votes are
    `{kind: [count, last_run]}`, counted per run. Run ordinals are local to
    one installation, so two people's counts are not comparable and merging
    their bundles silently invents agreement. v4 keys them
    `{kind: {source_id: [count, last_run]}}`, which is what makes a merge
    between two contributors mean anything.
  * **`meta.source_runs`** — `{source_id: runs}`, with `meta.runs` their sum.
    v3 records one installation's run count, which stops being a fact about
    the circuit the moment a second person contributes.
  * **`meta.official`** — the confirmed GT7 configuration. Nothing files a
    bundle without it, because a typed track name cannot place one.
  * **`corners` and `sections`** — authored rather than surveyed, so they are
    kept through a merge instead of being recomputed from evidence.
  * **`sectors`** (optional, datalogger 0.8) — authored like them: one record
    per sector boundary, the position where sector `n` ends. Two records make
    three sectors; the last runs to the start/finish line. A document without
    the key has no sectors and a consumer falls back to thirds of the lap.

v5 (datalogger 0.7, #96) changes what a record IS without changing what one
looks like: one record per metre per side **per road level**. Where a circuit
crosses over itself — Suzuka's bridge and the road beneath it — two records
share a plan cell, told apart by an elevation difference over LEVEL_SEP_M;
a record without elevation matches any level. A v4 file is a valid v5 file
exactly as it stands (its merge only ever kept one record per cell), so v4
is accepted here and stamped v5 on the way in.

Two implementations of one format is exactly the drift risk the "defer to
the app's validator" idea existed to prevent. It is guarded rather than
avoided: CI installs the app and asserts it still accepts every bundle this
repository ships, unchanged (`tools/check_app_agrees.py`). The day the two
definitions disagree, that job goes red and names the file.

What this checks is the format. What `validate.py` checks on top of it is
this repository's policy — a confirmed layout that exists in the catalog, a
matching filename, canonical on-disk form.
"""

from __future__ import annotations

import math
from typing import Any

BUNDLE_FORMAT = "gt7-datalogger-track-bundle"
BUNDLE_VERSION = 5

GRID_M = 1.0  # dedup cell: one record per metre per side, per road level
# Two records in one plan cell are the same metre unless their elevations
# differ by more than this — then the road passes over itself there and each
# is one level's border. The app's figure (track_bundle.LEVEL_SEP_M), chosen
# from the collected bundles: same-side records within 2 m of each other
# differ by at most 0.72 m, raw marks in one cell by 0.18 m, and a road a car
# can drive under is at least a car's height plus a deck above the other.
LEVEL_SEP_M = 3.0
MAX_POINTS = 50_000
MAX_FINISH_CROSSINGS = 20
MAX_SECTORS = 20  # sector boundaries; GT7 shows three sectors

# Resolution order, unchanged from v3: manual marks beat automatic inference
# outright rather than by majority, because the surface chars are blind to
# walls and paved run-off. Majority applies within a tier.
MANUAL_KINDS = ("wall", "runoff", "edge")  # driver-declared
AUTO_KINDS = ("auto", "straddle")  # inferred; "auto" is transition-derived
KIND_ORDER = MANUAL_KINDS + AUTO_KINDS

SIDES = ("L", "R")
DIRECTIONS = ("L", "R")

# Headings are unit vectors stored to 5 dp, so honest rounding moves the
# magnitude by ~1e-5. A thousandth fails a vector that was never normalised
# without quibbling over the last decimal place.
HEADING_TOLERANCE = 1e-3

# A contributor can act on a handful of problems; four thousand identical
# ones are a wall of text that buries the first.
MAX_REPORTED = 6


def edge_key(e: dict[str, Any]) -> tuple[int, int, str]:
    """The plan cell a record occupies: one metre of one side. Kind is voted
    on, not part of identity; elevation splits a cell into road levels."""
    return (round(e["x"] / GRID_M), round(e["z"] / GRID_M), e["side"])


def same_level(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two records at one plan position are on the same road. A
    record with no elevation (mapped before v3) matches anything."""
    ya, yb = a.get("y"), b.get("y")
    return ya is None or yb is None or abs(ya - yb) <= LEVEL_SEP_M


def tally(source_votes: dict[str, list[int]]) -> int:
    """A kind's total support across every source that has evidenced it."""
    return sum(entry[0] for entry in source_votes.values())


def resolve_kind(votes: dict[str, dict[str, list[int]]]) -> str:
    """The kind a cell's votes settle on: manual tier first, then majority."""
    for tier in (MANUAL_KINDS, AUTO_KINDS):
        present = [k for k in tier if votes.get(k)]
        if present:
            return max(present, key=lambda k: (tally(votes[k]), -KIND_ORDER.index(k)))
    return "auto"  # unreachable for well-formed records; never crash a load


# A re-drive of mapped ground almost never lands in the same 1 m cell: on the
# sync pull requests for Interlagos and Barcelona Rallycross the new records
# sat a median 0.9-1.0 m beside the published ones. Kept as records, two
# parallel lines a metre apart make the compiler's walk zigzag between them
# and break, so a merge that added only evidence published MORE gaps (the
# Interlagos left border went from none to four). So a new record that sits
# beside an existing one of the same side, level, heading and kind is the
# same border seen again, and is merged as votes on that record instead.
#
# Only BESIDE (at least FOLD_ASIDE_M across the existing record's heading): a
# record in line with it is the border continuing. Only the same kind: an
# edge line a metre from a run-off line is two real features, and folding one
# into the other would relabel it. Re-merging the seven open sync pull
# requests of 2026-12-14 this way: compiled gaps 23 -> 7, no kind change on a
# published record that the merge did not already make. Bundles already on
# main are untouched: the rule only decides what a merge adds.
FOLD_RADIUS_M = 1.5
FOLD_ASIDE_M = 0.5
FOLD_MIN_HEADING_DOT = 0.9  # ~25 degrees, sign-free: borders carry both directions


def _fold_cell(e: dict[str, Any]) -> tuple[str, int, int]:
    return (e["side"], math.floor(e["x"] / FOLD_RADIUS_M), math.floor(e["z"] / FOLD_RADIUS_M))


def _beside(held: dict[str, Any], e: dict[str, Any]) -> bool:
    """Whether `e` is the border `held` marks, re-driven a little to one side."""
    # The kind as voted, not only as resolved: a held record's resolved kind
    # can move as votes land on it, and a re-merge of the same upload must
    # still find it, or merging twice would not be a no-op.
    if held["side"] != e["side"] or (held["kind"] != e["kind"] and e["kind"] not in held["votes"]):
        return False
    dx, dz = e["x"] - held["x"], e["z"] - held["z"]
    if math.hypot(dx, dz) > FOLD_RADIUS_M or not same_level(held, e):
        return False
    hn = math.hypot(held["hx"], held["hz"])
    en = math.hypot(e["hx"], e["hz"])
    if hn < 1e-6 or en < 1e-6:
        return False
    if abs(held["hx"] * e["hx"] + held["hz"] * e["hz"]) / (hn * en) < FOLD_MIN_HEADING_DOT:
        return False
    return abs(dx * held["hz"] - dz * held["hx"]) / hn >= FOLD_ASIDE_M


def _merge_votes(cur: dict[str, Any], e: dict[str, Any]) -> None:
    for kind, sources in e["votes"].items():
        held = cur["votes"].setdefault(kind, {})
        for source, entry in sources.items():
            prior = held.get(source)
            if prior is None or (entry[1], entry[0]) > (prior[1], prior[0]):
                held[source] = list(entry)
    cur["kind"] = resolve_kind(cur["votes"])


def merge_edges(
    existing: list[dict[str, Any]], new: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Union on the dedup grid, combining votes; existing geometry wins.

    Where the app merges a *live run's* evidence into a stored bundle and so
    increments a count per run, this merges two stored documents. A per-source
    entry is a cumulative snapshot, not a delta, so the later one supersedes
    the earlier rather than adding to it — which is what makes contributing
    the same export twice a no-op instead of a doubling.

    Identity is a plan cell AND a road level (v5): evidence for a level the
    cell has not seen becomes a second record beside the first rather than a
    vote on it, so the road under a bridge keeps its own border.

    A new record beside an existing one of the same kind (see FOLD_RADIUS_M)
    is merged as votes on it rather than kept: the first line recorded keeps
    its position, and the re-drive still counts as corroboration.

    Records in `existing` are mutated; records copied out of `new` are never
    aliased.
    """
    merged = list(existing)
    index: dict[tuple[int, int, str], list[dict[str, Any]]] = {}
    near: dict[tuple[str, int, int], list[dict[str, Any]]] = {}
    for e in existing:
        index.setdefault(edge_key(e), []).append(e)
        near.setdefault(_fold_cell(e), []).append(e)
    for e in new:
        cell = index.setdefault(edge_key(e), [])
        cur = next((c for c in cell if same_level(c, e)), None)
        if cur is None:
            side, cx, cz = _fold_cell(e)
            cur = next((h for gx in (cx - 1, cx, cx + 1) for gz in (cz - 1, cz, cz + 1)
                        for h in near.get((side, gx, gz), ()) if _beside(h, e)), None)
            if cur is not None:
                _merge_votes(cur, e)
                continue
            if len(merged) >= MAX_POINTS:
                continue
            copy = {**e, "votes": {kind: {src: list(v) for src, v in sources.items()}
                                   for kind, sources in e["votes"].items()}}
            cell.append(copy)
            near.setdefault(_fold_cell(copy), []).append(copy)
            merged.append(copy)
            continue
        # Elevation backfill: a metre first mapped before v3 has no `y`, and
        # the next pass over it supplies one. Geometry otherwise stays
        # first-seen, but a null is not a measurement to defend.
        if cur.get("y") is None and e.get("y") is not None:
            cur["y"] = e["y"]
        _merge_votes(cur, e)
    return merged


def merge_finish(
    existing: list[dict[str, float]], new: list[dict[str, float]]
) -> list[dict[str, float]]:
    merged = list(existing)
    seen = {(round(c["x"]), round(c["z"])) for c in existing}
    for c in new:
        key = (round(c["x"]), round(c["z"]))
        if key in seen:
            continue
        seen.add(key)
        merged.append(c)
    return merged[-MAX_FINISH_CROSSINGS:]


# --- validation ---------------------------------------------------------------


def _is_number(value: Any) -> bool:
    # bool is an int in Python, and a heading of True is not a heading.
    return isinstance(value, (int, float)) and not isinstance(value, bool) \
        and math.isfinite(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _point(value: Any) -> bool:
    return isinstance(value, dict) and _is_number(value.get("x")) \
        and _is_number(value.get("z"))


def _fail(problems: list[str], message: str) -> None:
    """Record a problem, but stop building strings once the report is full."""
    if len(problems) <= MAX_REPORTED:
        problems.append(message)


def _check_meta(meta: Any, problems: list[str]) -> None:
    if not isinstance(meta, dict):
        _fail(problems, "meta is not an object")
        return
    if not isinstance(meta.get("track"), str) or not meta["track"].strip():
        _fail(problems, "meta.track is missing or empty")
    if not isinstance(meta.get("updated_at"), str) or not meta["updated_at"]:
        _fail(problems, "meta.updated_at is missing")

    sources = meta.get("source_runs")
    if not isinstance(sources, dict) or not sources:
        _fail(problems, "meta.source_runs is missing or empty — a v4 bundle "
                        "records which installation's runs its votes came from")
        return
    for source, count in sources.items():
        if not isinstance(source, str) or not source:
            _fail(problems, f"meta.source_runs has an unusable source id {source!r}")
        if not _is_int(count) or count < 0:
            _fail(problems, f"meta.source_runs[{source!r}] is {count!r}, "
                            "which is not a run count")

    total = sum(c for c in sources.values() if _is_int(c))
    if _is_int(meta.get("runs")) and meta["runs"] != total:
        # Not pedantry: meta.runs is the number the index and the site quote,
        # and a bundle whose total disagrees with its own sources has been
        # hand-edited somewhere that the vote counts probably were too.
        _fail(problems, f"meta.runs is {meta['runs']} but its sources total "
                        f"{total}")
    elif not _is_int(meta.get("runs")):
        _fail(problems, "meta.runs is missing")

    official = meta.get("official")
    if official is None:
        return  # allowed by the format; validate.py enforces the repo's policy
    if not isinstance(official, dict):
        _fail(problems, "meta.official is not an object")
        return
    for field in ("official_id", "official_name", "track", "layout"):
        if not isinstance(official.get(field), str) or not official[field]:
            _fail(problems, f"meta.official.{field} is missing or empty")
    if not _is_int(official.get("turns")) or official["turns"] < 0:
        _fail(problems, "meta.official.turns is not a turn count")
    if not _is_number(official.get("length_m")) or official["length_m"] <= 0:
        _fail(problems, "meta.official.length_m is not a length")
    if not isinstance(official.get("reverse"), bool):
        _fail(problems, "meta.official.reverse is not true or false")


def _check_edge(
    e: Any, where: str, sources: dict[str, Any] | None, problems: list[str]
) -> None:
    """`sources` is None when meta.source_runs was itself unusable, in which
    case provenance is not cross-checked — one bad meta must not reappear as
    a complaint against every record that cites it."""
    if not isinstance(e, dict):
        _fail(problems, f"{where} is not an object")
        return
    for field in ("x", "z", "hx", "hz"):
        if not _is_number(e.get(field)):
            _fail(problems, f"{where}: {field} is {e.get(field)!r}, not a number")
            return
    if e.get("y") is not None and not _is_number(e["y"]):
        _fail(problems, f"{where}: y is {e['y']!r} — a number or null")
    if e.get("tw") is not None and (not _is_number(e["tw"]) or e["tw"] <= 0):
        _fail(problems, f"{where}: tw is {e['tw']!r} — a positive width or null")
    if not _is_int(e.get("run")) or e["run"] < 0:
        _fail(problems, f"{where}: run is {e.get('run')!r}, not a run ordinal")
    if e.get("side") not in SIDES:
        _fail(problems, f"{where}: side is {e.get('side')!r}, not one of "
                        f"{'/'.join(SIDES)}")
    if e.get("kind") not in KIND_ORDER:
        _fail(problems, f"{where}: kind is {e.get('kind')!r}, not one of "
                        f"{', '.join(KIND_ORDER)}")

    magnitude = math.hypot(e["hx"], e["hz"])
    if abs(magnitude - 1.0) > HEADING_TOLERANCE:
        _fail(problems, f"{where}: heading ({e['hx']}, {e['hz']}) has magnitude "
                        f"{magnitude:.4f} — it should be a unit vector")

    votes = e.get("votes")
    if not isinstance(votes, dict) or not votes:
        _fail(problems, f"{where}: votes is missing or empty — every record is "
                        "evidenced by at least one source")
        return
    sound = True
    for kind, by_source in votes.items():
        if kind not in KIND_ORDER:
            _fail(problems, f"{where}: votes for unknown kind {kind!r}")
            sound = False
            continue
        if not isinstance(by_source, dict) or not by_source:
            # The v3 shape lands exactly here, so say what it looks like.
            _fail(problems, f"{where}: votes[{kind!r}] is {by_source!r} — v4 "
                            "keys votes by source: {source_id: [count, last_run]}")
            sound = False
            continue
        for source, entry in by_source.items():
            if not (isinstance(entry, list) and len(entry) == 2
                    and all(_is_int(v) for v in entry)
                    and entry[0] >= 1 and entry[1] >= 0):
                _fail(problems, f"{where}: votes[{kind!r}][{source!r}] is "
                                f"{entry!r}, not [count, last_run]")
                sound = False
                continue
            if sources is None:
                continue
            if source not in sources:
                _fail(problems, f"{where}: votes[{kind!r}] cites source "
                                f"{source!r}, which meta.source_runs does not list")
                sound = False
            elif _is_int(sources.get(source)) and entry[1] > sources[source]:
                _fail(problems, f"{where}: votes[{kind!r}][{source!r}] was last "
                                f"seen on run {entry[1]}, but that source has "
                                f"only {sources[source]} run(s)")
                sound = False

    # Only meaningful once the votes themselves are sound.
    if sound and e.get("kind") in KIND_ORDER and e["kind"] != resolve_kind(votes):
        _fail(problems, f"{where}: kind is {e['kind']!r}, but its votes resolve "
                        f"to {resolve_kind(votes)!r}")


def _check_edges(
    edges: Any, sources: dict[str, Any] | None, problems: list[str]
) -> None:
    if not isinstance(edges, list):
        _fail(problems, "edges is not an array")
        return
    if len(edges) > MAX_POINTS:
        _fail(problems, f"{len(edges):,} edge records — the format holds at most "
                        f"{MAX_POINTS:,}")
    seen: dict[tuple[int, int, str], list[tuple[int, dict[str, Any]]]] = {}
    for i, e in enumerate(edges):
        before = len(problems)
        _check_edge(e, f"edges[{i}]", sources, problems)
        if len(problems) != before:
            continue  # its geometry is already in question; don't key on it
        key = edge_key(e)
        held = seen.setdefault(key, [])
        # Two records for one metre of one side ON ONE LEVEL is the
        # contradiction the voting grid exists to prevent; a consumer would
        # draw both. On different levels they are a bridge and the road
        # beneath it, which is what v5 exists to keep (#96).
        first = next((j for j, other in held if same_level(other, e)), None)
        if first is not None:
            _fail(problems, f"edges[{i}] repeats the metre already held by "
                            f"edges[{first}] ({key[0]}, {key[1]}, {key[2]})")
        else:
            held.append((i, e))


def _check_finish(crossings: Any, problems: list[str]) -> None:
    if not isinstance(crossings, list):
        _fail(problems, "finish_crossings is not an array")
        return
    if len(crossings) > MAX_FINISH_CROSSINGS:
        _fail(problems, f"{len(crossings)} finish crossings — the format keeps "
                        f"at most {MAX_FINISH_CROSSINGS}")
    for i, c in enumerate(crossings):
        if not isinstance(c, dict):
            _fail(problems, f"finish_crossings[{i}] is not an object")
            continue
        for field in ("x", "z", "hx", "hz", "lap"):
            if not _is_number(c.get(field)):
                _fail(problems, f"finish_crossings[{i}]: {field} is "
                                f"{c.get(field)!r}, not a number")


def _check_corners(corners: Any, problems: list[str]) -> None:
    if not isinstance(corners, list):
        _fail(problems, "corners is not an array")
        return
    numbers: set[int] = set()
    for i, c in enumerate(corners):
        if not isinstance(c, dict):
            _fail(problems, f"corners[{i}] is not an object")
            continue
        n = c.get("n")
        if not _is_int(n) or n < 1:
            _fail(problems, f"corners[{i}]: n is {n!r}, not a corner number")
        elif n in numbers:
            _fail(problems, f"corners[{i}]: corner {n} is numbered twice")
        else:
            numbers.add(n)
        if not _point(c.get("apex")):
            _fail(problems, f"corners[{i}]: apex is not a position")
        for field in ("entry", "exit"):
            if c.get(field) is not None and not _point(c[field]):
                _fail(problems, f"corners[{i}]: {field} is neither a position "
                                "nor null")
        if c.get("direction") is not None and c["direction"] not in DIRECTIONS:
            _fail(problems, f"corners[{i}]: direction is {c['direction']!r} — "
                            f"{', '.join(DIRECTIONS)} or null")
        for field in ("name", "note"):
            if not isinstance(c.get(field, ""), str):
                _fail(problems, f"corners[{i}]: {field} is not text")


def _check_sections(sections: Any, problems: list[str]) -> None:
    # Thinner than the rest on purpose: no bundle here carries a section yet,
    # and inventing constraints for records nobody has written would reject
    # the first real one. What canonical form needs is checked; no more.
    if not isinstance(sections, list):
        _fail(problems, "sections is not an array")
        return
    for i, s in enumerate(sections):
        if not isinstance(s, dict):
            _fail(problems, f"sections[{i}] is not an object")
            continue
        if not _is_int(s.get("n")) or s["n"] < 1:
            _fail(problems, f"sections[{i}]: n is {s.get('n')!r}, not a "
                            "section number")
        if not isinstance(s.get("name", ""), str):
            _fail(problems, f"sections[{i}]: name is not text")


def _check_sectors(sectors: Any, problems: list[str]) -> None:
    # A boundary is a place on the road, like a corner's apex: that is the
    # one thing a record has to have.
    if not isinstance(sectors, list):
        _fail(problems, "sectors is not an array")
        return
    if len(sectors) > MAX_SECTORS:
        _fail(problems, f"sectors: {len(sectors)} boundaries exceeds the "
                        f"{MAX_SECTORS} cap")
    for i, s in enumerate(sectors):
        if not isinstance(s, dict):
            _fail(problems, f"sectors[{i}] is not an object")
            continue
        if not _is_int(s.get("n")) or s["n"] < 1:
            _fail(problems, f"sectors[{i}]: n is {s.get('n')!r}, not a "
                            "sector number")
        if not isinstance(s.get("name", ""), str):
            _fail(problems, f"sectors[{i}]: name is not text")
        if not _point(s.get("end")):
            _fail(problems, f"sectors[{i}]: end is not a position")


def validate_document(doc: Any) -> dict[str, Any]:
    """Return the document if it is a well-formed v4 bundle, else raise.

    Raises `ValueError` naming what is wrong, in the terms a contributor can
    act on. Structural failures raise on their own: there is nothing useful
    to say about the records of a file that is not a bundle at all.
    """
    if not isinstance(doc, dict):
        raise ValueError(f"not a bundle document (found {type(doc).__name__})")
    if doc.get("format") != BUNDLE_FORMAT:
        raise ValueError(f"format is {doc.get('format')!r}, "
                         f"not {BUNDLE_FORMAT!r}")

    version = doc.get("version")
    if not _is_int(version):
        raise ValueError(f"version is {version!r}, not a format version")
    if version > BUNDLE_VERSION:
        raise ValueError(f"is format v{version}; this repository stores "
                         f"v{BUNDLE_VERSION} and will not guess at fields it "
                         "does not know")
    if version < 4:
        # No upgrade path here on purpose. v1-v3 count votes per run with no
        # source id, and inventing the id those counts belong to is a merge
        # decision, not a format one. The app makes it on import (it attributes
        # a pre-v4 file to a stable synthetic source), so the remedy is to
        # round-trip the file through a datalogger and export it again.
        raise ValueError(f"is format v{version}; this repository stores "
                         f"v{BUNDLE_VERSION}. v{version} has no source id on "
                         "its votes — import it into a datalogger (which "
                         "upgrades it) and export it again")

    problems: list[str] = []
    meta = doc.get("meta")
    _check_meta(meta, problems)
    sources = meta.get("source_runs") if isinstance(meta, dict) else None
    _check_edges(doc.get("edges"),
                 sources if isinstance(sources, dict) and sources else None,
                 problems)
    _check_finish(doc.get("finish_crossings", []), problems)
    _check_corners(doc.get("corners", []), problems)
    _check_sections(doc.get("sections", []), problems)
    _check_sectors(doc.get("sectors", []), problems)

    if problems:
        shown = problems[:MAX_REPORTED]
        if len(problems) > MAX_REPORTED:
            shown.append("... and more")
        raise ValueError("; ".join(shown))
    # v4 -> v5 moved the stamp and nothing else: a v4 document's records are
    # v5 records as they stand, so accepting one costs no upgrade logic and
    # refusing one would turn away every export from a datalogger before 0.7.
    doc["version"] = BUNDLE_VERSION
    return doc
