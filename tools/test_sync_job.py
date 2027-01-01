"""Tests for the merge job.

Three layers, tested three ways. The corroboration policy and the gate are
arithmetic and are tested as arithmetic, case for case against the sync
service's reference implementation (`src/domain/policy.ts` there), because a
quorum off by one is a wall somebody drew alone published as fact. Layout
identification is tested against every survey this repository actually holds:
each must be recognised as the configuration its contributor confirmed, and
each must be told from its reverse twin — against signatures built from the
tree as it stands, not the committed copy, which lags main for a moment after
every merge. And the whole run is exercised against a temporary copy of the
repository with a bare git remote, a fake service that records what it was
told, and a fake forge — so the branch, the commit, the pull request, the
statuses and the publication are all asserted on rather than trusted. Where a
test is about what a merge leaves on main, the fake forge's merge is a real
one: the branch squashed onto the remote's main from a clone of its own.

The end-to-end tests need the datalogger's compiler. They skip without it;
`.github/workflows/sync.yml` installs it and runs them before every run. To
run them from a checkout of the datalogger instead:

    GT7_DATALOGGER_BACKEND=/path/to/gt7-datalogger/backend python tools/test_sync_job.py

One more layer runs only when pointed at a live service — a local
`wrangler dev` of the sync service, seeded — and checks that every request
the job makes is one the real handlers accept:

    GT7_SYNC_TEST_URL=http://localhost:8787 GT7_SYNC_SERVICE_KEY=… python tools/test_sync_job.py
"""

from __future__ import annotations

import copy
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

backend = os.environ.get("GT7_DATALOGGER_BACKEND")
if backend:
    sys.path.insert(0, backend)
try:
    from app.processing import track_compile  # noqa: F401

    HAVE_COMPILER = True
except ImportError:
    HAVE_COMPILER = False

import build_signatures  # noqa: E402
import bundle_format  # noqa: E402
import corrections  # noqa: E402
import sync_job  # noqa: E402
from sync_job import (  # noqa: E402
    Context,
    Git,
    Repository,
    ServiceError,
    corroborate,
    crossing_spread,
    evaluate_gate,
    identify_layout,
    kind_changes,
    new_metres,
    policy_kinds,
    runs_elsewhere,
    thinned,
    candidate_document,
    publishable_copy,
    run,
    with_authored,
)

# ── fixtures ────────────────────────────────────────────────────────────────

ALICE, BOB, CAROL = "usr_alice", "usr_bob", "usr_carol"
ACCOUNTS = {"aaaa11": ALICE, "aaaa22": ALICE, "bbbb11": BOB, "cccc11": CAROL}

# A frozen copy of Deep Forest Raceway, not the live map in tracks/. The tests
# below count its contributors and read its corners, and the live map changes
# every time somebody's survey of it merges: on 2026-12-04 #167 added a
# contributor and its corners, two expectations here broke, and the nightly
# job stopped at this suite for four nights with surveys pending. This is the
# map as it stood at 75aa64d, which the expectations were written against.
# seed_tree() still puts it at tracks/deep-forest-raceway.json in the test
# repository, so the job under test sees the same path it always did.
SURVEY = ROOT / "tools" / "fixtures" / "deep-forest-raceway.json"
DEEP_FOREST = "0457d4"
DEEP_FOREST_REVERSE = "f3e708"
WATKINS_GLEN = ROOT / "tracks" / "watkins-glen-long-course.json"
WATKINS_GLEN_LONG = "60d74b"


def load_survey(path: Path = SURVEY) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


CORNERS = [
    {"n": 1, "name": "Tunnel Hairpin", "direction": "L", "apex": {"x": 12.5, "z": -40.0},
     "entry": None, "exit": None, "note": ""},
    {"n": 2, "name": "", "direction": None, "apex": {"x": 80.0, "z": 5.5},
     "entry": None, "exit": None, "note": ""},
]
SECTIONS = [{"n": 1, "name": "Back Straight", "start": {"x": 0.0, "z": 0.0}, "end": {"x": 300.0, "z": 0.0}}]
SECTORS = [{"n": 1, "name": "", "end": {"x": 150.0, "z": 0.0}},
           {"n": 2, "name": "", "end": {"x": 250.0, "z": 0.0}}]


def gate_side(pct: float = 100.0, closed: bool = True, gaps: int = 0) -> dict[str, Any]:
    return {"pct": pct, "closed": closed, "gaps": gaps}


def gate_input(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "published": False,
        "crossings": [{"x": 0, "z": 0}, {"x": 1, "z": 0}, {"x": 2, "z": 0}],
        "contributor_official_id": "ring-gp",
        "signature_official_id": "ring-gp",
        "coverage": {"left": gate_side(), "right": gate_side()},
    }
    base.update(overrides)
    return base


SETTINGS = {"min_finish_crossings": 3, "crossing_spread_m": 5, "require_full_coverage": True}


def declining_gate() -> Any:
    """The job with a gate that fails one ordinary criterion: the pull request
    is opened and a person is asked, which is the case these tests are about."""
    real = sync_job.evaluate_gate

    def declining(inp: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
        gate = real(inp, settings)
        gate["failed"], gate["pass"] = ["finish_line_held"], False
        return gate

    return mock.patch.object(sync_job, "evaluate_gate", declining)


def edge(x: float, z: float, side: str, votes: dict[str, dict[str, list[int]]]) -> dict[str, Any]:
    return {"x": x, "z": z, "y": None, "hx": 1.0, "hz": 0.0, "side": side,
            "kind": sync_job.resolve_kind(votes), "votes": votes, "run": 1, "tw": None}


def document(edges: list[dict[str, Any]], sources: dict[str, int]) -> dict[str, Any]:
    return {
        "format": "gt7-datalogger-track-bundle", "version": 5,
        "meta": {"track": "Ring GP", "runs": sum(sources.values()), "source_runs": sources,
                 "updated_at": "2026-09-01T00:00:00+00:00",
                 "official": {"track": "Ring", "layout": "GP", "official_id": "ring-gp",
                              "official_name": "Ring GP", "turns": 3, "length_m": 1000.0, "reverse": False}},
        "edges": edges, "finish_crossings": [], "corners": [], "sections": [],
    }


# ── the corroboration policy ────────────────────────────────────────────────


class CorroborationTests(unittest.TestCase):
    def test_inferred_tier_decides_from_a_single_account(self) -> None:
        result = corroborate({"auto": {"aaaa11": [4, 7]}}, ACCOUNTS, 2)
        self.assertEqual((result["kind"], result["tier"], result["pending"]), ("auto", "inferred", []))

    def test_manual_kind_below_quorum_is_held_as_pending_evidence(self) -> None:
        result = corroborate({"wall": {"aaaa11": [3, 7]}, "straddle": {"bbbb11": [2, 4]}}, ACCOUNTS, 2)
        self.assertEqual(result["kind"], "straddle")
        self.assertEqual(result["pending"], ["wall"])
        self.assertEqual(result["corroborated"], [])
        self.assertEqual(result["evidence"][0]["contributors"], 1)

    def test_manual_kind_decides_once_a_second_account_votes_it(self) -> None:
        result = corroborate({"wall": {"aaaa11": [3, 7], "bbbb11": [1, 2]}, "straddle": {"cccc11": [9, 9]}},
                             ACCOUNTS, 2)
        self.assertEqual((result["kind"], result["tier"]), ("wall", "manual"))
        self.assertEqual(result["evidence"][0]["accounts"], [ALICE, BOB])

    def test_counts_accounts_not_installations(self) -> None:
        result = corroborate({"wall": {"aaaa11": [3, 7], "aaaa22": [2, 5]}, "auto": {"bbbb11": [1, 1]}}, ACCOUNTS, 2)
        self.assertEqual(result["kind"], "auto")
        self.assertFalse(result["evidence"][0]["quorum"])

    def test_satisfied_at_exactly_the_quorum(self) -> None:
        three = {"runoff": {"aaaa11": [1, 1], "bbbb11": [1, 1], "cccc11": [1, 1]}, "auto": {"aaaa11": [5, 5]}}
        self.assertEqual(corroborate(three, ACCOUNTS, 3)["kind"], "runoff")
        self.assertEqual(corroborate(three, ACCOUNTS, 4)["kind"], "auto")

    def test_every_drawn_source_is_one_contributor_and_never_a_quorum_alone(self) -> None:
        result = corroborate({"edge": {"drawn-one": [1, 1], "drawn-two": [1, 1], "aaaa11": [1, 1]},
                              "auto": {"bbbb11": [3, 3]}}, ACCOUNTS, 3)
        self.assertEqual(result["evidence"][0]["contributors"], 2)
        alone = corroborate({"edge": {"drawn-one": [1, 1], "drawn-two": [1, 1]}, "auto": {"bbbb11": [3, 3]}},
                            ACCOUNTS, 1)
        self.assertEqual(alone["kind"], "auto")

    def test_a_source_bound_to_no_account_is_evidence_not_a_voice(self) -> None:
        result = corroborate({"wall": {"aaaa11": [1, 1], "zzzz99": [1, 1]}, "auto": {"bbbb11": [1, 1]}},
                             ACCOUNTS, 2)
        self.assertEqual(result["kind"], "auto")
        self.assertEqual(result["evidence"][0]["unmapped"], ["zzzz99"])


class PolicyOnDocumentsTests(unittest.TestCase):
    def test_policy_kinds_reports_pending_conflicts_and_decisions(self) -> None:
        doc = document([
            edge(0, 0, "L", {"wall": {"aaaa11": [1, 1]}, "auto": {"bbbb11": [1, 1]}}),
            edge(1, 0, "L", {"wall": {"aaaa11": [1, 1], "bbbb11": [1, 1]},
                             "runoff": {"cccc11": [1, 1], "aaaa22": [1, 1]}}),
            edge(2, 0, "L", {"edge": {"aaaa11": [1, 1]}}),
        ], {"aaaa11": 1, "aaaa22": 1, "bbbb11": 1, "cccc11": 1})
        report = policy_kinds(doc, ACCOUNTS, 2, {(2, 0, "L"): "runoff"})
        self.assertEqual(report["kinds"][(0, 0, "L")], "auto")
        self.assertEqual(report["pending"], [(0, 0, "L"), (2, 0, "L")])
        self.assertEqual([c["kinds"] for c in report["conflicts"]], [["wall", "runoff"]])
        self.assertEqual(report["decided"], [(2, 0, "L")])
        self.assertEqual(report["kinds"][(2, 0, "L")], "runoff")

    def test_publishable_copy_never_touches_the_stored_document(self) -> None:
        doc = document([edge(0, 0, "L", {"wall": {"aaaa11": [1, 1]}, "auto": {"bbbb11": [1, 1]}})],
                       {"aaaa11": 1, "bbbb11": 1})
        kinds = policy_kinds(doc, ACCOUNTS, 2)["kinds"]
        drawn = publishable_copy(doc, kinds)
        self.assertEqual(drawn["edges"][0]["kind"], "auto")
        self.assertEqual(doc["edges"][0]["kind"], "wall")

    def test_kind_changes_are_corroborated_only_when_the_policy_agrees(self) -> None:
        before = document([edge(0, 0, "L", {"auto": {"bbbb11": [1, 1]}}),
                           edge(1, 0, "L", {"auto": {"bbbb11": [1, 1]}})], {"bbbb11": 1})
        after = document([edge(0, 0, "L", {"auto": {"bbbb11": [1, 1]}, "wall": {"aaaa11": [1, 1]}}),
                          edge(1, 0, "L", {"auto": {"bbbb11": [1, 1]}, "wall": {"aaaa11": [1, 1], "cccc11": [1, 1]}}),
                          edge(2, 0, "L", {"auto": {"aaaa11": [1, 1]}})],
                         {"aaaa11": 1, "bbbb11": 1, "cccc11": 1})
        changes = kind_changes(before, after, ACCOUNTS, 2)
        by_x = {c["x"]: c for c in changes}
        self.assertEqual(set(by_x), {0, 1})
        self.assertFalse(by_x[0]["corroborated"])
        self.assertTrue(by_x[1]["corroborated"])
        self.assertEqual(new_metres(before, after), 1)
        self.assertEqual(kind_changes(None, after, ACCOUNTS, 2), [])


# ── the gate ────────────────────────────────────────────────────────────────


class SmoothingSwitchTests(unittest.TestCase):
    """`compile.smooth_borders`, as the service serves it and as the job reads it."""

    def test_the_administrators_answer_is_read_from_the_policy(self) -> None:
        self.assertIs(sync_job.smooth_borders({"compile": {"smooth_borders": False}}), False)
        self.assertIs(sync_job.smooth_borders({"compile": {"smooth_borders": True}}), True)

    def test_a_service_from_before_the_switch_said_nothing(self) -> None:
        # None, not True: the compiler's default applies, and the job does not
        # put words in the administrator's mouth.
        self.assertIsNone(sync_job.smooth_borders({"policy": {"manual_quorum": 2}}))
        self.assertIsNone(sync_job.smooth_borders({"compile": None}))

    def test_only_a_boolean_is_an_answer(self) -> None:
        # "off" is truthy. A job that took it for yes would go on smoothing a
        # map whose owner had said not to.
        for value in ("off", "false", 0, 1, None, []):
            self.assertIsNone(sync_job.smooth_borders({"compile": {"smooth_borders": value}}), value)

    @unittest.skipUnless(HAVE_COMPILER, "needs the datalogger's compiler (app.processing.track_compile)")
    def test_the_compiler_is_told_and_the_document_says_what_it_got(self) -> None:
        if not sync_job.compiler_takes_smooth():
            self.skipTest("the installed compiler is from before it could smooth")
        doc = load_survey()
        off = sync_job.compile_geometry(doc, False)
        on = sync_job.compile_geometry(doc, True)
        self.assertIsNone(off["smoothing"])
        self.assertEqual(on["smoothing"]["method"], "taubin")
        # Off is the evidence as recorded: every drawn vertex is a record.
        recorded = {(round(e["x"], 2), round(e["z"], 2)) for e in doc["edges"]}
        drawn = [(v[0], v[1]) for side in ("L", "R") for run in off["borders"][side] for v in run]
        self.assertTrue(drawn and all(v in recorded for v in drawn))
        # On moves them, a little, and never invents or loses a gap.
        self.assertNotEqual(on["borders"], off["borders"])
        self.assertEqual(on["gaps"], off["gaps"])

    def test_an_older_compiler_is_called_as_it_always_was(self) -> None:
        calls: list[tuple[Any, ...]] = []

        class Old:
            @staticmethod
            def compile_bundle(doc: dict[str, Any]) -> dict[str, Any]:
                calls.append((doc,))
                return {"format": "gt7-datalogger-track-compiled"}

        original = sync_job._compiler
        sync_job._compiler = lambda: Old
        try:
            self.assertFalse(sync_job.compiler_takes_smooth())
            # Not a TypeError for a keyword it never had.
            self.assertEqual(sync_job.compile_geometry({"edges": []}, False)["format"],
                             "gt7-datalogger-track-compiled")
        finally:
            sync_job._compiler = original
        self.assertEqual(len(calls), 1)


class AuthoredWorkTests(unittest.TestCase):
    def test_corners_and_sections_ride_along_with_the_geometry(self) -> None:
        compiled = {"format": "gt7-datalogger-track-compiled", "borders": {"L": [], "R": []}}
        out = with_authored(compiled, {"corners": CORNERS, "sections": SECTIONS,
                                       "sectors": SECTORS})
        self.assertEqual(out["corners"], CORNERS)
        self.assertEqual(out["sections"], SECTIONS)
        self.assertEqual(out["sectors"], SECTORS)
        self.assertEqual(out["borders"], compiled["borders"])

    def test_the_geometry_the_gate_measured_is_left_as_it_was(self) -> None:
        compiled = {"borders": {"L": [], "R": []}}
        doc = {"corners": copy.deepcopy(CORNERS), "sections": []}
        out = with_authored(compiled, doc)
        self.assertNotIn("corners", compiled)
        out["corners"][0]["name"] = "changed"
        self.assertEqual(doc["corners"][0]["name"], "Tunnel Hairpin")

    def test_a_candidate_also_carries_the_crossings_the_gate_measured(self) -> None:
        crossings = [{"x": 0.0, "z": 1.0, "hx": 1.0, "hz": 0.0, "lap": 2.0}]
        doc = {"corners": CORNERS, "sections": SECTIONS, "finish_crossings": crossings}
        out = candidate_document({"borders": {"L": [], "R": []}}, doc)
        self.assertEqual(out["finish_crossings"], crossings)
        self.assertEqual(out["corners"], CORNERS)
        out["finish_crossings"][0]["x"] = 9.0
        self.assertEqual(doc["finish_crossings"][0]["x"], 0.0)
        self.assertEqual(candidate_document({"borders": {}}, {})["finish_crossings"], [])

    def test_a_circuit_nobody_has_marked_publishes_empty_lists(self) -> None:
        # A bundle from before sector boundaries existed has no key at all;
        # it publishes an empty list like the others.
        out = with_authored({"borders": {}}, {})
        self.assertEqual((out["corners"], out["sections"], out["sectors"]), ([], [], []))


class GateTests(unittest.TestCase):
    def test_spread_is_a_diameter(self) -> None:
        self.assertEqual(crossing_spread([]), 0.0)
        self.assertEqual(crossing_spread([{"x": 0, "z": 0}, {"x": 4, "z": 0}, {"x": 8, "z": 0}]), 8.0)
        self.assertIsNone(crossing_spread([{"x": 0, "z": 0}, {"x": "no", "z": 0}]))

    def test_first_publication_passes_when_everything_holds(self) -> None:
        result = evaluate_gate(gate_input(), SETTINGS)
        self.assertTrue(result["pass"])
        self.assertEqual(result["mode"], "first_publication")
        self.assertEqual([c["id"] for c in result["criteria"]],
                         ["finish_crossings", "crossing_spread", "layout_agreement", "perimeter_complete"])

    def test_each_first_publication_criterion_fails_on_its_own(self) -> None:
        self.assertEqual(evaluate_gate(gate_input(crossings=[{"x": 0, "z": 0}]), SETTINGS)["failed"], ["finish_crossings"])
        wide = [{"x": 0, "z": 0}, {"x": 3, "z": 0}, {"x": 6, "z": 0}]
        self.assertEqual(evaluate_gate(gate_input(crossings=wide), SETTINGS)["failed"], ["crossing_spread"])
        self.assertEqual(evaluate_gate(gate_input(signature_official_id="ring-gp-reverse"), SETTINGS)["failed"],
                         ["layout_agreement"])
        gappy = gate_input(coverage={"left": gate_side(96.6, False, 2), "right": gate_side()})
        result = evaluate_gate(gappy, SETTINGS)
        self.assertEqual(result["failed"], ["perimeter_complete"])
        self.assertIn("96.6%, open, 2 gaps", result["criteria"][3]["value"])
        self.assertTrue(evaluate_gate(gappy, {**SETTINGS, "require_full_coverage": False})["pass"])

    def test_a_layout_a_person_accepted_passes_with_their_name_on_it(self) -> None:
        result = evaluate_gate(gate_input(signature_official_id="other", layout_accepted_at="2026-09-18T00:00:00Z"), SETTINGS)
        self.assertTrue(result["pass"])
        self.assertIn("accepted by the administrator", result["criteria"][2]["value"])

    def test_an_update_must_hold_coverage_and_corroborate_kind_changes(self) -> None:
        held = gate_input(published=True, previous_coverage={"left": gate_side(90), "right": gate_side(80)},
                          coverage={"left": gate_side(95), "right": gate_side(80)}, kind_changes=[])
        result = evaluate_gate(held, SETTINGS)
        self.assertTrue(result["pass"])
        self.assertEqual(result["mode"], "update")
        self.assertEqual([c["id"] for c in result["criteria"]][-2:], ["coverage_held", "kind_changes"])

        lost = evaluate_gate({**held, "coverage": {"left": gate_side(89), "right": gate_side(80)}}, SETTINGS)
        self.assertEqual(lost["failed"], ["coverage_held"])
        unknown = evaluate_gate({**held, "previous_coverage": None}, SETTINGS)
        self.assertEqual(unknown["failed"], ["coverage_held"])

        # A loss a person accepted passes with their decision written on it;
        # the same acceptance says nothing on a merge that holds coverage.
        accepted = evaluate_gate({**held, "coverage": {"left": gate_side(89), "right": gate_side(80)},
                                  "coverage_accepted_at": "2026-10-14T01:39:12Z"}, SETTINGS)
        self.assertTrue(accepted["pass"])
        self.assertIn("accepted by the administrator on 2026-10-14T01:39:12Z", accepted["criteria"][-2]["value"])
        quiet = evaluate_gate({**held, "coverage_accepted_at": "2026-10-14T01:39:12Z"}, SETTINGS)
        self.assertNotIn("accepted", quiet["criteria"][-2]["value"])

        # Reported, never a reason to hold: the published map leaves an
        # uncorroborated manual kind out on its own.
        changed = evaluate_gate({**held, "kind_changes": [
            {"side": "L", "x": 12.34, "z": -5.0, "from": "auto", "to": "wall", "corroborated": False},
            {"side": "R", "x": 1.0, "z": 1.0, "from": "auto", "to": "straddle", "corroborated": True},
        ]}, SETTINGS)
        self.assertTrue(changed["pass"], changed["failed"])
        self.assertIn("1 of 2 not corroborated, so not drawn on the published map "
                      "(first at (12.3, -5.0) side L: auto → wall)",
                      changed["criteria"][-1]["value"])

    def test_an_update_keeps_the_published_finish_line_rather_than_proving_it_again(self) -> None:
        line = [0.0, -7.0, 0.0, 7.0]
        update = gate_input(published=True, previous_coverage={"left": gate_side(), "right": gate_side()},
                            kind_changes=[], crossings=[{"x": 0, "z": 0}],
                            previous_finish=line, finish=[1.0, -7.0, 1.0, 7.0])
        result = evaluate_gate(update, SETTINGS)
        self.assertTrue(result["pass"], result["failed"])
        ids = [c["id"] for c in result["criteria"]]
        self.assertEqual(ids[:3], ["finish_crossings", "crossing_spread", "finish_line_held"])
        self.assertIn("not required", result["criteria"][0]["value"])
        self.assertEqual(result["criteria"][2]["value"], "moves 1 m")

        # A survey that drags the published line further than the spread allows
        # is held, and so is one that leaves no line at all.
        dragged = evaluate_gate({**update, "finish": [9.0, -7.0, 9.0, 7.0]}, SETTINGS)
        self.assertEqual(dragged["failed"], ["finish_line_held"])
        gone = evaluate_gate({**update, "finish": None}, SETTINGS)
        self.assertEqual(gone["failed"], ["finish_line_held"])

        # Without a published line the crossings still have to place one, as
        # they do for a first publication.
        first_line = evaluate_gate({**update, "previous_finish": None}, SETTINGS)
        self.assertEqual(first_line["failed"], ["finish_crossings"])
        self.assertNotIn("finish_line_held", [c["id"] for c in first_line["criteria"]])
        unpublished = evaluate_gate(gate_input(crossings=[{"x": 0, "z": 0}], previous_finish=line), SETTINGS)
        self.assertEqual(unpublished["failed"], ["finish_crossings"])


class CoverageAcceptanceTests(unittest.TestCase):
    DECISIONS = [
        {"issue_id": "iss_1", "official_id": "e6817f", "upload_id": "upl_1",
         "uploads": ["upl_1", "upl_2"], "sides": ["right"], "decided_at": "2026-10-02T04:22:27Z"},
        {"issue_id": "iss_2", "official_id": "e6817f", "upload_id": "upl_1",
         "uploads": ["upl_1", "upl_2"], "sides": ["right"], "decided_at": "2026-10-14T01:39:12Z"},
    ]

    def test_the_newest_acceptance_covering_the_merge_is_named(self) -> None:
        self.assertEqual(sync_job.coverage_acceptance(self.DECISIONS, ["upl_1", "upl_2"]), "2026-10-14T01:39:12Z")
        # Fewer of the same uploads — one rejected since — is still the same loss.
        self.assertEqual(sync_job.coverage_acceptance(self.DECISIONS, ["upl_2"]), "2026-10-14T01:39:12Z")

    def test_a_survey_that_arrived_since_is_a_new_question(self) -> None:
        self.assertEqual(sync_job.coverage_acceptance(self.DECISIONS, ["upl_1", "upl_3"]), "")
        self.assertEqual(sync_job.coverage_acceptance([], ["upl_1"]), "")
        self.assertEqual(sync_job.coverage_acceptance(self.DECISIONS, []), "")

    def test_an_acceptance_that_names_only_its_upload_counts_for_it(self) -> None:
        bare = [{"issue_id": "iss_3", "official_id": "x", "upload_id": "upl_9", "uploads": [],
                 "decided_at": "2026-10-01T00:00:00Z"}]
        self.assertEqual(sync_job.coverage_acceptance(bare, ["upl_9"]), "2026-10-01T00:00:00Z")
        self.assertEqual(sync_job.coverage_acceptance(bare, ["upl_9", "upl_8"]), "")


    LEVELLED = [{"issue_id": "iss_4", "official_id": "5ba087", "upload_id": "upl_1",
                 "uploads": ["upl_1", "upl_2"], "sides": ["right"],
                 "levels": {"right": {"before_pct": 99.4, "after_pct": 97.0}},
                 "decided_at": "2026-12-20T09:00:00Z"}]

    def coverage(self, left: float, right: float) -> dict[str, Any]:
        return {"left": gate_side(left), "right": gate_side(right)}

    def test_a_later_survey_that_loses_no_more_than_was_accepted_needs_no_new_answer(self) -> None:
        # The logger sent the survey again: upl_3 was never in the question.
        before, after = self.coverage(100, 99.4), self.coverage(100, 97.2)
        self.assertEqual(sync_job.coverage_acceptance(self.LEVELLED, ["upl_1", "upl_3"], before, after),
                         "2026-12-20T09:00:00Z")
        # Exactly the accepted figure, as the service rounds it, is the same loss.
        self.assertEqual(sync_job.coverage_acceptance(self.LEVELLED, ["upl_3"], before, self.coverage(100, 96.96)),
                         "2026-12-20T09:00:00Z")

    def test_a_bigger_loss_or_a_changed_map_is_asked_about_again(self) -> None:
        before = self.coverage(100, 99.4)
        self.assertEqual(sync_job.coverage_acceptance(self.LEVELLED, ["upl_3"], before, self.coverage(100, 96.5)), "")
        # The other side going down was never accepted.
        self.assertEqual(sync_job.coverage_acceptance(self.LEVELLED, ["upl_3"], before, self.coverage(99, 98)), "")
        # The published map has moved since: a different starting point.
        self.assertEqual(sync_job.coverage_acceptance(self.LEVELLED, ["upl_3"], self.coverage(100, 100),
                                                      self.coverage(100, 98)), "")

    def test_an_acceptance_without_levels_still_only_covers_its_uploads(self) -> None:
        before, after = self.coverage(100, 99.4), self.coverage(100, 99.0)
        self.assertEqual(sync_job.coverage_acceptance(self.DECISIONS, ["upl_1", "upl_3"], before, after), "")
        self.assertEqual(sync_job.coverage_acceptance(self.DECISIONS, ["upl_1"], before, after), "2026-10-14T01:39:12Z")
        # No figures given, as for a merge approval: the list is all there is.
        self.assertEqual(sync_job.coverage_acceptance(self.LEVELLED, ["upl_3"]), "")


# ── which layout a survey is of ─────────────────────────────────────────────


# A survey with fewer border records than this fraction of its lap's length in
# metres is too partial for its bounding box to mean anything, and is not asked
# to be recognised.
#
# 2026-11-05: `dragon-trail-gardens-reverse.json` arrived as 134 records of a
# 4,352 m lap — 0.03 records per metre, where every other bundle here has at
# least 0.97. So sparse a survey has a box 20.0 % narrower than its forward
# twin's signature row, against a tolerance of 20 %. It missed its own circuit
# by a hair, fitted the box of Autodrome Lago Maggiore - West End instead, and
# was read as that circuit's reverse. The job did what it is for: it held the
# upload with a `layout_mismatch` issue, the administrator answered "file it as
# claimed" at 20:34:07Z, the gate passed "Layout agreement" on that acceptance,
# and the job merged it as #117 at 20:38:19Z. The test below knew nothing of
# accepted layouts — nothing in the repository records one — so it failed on
# main from that minute; and sync.yml runs this file before the job, so the
# next run would have stopped before it did anything.
#
# Half a record per metre is far from both of those figures, so the rule lets
# off a fragment and nothing that could be called a survey of the circuit.
PARTIAL_SURVEY_RECORDS_PER_METRE = 0.5


def too_partial_to_place(doc: dict[str, Any]) -> bool:
    """Whether a survey is too sparse for its box to say which circuit it is.

    A bundle that does not say how long its lap is is never let off: the rule
    excuses a survey it can measure, not one it cannot.
    """
    official = (doc.get("meta") or {}).get("official") or {}
    return len(doc.get("edges", [])) < PARTIAL_SURVEY_RECORDS_PER_METRE * float(official.get("length_m") or 0)


class IdentificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        # Built here, from the tree, exactly as the file would be written —
        # and not read from the committed copy. That copy is rebuilt on main
        # after every merge and is a few seconds behind it in between; the
        # question these tests ask is about the bundles, and should not turn
        # on which side of that moment the checkout was taken.
        try:
            built = build_signatures.build()
        except SystemExit as exc:  # the builder's way of refusing; a failure, not an exit
            raise AssertionError(f"signatures.json cannot be built from this tree:\n{exc}") from None
        cls.signatures = json.loads(build_signatures.dumps(built))

    def test_every_survey_in_the_repository_is_recognised_as_its_confirmed_layout(self) -> None:
        asked: list[str] = []
        let_off: list[str] = []
        for path in sorted((ROOT / "tracks").glob("*.json")):
            doc = load_survey(path)
            if too_partial_to_place(doc):
                let_off.append(path.name)
                continue
            asked.append(path.name)
            claimed = doc["meta"]["official"]["official_id"]
            with self.subTest(path.name):
                layout = identify_layout(doc, None, self.signatures)
                self.assertIs(layout["agrees"], True, layout)
                self.assertEqual(layout["signature_official_id"], claimed)

        # The exemption is the rule's and nothing wider. Every survey let off
        # is one the rule names, counted here from the file and not through
        # the helper; a complete survey is never among them, so one that stops
        # being recognised still fails above, by name; and the survey every
        # other test here leans on is asked like the rest.
        for path in sorted((ROOT / "tracks").glob("*.json")):
            doc = load_survey(path)
            records, lap_m = len(doc["edges"]), float(doc["meta"]["official"].get("length_m") or 0)
            with self.subTest(path.name, records=records, lap_m=lap_m):
                self.assertEqual(path.name in let_off, records * 2 < lap_m)
        self.assertIn(SURVEY.name, asked)

    def test_only_a_survey_too_sparse_to_have_a_box_is_let_off(self) -> None:
        # The rule on its own, so that it cannot drift into letting off
        # whatever fails: just under half a record a metre is partial, half
        # is not, and a lap of unknown length is never an excuse.
        def survey(records: int, length_m: Any) -> dict[str, Any]:
            return {"meta": {"official": {"length_m": length_m}}, "edges": [{}] * records}

        self.assertTrue(too_partial_to_place(survey(134, 4352)))
        self.assertTrue(too_partial_to_place(survey(2175, 4352)))
        self.assertFalse(too_partial_to_place(survey(2176, 4352)))
        self.assertFalse(too_partial_to_place(survey(4962, 5113.0)))
        for unknown in (None, 0, 0.0):
            self.assertFalse(too_partial_to_place(survey(1, unknown)))
        self.assertFalse(too_partial_to_place({"meta": {}, "edges": []}))

    def test_a_survey_claimed_as_its_reverse_twin_is_caught(self) -> None:
        doc = load_survey()
        doc["meta"]["official"]["official_id"] = DEEP_FOREST_REVERSE
        layout = identify_layout(doc, None, self.signatures)
        self.assertIs(layout["agrees"], False)
        self.assertEqual(layout["signature_official_id"], DEEP_FOREST)
        self.assertGreater(layout["heading_agree"], layout["heading_disagree"])
        self.assertTrue(layout["signature_line"])

    def test_a_venue_no_signature_describes_is_neither_agreed_nor_disputed(self) -> None:
        doc = load_survey()
        for e in doc["edges"]:
            e["x"] += 50_000
        layout = identify_layout(doc, None, self.signatures)
        self.assertIsNone(layout["agrees"])
        self.assertEqual(layout["signature_official_id"], "")

    # Production, 2026-11-12. One logger sent Blue Moon Bay Speedway with three
    # runs of Watkins Glen inside it. The box of the two together is as wide as
    # the oval and as tall as the Glen, which fits Sardegna and Mount Panorama
    # and neither circuit driven; the administrator was shown the first 200
    # points of one of those, an open squiggle, beside a correct oval.

    def mixed_survey(self) -> dict[str, Any]:
        own = survey_subset(load_survey(), "feedbeef")
        return with_runs_from(own, load_survey(WATKINS_GLEN)["edges"], "feedbeef")

    def test_a_survey_with_another_circuits_run_in_it_is_read_as_neither(self) -> None:
        # What went wrong, kept as a fact about the whole-file reading: it is
        # why the runs are separated before anything is asked of the box.
        layout = identify_layout(self.mixed_survey(), None, self.signatures)
        self.assertIsNot(layout["agrees"], True)
        self.assertNotIn(layout["signature_official_id"], (DEEP_FOREST, WATKINS_GLEN_LONG))

    def test_the_run_driven_elsewhere_is_found_and_placed(self) -> None:
        doc = self.mixed_survey()
        doc["finish_crossings"] = list(doc["finish_crossings"]) + load_survey(WATKINS_GLEN)["finish_crossings"][:1]
        found = runs_elsewhere(doc, self.signatures)
        assert found is not None
        self.assertEqual(found["runs"], [2])
        self.assertEqual(found["edges"], sum(1 for e in doc["edges"] if e["run"] == 2))
        self.assertEqual(found["crossings"], 1)
        self.assertEqual({e["run"] for e in found["kept"]["edges"]}, {1})
        self.assertEqual(len(found["kept"]["finish_crossings"]), len(doc["finish_crossings"]) - 1)

        kept = identify_layout(found["kept"], None, self.signatures)
        self.assertIs(kept["agrees"], True)
        where = identify_layout(found["elsewhere"], None, self.signatures)
        self.assertEqual(where["signature_official_id"], WATKINS_GLEN_LONG)

    def test_no_survey_in_the_repository_has_a_run_driven_elsewhere(self) -> None:
        for path in sorted((ROOT / "tracks").glob("*.json")):
            with self.subTest(path.name):
                self.assertIsNone(runs_elsewhere(load_survey(path), self.signatures))

    def test_a_survey_that_is_all_somewhere_else_is_left_to_the_ordinary_reading(self) -> None:
        doc = load_survey(WATKINS_GLEN)
        doc["meta"]["official"]["official_id"] = DEEP_FOREST
        self.assertIsNone(runs_elsewhere(doc, self.signatures))

    def test_a_line_is_thinned_along_its_whole_length_and_never_cut_short(self) -> None:
        line = [[float(i), 0.0] for i in range(301)]
        drawn = thinned(line, 200)
        self.assertEqual(len(drawn), 200)
        self.assertEqual(drawn[0], [0.0, 0.0])
        self.assertGreater(drawn[-1][0], 298)  # the far end of the lap, not two thirds of the way round
        self.assertEqual(thinned(line[:50], 200), line[:50])


# ── the whole run, against a fake service and a real git ────────────────────


class FakeService:
    """The sync service as the job sees it, remembering everything it was told."""

    def __init__(self, uploads: list[dict[str, Any]], bundles: dict[str, dict[str, Any]],
                 policy: dict[str, Any] | None = None, sources: dict[str, str] | None = None) -> None:
        self.uploads = uploads
        self.bundles = bundles
        # 20 m rather than the spec's 5 m default: the real survey these tests
        # merge crosses its finish line at five lateral positions 12.8 m
        # apart, which the Euclidean spread the reference gate measures
        # counts against it. The threshold is the administrator's to set;
        # the tests are about the job, not about the default.
        self._policy = policy or {"policy": {"manual_quorum": 2},
                                  "gate": {"min_finish_crossings": 3, "crossing_spread_m": 20,
                                           "require_full_coverage": True, "auto_merge": False}}
        self._sources = sources or {}
        self.statuses: list[tuple[str, str, str, str]] = []
        self.issues: list[dict[str, Any]] = []
        self.merge_requests: list[dict[str, Any]] = []
        self.compiled: dict[str, dict[str, Any]] = {}
        self.candidates: dict[str, tuple[dict[str, Any], str]] = {}
        self.refuses_candidates = False
        self.published: list[tuple[str, dict[str, Any]]] = []
        self.runs: list[dict[str, Any]] = []
        self.kind: list[dict[str, Any]] = []
        self.layout: list[dict[str, Any]] = []
        self.coverage: list[dict[str, Any]] = []
        self.approvals: list[dict[str, Any]] = []
        self.waiting: list[dict[str, Any]] = []
        self.settled: list[tuple[str, str, str]] = []
        self.refuses_to_settle: set[str] = set()
        self.asked_about: list[str] = []
        self.edits: list[dict[str, Any]] = []
        self.edit_docs: dict[str, dict[str, Any]] = {}
        self.edit_reports: list[tuple[str, str, str, str]] = []

    def waiting_merge_requests(self, official_id: str = "") -> list[dict[str, Any]]:
        self.asked_about.append(official_id)
        return [dict(row) for row in self.waiting if not official_id or row["official_id"] == official_id]

    def settle_merge_request(self, merge_request_id: str, status: str, pr_state: str) -> dict[str, Any]:
        if merge_request_id in self.refuses_to_settle:
            raise ServiceError(500, "internal", "a bad minute")
        self.settled.append((merge_request_id, status, pr_state))
        self.waiting = [row for row in self.waiting if row["id"] != merge_request_id]
        return {"merge_request_id": merge_request_id, "status": status, "outcome": "updated"}

    def open_edits(self, official_id: str = "") -> list[dict[str, Any]]:
        return [dict(e) for e in self.edits
                if e.get("status", "pending") in ("pending", "pr_open")
                and (not official_id or e["official_id"] == official_id)]

    def fetch_edit(self, edit_id: str) -> dict[str, Any]:
        return copy.deepcopy(self.edit_docs[edit_id])

    def report_edit(self, edit_id: str, status: str, reason: str = "", pr_url: str = "") -> None:
        self.edit_reports.append((edit_id, status, reason, pr_url))
        for edit in self.edits:
            if edit["id"] == edit_id:
                edit["status"] = status
                edit["pr_url"] = pr_url or edit.get("pr_url", "")

    def policy(self) -> dict[str, Any]:
        return self._policy

    def pending_uploads(self, official_id: str = "") -> list[dict[str, Any]]:
        return [u for u in self.uploads if not official_id or u["official_id"] == official_id]

    def fetch_bundle(self, upload: dict[str, Any]) -> dict[str, Any]:
        if upload["id"] not in self.bundles:
            raise ServiceError(404, "not_found", "the stored document for that upload is gone")
        return copy.deepcopy(self.bundles[upload["id"]])

    def sources(self) -> dict[str, str]:
        return dict(self._sources)

    def kind_decisions(self, official_id: str) -> list[dict[str, Any]]:
        return [d for d in self.kind if d["official_id"] == official_id]

    def layout_decisions(self, official_id: str) -> list[dict[str, Any]]:
        return [d for d in self.layout if d["official_id"] == official_id]

    def coverage_decisions(self, official_id: str) -> list[dict[str, Any]]:
        return [d for d in self.coverage if d["official_id"] == official_id]

    def merge_approvals(self, official_id: str) -> list[dict[str, Any]]:
        return [d for d in self.approvals if d["official_id"] == official_id]

    def open_run(self, scope: str = "") -> str:
        self.runs.append({"id": "job_test", "open": True, "scope": scope})
        return "job_test"

    def close_run(self, run_id: str, ok: bool, counters: dict[str, int], detail: dict[str, Any]) -> None:
        self.runs.append({"id": run_id, "ok": ok, **counters, "detail": detail})

    def report_status(self, upload_id: str, status: str, reason: str = "", pr_url: str = "") -> None:
        self.statuses.append((upload_id, status, reason, pr_url))

    def report_merge_request(self, **fields: Any) -> dict[str, Any]:
        self.merge_requests.append(fields)
        return {"merge_request": fields}

    def raise_issue(self, **fields: Any) -> dict[str, Any]:
        self.issues.append(fields)
        return {"issue_id": f"iss_{len(self.issues)}", "outcome": "raised"}

    def put_compiled(self, official_id: str, compiled: dict[str, Any]) -> dict[str, Any]:
        self.compiled[official_id] = compiled
        return {"official_id": official_id, "r2_key": f"published/{official_id}.json"}

    def put_candidate(self, official_id: str, compiled: dict[str, Any], pr_url: str) -> dict[str, Any]:
        if self.refuses_candidates:
            raise ServiceError(404, "not_found", "no such route")
        self.candidates[official_id] = (compiled, pr_url)
        return {"official_id": official_id, "r2_key": f"candidates/{official_id}.json"}

    def publish(self, official_id: str, facts: dict[str, Any]) -> dict[str, Any]:
        self.published.append((official_id, facts))
        return {"track": facts}


class FakeForge:
    def __init__(self, merges: bool = True) -> None:
        self.merges = merges
        self.upserts: list[tuple[str, str, str, bool]] = []
        self.merged: list[str] = []
        self.workflows: list[str] = []
        self.already_merged: dict[str, str] = {}
        self.open: dict[str, str] = {}
        self.states: dict[str, str] = {}
        self.looked_at: list[str] = []

    def pr_state(self, pr_url: str) -> str:
        self.looked_at.append(pr_url)
        return self.states.get(pr_url, "OPEN")

    def open_pr_url(self, branch: str) -> str:
        return self.open.get(branch, "")

    def merged_pr_url(self, branch: str) -> str:
        return self.already_merged.get(branch, "")

    def upsert(self, branch: str, title: str, body: str, draft: bool) -> str:
        self.upserts.append((branch, title, body, draft))
        self.open[branch] = f"https://github.com/example/track-data/pull/{len(self.upserts)}"
        return self.open[branch]

    def merge(self, branch: str, attempts: int = 5, wait: Any = None) -> bool:
        if self.merges:
            self.merged.append(branch)
        return self.merges

    def workflow_run(self, workflow: str) -> None:
        self.workflows.append(workflow)


# ── the remote, and the people who are not the job ──────────────────────────
#
# The job's checkout is the thing under test, so nothing here goes through it.
# What the remote holds is read from the bare repository, and whatever somebody
# else does — a person pressing Merge, GitHub squashing a pull request — is
# done from a clone of their own.


def git_in(where: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=where, capture_output=True, text=True)
    if result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr.strip() or result.stdout.strip()}")
    return result.stdout.strip()


def head_of(origin: Path, ref: str = "main") -> str:
    return git_in(origin, "rev-parse", f"refs/heads/{ref}")


def carried_by(origin: Path, branch: str) -> list[str]:
    """The files a branch changes, against the main it was built on: what
    its pull request carries."""
    return git_in(origin, "diff", "--name-only", f"main...{branch}").split()


def clone_of(origin: Path, ref: str = "main") -> Path:
    """Somebody else's copy of the repository, with `ref` checked out."""
    clone = Path(tempfile.mkdtemp(prefix="clone-", dir=origin.parent))
    subprocess.run(["git", "clone", "-q", "--branch", ref, str(origin), str(clone)],
                   check=True, capture_output=True)
    git_in(clone, "config", "user.email", "person@example.invalid")
    git_in(clone, "config", "user.name", "a person")
    return clone


def derived_files_are_current(origin: Path, ref: str = "main") -> bool:
    """Whether the remote's index.json and signatures.json are the ones its
    own bundles build to: both builders' `--check`, in a clean clone."""
    clone = clone_of(origin, ref)
    return all(subprocess.run([sys.executable, str(clone / "tools" / script), "--check"], cwd=clone,
                              capture_output=True).returncode == 0
               for script in ("build_index.py", "build_signatures.py"))


def lands(origin: Path, files: dict[str, str], message: str) -> str:
    """Somebody else puts a commit on the remote's main, carrying exactly
    these files; the commit it is.

    What a person pressing Merge leaves there, now that a pull request
    carries its circuit's file and neither derived one.
    """
    clone = clone_of(origin)
    for name, text in files.items():
        path = clone / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git_in(clone, "add", "--", *files)
    git_in(clone, "commit", "-q", "-m", message)
    git_in(clone, "push", "-q", "origin", "HEAD:main")
    return git_in(clone, "rev-parse", "HEAD")


class LandingForge(FakeForge):
    """A forge whose merge is a real one.

    `FakeForge.merge` says yes and moves nothing, which is enough to test
    what the job reports and not enough to test what a merge leaves behind.
    This one squashes the branch onto the remote's main and deletes it, as
    `gh pr merge --squash --delete-branch` does, from a clone of its own:
    GitHub's side of the merge, and never the job's checkout. It can refuse a
    branch, which leaves that pull request waiting, and it notes what the
    remote's main held each time a workflow was asked for.
    """

    def __init__(self, origin: Path, refuses: tuple[str, ...] = ()) -> None:
        super().__init__(merges=True)
        self.origin = origin
        self.refuses = set(refuses)
        self.dispatched: list[dict[str, Any]] = []

    def merge(self, branch: str, attempts: int = 5, wait: Any = None) -> bool:
        if branch in self.refuses:
            return False
        number = self.open[branch].rsplit("/", 1)[-1]
        title = next(title for name, title, _, _ in reversed(self.upserts) if name == branch)
        clone = clone_of(self.origin)
        git_in(clone, "merge", "-q", "--squash", f"origin/{branch}")
        git_in(clone, "commit", "-q", "-m", f"{title} (#{number})")
        git_in(clone, "push", "-q", "origin", "HEAD:main")
        git_in(clone, "push", "-q", "origin", "--delete", branch)
        self.merged.append(branch)
        self.already_merged[branch] = self.open.pop(branch)
        return True

    def workflow_run(self, workflow: str) -> None:
        super().workflow_run(workflow)
        self.dispatched.append({
            "workflow": workflow,
            "main": head_of(self.origin),
            "subject": git_in(self.origin, "log", "-1", "--format=%s", "refs/heads/main"),
            "current": derived_files_are_current(self.origin),
        })


class Meddler:
    """`subprocess.run` for the job's git, with somebody else in the room:
    whatever `before_push` does is done after the job has fetched and built,
    and just before its push to main goes out. It is told which push this is,
    counting from one."""

    def __init__(self, before_push: Any = None) -> None:
        self.before_push = before_push
        self.pushes = 0

    def __call__(self, command: list[str], **kwargs: Any) -> Any:
        if command[:2] == ["git", "push"] and command[-1] == "HEAD:main":
            self.pushes += 1
            if self.before_push is not None:
                self.before_push(self.pushes)
        return subprocess.run(command, **kwargs)


def upload_row(upload_id: str, official_id: str, source_id: str, user_id: str) -> dict[str, Any]:
    return {"id": upload_id, "user_id": user_id, "source_id": source_id, "official_id": official_id,
            "track_name": "Deep Forest Raceway", "version": 4, "edges": 100, "runs": 1, "crossings": 4,
            "bytes": 1000, "digest": "abc", "received_at": "2026-09-17T20:00:00Z"}


def survey_subset(doc: dict[str, Any], source: str, every: int = 2) -> dict[str, Any]:
    """A fresh survey of the same road: every n-th record, attributed to one new installation."""
    out = copy.deepcopy(doc)
    out["version"] = 4
    edges = []
    for i, e in enumerate(doc["edges"]):
        if i % every:
            continue
        kept = copy.deepcopy(e)
        kept["votes"] = {kept["kind"]: {source: [1, 1]}}
        kept["run"] = 1
        edges.append(kept)
    out["edges"] = edges
    out["meta"]["source_runs"] = {source: 1}
    out["meta"]["runs"] = 1
    return out


def with_runs_from(doc: dict[str, Any], other: list[dict[str, Any]], source: str, run: int = 2,
                   every: int = 4) -> dict[str, Any]:
    """`doc` as a logger that was never told the circuit changed would send
    it: its own survey, and then a run of `other` — some other road's records
    — filed in the same document under the same name."""
    out = copy.deepcopy(doc)
    for i, e in enumerate(other):
        if i % every:
            continue
        extra = copy.deepcopy(e)
        extra["votes"] = {extra["kind"]: {source: [1, 1]}}
        extra["run"] = run
        out["edges"].append(extra)
    out["meta"]["source_runs"] = {source: run}
    out["meta"]["runs"] = run
    return out


def moved(edges: list[dict[str, Any]], dx: float) -> list[dict[str, Any]]:
    return [{**e, "x": e["x"] + dx} for e in edges]


def seed_tree(root: Path) -> None:
    """What the tools need of this repository, copied: the catalog, the
    vendored captures, the tools themselves, and one survey — and what it
    ignores.

    The `.gitignore` is not decoration. The job runs the repository's tools,
    Python writes their bytecode beside them, and this repository ignores
    `__pycache__/`; a copy that did not would show those files as untracked,
    and every test here that asks for a clean working tree would be asking
    it of Python and not of the job. That is how the first run after these
    tests were written stopped before the job (2026-11-06, 02:02 UTC): they
    passed on a machine that sets PYTHONDONTWRITEBYTECODE and failed on
    GitHub's runner, which does not.
    """
    shutil.copy(ROOT / ".gitignore", root / ".gitignore")
    for name in ("catalog", "vendor"):
        shutil.copytree(ROOT / name, root / name)
    (root / "tools").mkdir()
    for script in ROOT.glob("tools/*.py"):
        shutil.copy(script, root / "tools" / script.name)
    (root / "tracks").mkdir()
    # The frozen survey, under the name the live one has: see SURVEY.
    shutil.copy(SURVEY, root / "tracks" / SURVEY.name)


# ── the two builders, asked only whether they can build ─────────────────────


class BuilderVerifyTests(unittest.TestCase):
    """`--verify`: can the file be built, with nothing written.

    What a branch is asked, now that it carries neither file: the committed
    copies in its checkout are main's, so "does the committed copy match" is
    a question about main, and the branch's own question is "does it build".
    """

    BUILDERS = (("build_index.py", "index.json"), ("build_signatures.py", "signatures.json"))

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sync-job-builders-"))
        seed_tree(self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def tool(self, script: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(self.root / "tools" / script), *args], cwd=self.root,
                              capture_output=True, text=True)

    def test_verify_says_the_file_can_be_built_and_writes_nothing(self) -> None:
        for script, name in self.BUILDERS:
            with self.subTest(script):
                built = self.root / name
                # Where there is no file, none appears.
                result = self.tool(script, "--verify")
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip().splitlines()[-1], f"{name} can be built from this tree")
                self.assertFalse(built.exists())
                # Where there is a stale one, it is left exactly as it was —
                # and `--check`, asked of the same tree, still objects to it.
                built.write_text("stale\n", encoding="utf-8")
                self.assertEqual(self.tool(script, "--verify").returncode, 0)
                self.assertEqual(built.read_text(encoding="utf-8"), "stale\n")
                stale = self.tool(script, "--check")
                self.assertEqual(stale.returncode, 1)
                self.assertIn(f"{name} is stale", stale.stdout)
                self.assertEqual(built.read_text(encoding="utf-8"), "stale\n")
                # The plain build is what writes, and what `--check` then accepts.
                self.assertEqual(self.tool(script).returncode, 0)
                self.assertNotEqual(built.read_text(encoding="utf-8"), "stale\n")
                self.assertEqual(self.tool(script, "--check").returncode, 0)
                self.assertEqual(self.tool(script, "--verify").returncode, 0)

    def test_verify_fails_where_a_build_fails_and_only_there(self) -> None:
        # A bundle filed under an id the catalog does not hold. The index
        # takes it, and lists it as unmatched; the signatures refuse it.
        stray = load_survey()
        stray["meta"]["official"]["official_id"] = "ffffff"
        (self.root / "tracks" / "stray.json").write_text(sync_job.canonical.dumps(stray), encoding="utf-8")
        self.assertEqual(self.tool("build_index.py", "--verify").returncode, 0)
        refused = self.tool("build_signatures.py", "--verify")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("'ffffff' is not in catalog/tracks.json", refused.stderr)
        self.assertEqual(self.tool("build_signatures.py").returncode, 1)
        self.assertFalse((self.root / "signatures.json").exists())
        (self.root / "tracks" / "stray.json").unlink()

        # A capture that maps to no configuration.
        captures = self.root / "vendor" / "circuits.json"
        vendored = json.loads(captures.read_text(encoding="utf-8"))
        vendored["captures"][0]["variation_name"] = "A Circuit Nobody Has Heard Of"
        captures.write_text(json.dumps(vendored), encoding="utf-8")
        unmapped = self.tool("build_signatures.py", "--verify")
        self.assertEqual(unmapped.returncode, 1)
        self.assertIn("captures that match no configuration", unmapped.stderr)
        self.assertEqual(self.tool("build_signatures.py").returncode, 1)
        self.assertFalse((self.root / "signatures.json").exists())
        shutil.copy(ROOT / "vendor" / "circuits.json", captures)

        # And a bundle neither can read: an exception is a failure too.
        (self.root / "tracks" / "broken.json").write_text("{", encoding="utf-8")
        for script, name in self.BUILDERS:
            with self.subTest(script):
                self.assertNotEqual(self.tool(script, "--verify").returncode, 0)
                self.assertNotEqual(self.tool(script).returncode, 0)
                self.assertFalse((self.root / name).exists())


# ── the job's own commits ───────────────────────────────────────────────────


class GitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="sync-job-git-"))
        git_in(self.root, "init", "-q", "-b", "main")
        git_in(self.root, "config", "user.email", "test@example.invalid")
        git_in(self.root, "config", "user.name", "test")
        for name in ("bundle.json", "index.json", "notes.md"):
            (self.root / name).write_text("as committed\n", encoding="utf-8")
        git_in(self.root, "add", "-A")
        git_in(self.root, "commit", "-q", "-m", "seed")

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_a_commit_carries_the_paths_it_was_given_and_nothing_else_that_is_staged(self) -> None:
        # A pull request carries one file. Whatever else is in the index — a
        # derived file a failed rebuild staged, a developer's work in progress
        # — is not the job's to sweep into it.
        for name in ("bundle.json", "index.json", "notes.md"):
            (self.root / name).write_text("changed\n", encoding="utf-8")
        git_in(self.root, "add", "index.json")
        self.assertTrue(Git(self.root).commit(["bundle.json"], "one file"))
        self.assertEqual(git_in(self.root, "show", "--name-only", "--format=", "HEAD").split(), ["bundle.json"])
        self.assertEqual(git_in(self.root, "diff", "--cached", "--name-only"), "index.json")
        self.assertEqual(git_in(self.root, "diff", "--name-only"), "notes.md")
        # Nothing new in the paths given is no commit, whatever else is staged.
        self.assertFalse(Git(self.root).commit(["bundle.json"], "nothing"))
        self.assertEqual(git_in(self.root, "log", "-1", "--format=%s"), "one file")

    def test_restoring_puts_back_the_named_files_staged_or_not_and_no_others(self) -> None:
        for name in ("bundle.json", "index.json", "notes.md"):
            (self.root / name).write_text("changed\n", encoding="utf-8")
        git_in(self.root, "add", "index.json")
        Git(self.root).restore(["index.json", "bundle.json"])
        self.assertEqual(git_in(self.root, "diff", "--cached", "--name-only"), "")
        self.assertEqual(git_in(self.root, "diff", "--name-only"), "notes.md")
        self.assertEqual((self.root / "notes.md").read_text(encoding="utf-8"), "changed\n")


TSUKUBA = "f18da2"
TSUKUBA_SURVEY = ROOT / "tracks" / "tsukuba-circuit.json"
NORTHERN_ISLE_SURVEY = ROOT / "tracks" / "northern-isle-speedway.json"
REBUILT = "Rebuild index.json and signatures.json"


def with_holes(doc: dict[str, Any], every: int = 7) -> dict[str, Any]:
    """The same survey before somebody drove the circuit again: every n-th
    border record not there yet."""
    out = copy.deepcopy(doc)
    out["edges"] = [e for i, e in enumerate(doc["edges"]) if i % every]
    return out


@unittest.skipUnless(HAVE_COMPILER, "needs the datalogger's compiler (app.processing.track_compile)")
class EndToEndTests(unittest.TestCase):
    """A temporary copy of this repository with a bare origin, one survey in it."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="sync-job-"))
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        seed_tree(self.repo)
        for derived in ("build_index.py", "build_signatures.py"):
            subprocess.run([sys.executable, str(self.repo / "tools" / derived)], cwd=self.repo,
                           check=True, capture_output=True)
        git = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True)  # noqa: E731
        git("init", "-q", "-b", "main")
        git("config", "user.email", "test@example.invalid")
        git("config", "user.name", "test")
        git("add", "-A")
        git("commit", "-q", "-m", "seed")
        self.origin = self.tmp / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(self.origin)], check=True)
        git("remote", "add", "origin", str(self.origin))
        git("push", "-q", "origin", "main")
        self.existing = load_survey(self.repo / "tracks" / SURVEY.name)
        self.log = io.StringIO()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def context(self, service: FakeService, forge: FakeForge | None = None, **overrides: Any) -> Context:
        repo = Repository(self.repo)
        fields: dict[str, Any] = dict(
            service=service, repo=repo, git=Git(self.repo), forge=forge or FakeForge(),
            policy=service.policy(), accounts=service.sources(),
            configs={c["official_id"]: c for c in repo.catalog_configurations()},
            signatures=repo.signatures(), log=lambda line: self.log.write(line + "\n"))
        fields.update(overrides)
        return Context(**fields)

    def origin_has(self, branch: str, path: str) -> str:
        return subprocess.run(["git", "show", f"{branch}:{path}"], cwd=self.origin,
                              capture_output=True, text=True).stdout

    def test_a_new_survey_of_a_published_circuit_opens_a_pull_request(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        forge = FakeForge()
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        outcome = outcomes[0]
        self.assertEqual(outcome.action, "pull_request", self.log.getvalue())
        self.assertTrue(outcome.gate["pass"], outcome.gate)
        self.assertEqual(outcome.gate["mode"], "update")
        branch, title, body, draft = forge.upserts[0]
        self.assertEqual(branch, "sync/deep-forest-raceway")
        self.assertFalse(draft)
        self.assertIn("| Coverage held | pass |", body)
        self.assertIn("`upl_1`", body)
        # The branch on origin carries the merged bundle, canonical, with the new installation's votes.
        pushed = self.origin_has(branch, "tracks/deep-forest-raceway.json")
        self.assertIn('"feedbeef"', pushed)
        # The bundle, and nothing else. The derived files used to follow it on
        # the same branch, and were what every open pull request collided
        # over; the branch's copies are main's now, as main has them.
        self.assertEqual(carried_by(self.origin, branch), ["tracks/deep-forest-raceway.json"])
        for derived in ("index.json", "signatures.json"):
            self.assertEqual(self.origin_has(branch, derived), self.origin_has("main", derived))
        # What the body says of them is whether they can be built, and where they went.
        self.assertIn("- index.json builds from these bundles: pass", body)
        self.assertIn("- signatures.json builds from these bundles: pass", body)
        self.assertIn("are not in this pull request", body)
        # Nothing landed, so main is where it was — the remote's, and the
        # local branch of that name, which is never the job's to move.
        self.assertEqual(head_of(self.origin), git_in(self.repo, "rev-parse", "refs/heads/main"))
        self.assertIn("are up to date at the start of a run", self.log.getvalue())
        # Auto-merge is off: the pull request waits, the upload stays pending, and nothing is published.
        self.assertEqual(service.merge_requests[0]["status"], "awaiting_review")
        self.assertEqual(service.statuses, [])
        self.assertEqual(service.published, [])
        self.assertEqual(service.issues, [])
        self.assertEqual(service.runs[-1]["prs_opened"], 1)
        self.assertEqual(service.runs[-1]["awaiting_review"], 1)
        # Whoever reviews it is sent what it would publish, under the pull request's address.
        sent, pr_url = service.candidates[DEEP_FOREST]
        self.assertTrue(pr_url.startswith("https://github.com/"))
        self.assertEqual(sent["format"], "gt7-datalogger-track-compiled")
        self.assertTrue(sent["borders"]["L"])
        self.assertEqual(len(sent["finish_crossings"]), len(self.existing["finish_crossings"]))
        self.assertEqual(service.compiled, {})

    def test_a_service_that_will_not_take_the_geometry_does_not_fail_the_run(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        service.refuses_candidates = True
        ok, outcomes = run(self.context(service, FakeForge()))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "pull_request")
        self.assertEqual(service.merge_requests[0]["status"], "awaiting_review")
        self.assertIn("did not take the pull request's geometry", self.log.getvalue())

    def test_with_auto_merge_on_the_gate_merges_reports_and_publishes(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        service._policy["gate"]["auto_merge"] = True
        forge = FakeForge(merges=True)
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "merged")
        self.assertEqual(forge.merged, ["sync/deep-forest-raceway"])
        self.assertEqual(forge.workflows, ["pack.yml", "pages.yml"])
        self.assertEqual(service.merge_requests[0]["status"], "auto_merged")
        self.assertEqual([s[:2] for s in service.statuses], [("upl_1", "merged")])
        self.assertTrue(service.statuses[0][3].startswith("https://github.com/"))
        self.assertIn(DEEP_FOREST, service.compiled)
        self.assertEqual(service.compiled[DEEP_FOREST]["format"], "gt7-datalogger-track-compiled")
        # Nothing is waiting, so there is no candidate for anybody to look at.
        self.assertEqual(service.candidates, {})
        official_id, facts = service.published[0]
        self.assertEqual(official_id, DEEP_FOREST)
        self.assertEqual(facts["latest_r2_key"], f"published/{DEEP_FOREST}.json")
        self.assertEqual(facts["track_name"], "Deep Forest Raceway")
        self.assertEqual(facts["contributors"], 3)  # two unbound sources in the survey, plus Bob
        self.assertEqual(service.runs[-1]["auto_merged"], 1)

    def test_a_pull_request_the_administrator_approved_is_merged_although_the_gate_declined(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        service._policy["gate"]["auto_merge"] = False  # and would not merge anyway
        service.approvals.append({"official_id": DEEP_FOREST, "uploads": ["upl_1"],
                                  "decided_at": "2026-12-08T14:30:00Z"})
        forge = FakeForge(merges=True)
        with declining_gate():  # a gate that would not merge it
            ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "merged", self.log.getvalue())
        self.assertEqual(forge.merged, ["sync/deep-forest-raceway"])
        self.assertEqual(service.merge_requests[0]["status"], "auto_merged")
        self.assertEqual([s[:2] for s in service.statuses], [("upl_1", "merged")])
        self.assertIn("approved for merge by the administrator", self.log.getvalue())
        # Merged on a person's word: there is no new question to ask.
        self.assertEqual([i for i in service.issues if i["type"] == "gate_failed"], [])

    def test_an_approval_of_other_uploads_merges_nothing(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        # Approved before upl_1 arrived: nobody has looked at this merge.
        service.approvals.append({"official_id": DEEP_FOREST, "uploads": ["upl_0"],
                                  "decided_at": "2026-12-01T00:00:00Z"})
        forge = FakeForge(merges=True)
        with declining_gate():  # a gate that would not merge it
            ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(forge.merged, [])
        self.assertEqual(service.merge_requests[0]["status"], "awaiting_review")
        self.assertEqual([i["type"] for i in service.issues], ["gate_failed"])

    def test_the_smoothing_switch_reaches_the_geometry_the_service_is_sent(self) -> None:
        if not sync_job.compiler_takes_smooth():
            self.skipTest("the installed compiler is from before it could smooth")
        stored: dict[bool, dict[str, Any]] = {}
        for wanted in (True, False):
            self.setUp()
            upload = survey_subset(self.existing, "feedbeef")
            service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
            service._policy["gate"]["auto_merge"] = True
            service._policy["compile"] = {"smooth_borders": wanted}
            ok, outcomes = run(self.context(service, FakeForge(merges=True)))
            self.assertTrue(ok, self.log.getvalue())
            # Whichever way it is set, the gate compares a before and an after
            # compiled the same way, so coverage holds either way.
            self.assertEqual(outcomes[0].action, "merged", self.log.getvalue())
            stored[wanted] = service.compiled[DEEP_FOREST]
            self.tearDown()
        self.assertIsNone(stored[False]["smoothing"])
        self.assertEqual(stored[True]["smoothing"]["cap_m"], 0.75)
        self.assertNotEqual(stored[True]["borders"], stored[False]["borders"])

    def test_a_bundle_the_app_would_refuse_makes_the_pull_request_a_draft(self) -> None:
        # Production, 2026-09-21: a `drawn-` source id in a bundle. Valid by
        # this repository's validator, refused whole by the datalogger's — and
        # the datalogger is what a bundle is for. Every check here passed, the
        # pull requests were merged, and the pack shipped two circuits no app
        # would load. The job has the app, for its compiler; now it asks it.
        tainted = sync_job.merge_into(self.existing, {
            **self.existing,
            "meta": {**self.existing["meta"], "runs": 1, "source_runs": {"drawn-0a1b2c3d": 1}},
            "edges": [{"x": 9000.0 + i, "z": 9000.0, "y": None, "hx": 1.0, "hz": 0.0, "side": "R",
                       "kind": "edge", "votes": {"edge": {"drawn-0a1b2c3d": [1, 1]}}, "run": 1, "tw": None}
                      for i in range(6)],
            "finish_crossings": [], "corners": [], "sections": [],
        })
        (self.repo / "tracks" / SURVEY.name).write_text(sync_job.canonical.dumps(tainted), encoding="utf-8")
        for derived in ("build_index.py", "build_signatures.py"):
            subprocess.run([sys.executable, str(self.repo / "tools" / derived)], cwd=self.repo,
                           check=True, capture_output=True)
        git = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True)  # noqa: E731
        git("commit", "-q", "-am", "a bundle with a drawn source in it")
        git("push", "-q", "origin", "main")

        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        service._policy["gate"]["auto_merge"] = True
        forge = FakeForge(merges=True)
        run(self.context(service, forge))

        _, _, body, draft = forge.upserts[0]
        self.assertTrue(draft)
        self.assertEqual(forge.merged, [])  # and a machine does not merge a draft
        self.assertIn("the app accepts every bundle unchanged: FAIL", self.log.getvalue())
        self.assertIn("is not a source id", self.log.getvalue())

    def test_an_upload_already_on_main_is_reported_merged_and_published(self) -> None:
        already = copy.deepcopy(self.existing)
        already["version"] = 4
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "20597c92fb01", ALICE)], {"upl_1": already})
        forge = FakeForge()
        forge.already_merged["sync/deep-forest-raceway"] = "https://github.com/example/track-data/pull/7"
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "merged")
        self.assertEqual(service.statuses, [("upl_1", "merged", "already published in the track data",
                                             "https://github.com/example/track-data/pull/7")])
        self.assertEqual(forge.upserts, [])
        self.assertEqual(len(service.published), 1)
        self.assertEqual(service.published[0][1]["pr_url"], "https://github.com/example/track-data/pull/7")

    def test_a_survey_under_the_wrong_layout_is_held_with_both_lines(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        upload["meta"]["official"]["official_id"] = DEEP_FOREST_REVERSE
        upload["meta"]["official"]["official_name"] = "Deep Forest Raceway (Reverse)"
        service = FakeService([upload_row("upl_1", DEEP_FOREST_REVERSE, "feedbeef", BOB)], {"upl_1": upload})
        forge = FakeForge()
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "held")
        self.assertEqual(forge.upserts, [])
        self.assertEqual([s[:2] for s in service.statuses], [("upl_1", "held")])
        issue = service.issues[0]
        self.assertEqual(issue["type"], "layout_mismatch")
        self.assertEqual(issue["detail"]["contributor_official_id"], DEEP_FOREST_REVERSE)
        self.assertEqual(issue["detail"]["signature_official_id"], DEEP_FOREST)
        self.assertGreater(len(issue["detail"]["contributor_line"]), 10)
        self.assertGreater(len(issue["detail"]["signature_line"]), 10)
        self.assertEqual(issue["upload_id"], "upl_1")

    def test_once_a_person_accepted_the_layout_the_survey_goes_through(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        upload["meta"]["official"]["official_id"] = DEEP_FOREST_REVERSE
        service = FakeService([upload_row("upl_1", DEEP_FOREST_REVERSE, "feedbeef", BOB)], {"upl_1": upload})
        service.layout.append({"issue_id": "iss_1", "official_id": DEEP_FOREST_REVERSE, "upload_id": "upl_1",
                               "decided_at": "2026-09-18T00:00:00Z", "decided_by": "usr_admin"})
        forge = FakeForge()
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "pull_request", self.log.getvalue())
        layout = next(c for c in outcomes[0].gate["criteria"] if c["id"] == "layout_agreement")
        self.assertTrue(layout["pass"])
        self.assertIn("accepted by the administrator", layout["value"])
        # A first publication of the reverse layout: the perimeter rule applies.
        self.assertEqual(outcomes[0].gate["mode"], "first_publication")

    def test_a_survey_held_for_lost_coverage_still_sends_its_map(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        forge = FakeForge()
        real = sync_job.evaluate_gate

        def losing(inp: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
            gate = real(inp, settings)
            gate["failed"] = ["coverage_held"]
            gate["pass"] = False
            return gate

        with mock.patch.object(sync_job, "evaluate_gate", losing):
            ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "held")
        self.assertEqual(forge.upserts, [])
        self.assertEqual(service.issues[0]["type"], "coverage_regressed")
        # No pull request, but the person answering the issue sees the map.
        compiled, pr_url = service.candidates[DEEP_FOREST]
        self.assertEqual(pr_url, "")
        self.assertIn("borders", compiled)

    def mixed_upload(self) -> dict[str, Any]:
        """Deep Forest, and a second run five kilometres east of it."""
        own = survey_subset(self.existing, "feedbeef")
        doc = with_runs_from(own, moved(self.existing["edges"], 5_000), "feedbeef")
        far = dict(doc["finish_crossings"][0])
        far["x"] += 5_000
        doc["finish_crossings"] = list(doc["finish_crossings"]) + [far]
        return doc

    def test_a_survey_with_a_run_driven_elsewhere_is_held_and_says_which(self) -> None:
        upload = self.mixed_upload()
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        forge = FakeForge()
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "held")
        self.assertEqual(forge.upserts, [])
        self.assertEqual([s[:2] for s in service.statuses], [("upl_1", "held")])
        issue = service.issues[0]
        self.assertEqual(issue["type"], "layout_mismatch")
        detail = issue["detail"]
        self.assertEqual(detail["contributor_official_id"], DEEP_FOREST)
        self.assertEqual(detail["runs_elsewhere"], [2])
        self.assertEqual(detail["records_elsewhere"], sum(1 for e in upload["edges"] if e["run"] == 2))
        self.assertEqual(detail["records_on_layout"], sum(1 for e in upload["edges"] if e["run"] == 1))
        self.assertEqual(detail["crossings_elsewhere"], 1)
        # Nothing is five kilometres east of Deep Forest, and it is not Deep Forest.
        self.assertEqual(detail["signature_official_id"], "")
        self.assertIn("driven elsewhere", issue["summary"])
        # The contributor's side is their own circuit alone: no line strays east.
        self.assertGreater(len(detail["contributor_line"]), 10)
        self.assertLess(max(p[0] for p in detail["contributor_line"]), 2_000)

    def test_once_accepted_the_survey_goes_through_without_that_run(self) -> None:
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": self.mixed_upload()})
        service.layout.append({"issue_id": "iss_1", "official_id": DEEP_FOREST, "upload_id": "upl_1",
                               "decided_at": "2026-11-12T00:00:00Z", "decided_by": "usr_admin"})
        forge = FakeForge()
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(service.issues, [])
        self.assertNotEqual(outcomes[0].action, "held", self.log.getvalue())
        self.assertIn("leaving out run(s) 2 driven elsewhere", self.log.getvalue())
        written = json.loads(self.origin_has("sync/deep-forest-raceway", "tracks/deep-forest-raceway.json"))
        self.assertLess(max(e["x"] for e in written["edges"]), 2_000)
        self.assertLess(max(c["x"] for c in written["finish_crossings"]), 2_000)

    def test_a_document_the_repository_refuses_is_rejected_with_its_words(self) -> None:
        bad = survey_subset(self.existing, "feedbeef")
        bad["edges"][0]["hx"] = 5.0
        missing = upload_row("upl_2", DEEP_FOREST, "feedbeef", BOB)
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB), missing], {"upl_1": bad})
        ok, outcomes = run(self.context(service, FakeForge()))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "rejected")
        statuses = {s[0]: s for s in service.statuses}
        self.assertEqual(statuses["upl_1"][1], "rejected")
        self.assertIn("unit vector", statuses["upl_1"][2])
        self.assertEqual(statuses["upl_2"][1], "rejected")
        self.assertIn("gone", statuses["upl_2"][2])

    def test_publishing_what_is_already_here_draws_the_existing_surveys(self) -> None:
        service = FakeService([], {})
        ctx = self.context(service, git=None, forge=None)
        self.assertEqual(sync_job.publish_existing(ctx), 1)
        self.assertEqual(list(service.compiled), [DEEP_FOREST])
        self.assertTrue(service.compiled[DEEP_FOREST]["borders"]["L"])
        official_id, facts = service.published[0]
        self.assertEqual(official_id, DEEP_FOREST)
        self.assertEqual(facts["latest_r2_key"], f"published/{DEEP_FOREST}.json")
        self.assertGreater(facts["coverage"]["left"], 90)
        self.assertEqual(facts["pr_url"], "")
        self.assertEqual(service.statuses, [])

        looked = FakeService([], {})
        self.assertEqual(sync_job.publish_existing(self.context(looked, git=None, forge=None, dry_run=True)), 0)
        self.assertEqual(looked.published, [])

    def test_the_corners_somebody_marked_are_published_with_the_geometry(self) -> None:
        marked = copy.deepcopy(self.existing)
        marked["corners"], marked["sections"] = CORNERS, SECTIONS
        (self.repo / "tracks" / SURVEY.name).write_text(sync_job.canonical.dumps(marked), encoding="utf-8")

        service = FakeService([], {})
        self.assertEqual(sync_job.publish_existing(self.context(service, git=None, forge=None)), 1)
        self.assertEqual(service.compiled[DEEP_FOREST]["corners"], CORNERS)
        self.assertEqual(service.compiled[DEEP_FOREST]["sections"], SECTIONS)

    def test_corners_a_contributor_marked_reach_the_service_when_their_survey_merges(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        upload["corners"] = CORNERS
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        service._policy["gate"]["auto_merge"] = True
        ok, _ = run(self.context(service, FakeForge(merges=True)))

        self.assertTrue(ok, self.log.getvalue())
        # The repository had none, so the first set anybody marks is the circuit's.
        self.assertEqual(service.compiled[DEEP_FOREST]["corners"], CORNERS)
        self.assertEqual(service.compiled[DEEP_FOREST]["sections"], [])

    def test_a_dry_run_writes_and_reports_nothing(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        ctx = self.context(service, git=None, forge=None, dry_run=True)
        ok, outcomes = run(ctx)
        self.assertTrue(ok)
        self.assertEqual(outcomes[0].action, "pull_request")
        self.assertTrue(outcomes[0].gate["pass"])
        self.assertEqual((service.statuses, service.merge_requests, service.runs, service.issues), ([], [], [], []))
        self.assertEqual(subprocess.run(["git", "status", "--porcelain"], cwd=self.repo,
                                        capture_output=True, text=True).stdout, "")

    # ── what a merge leaves on main ──
    #
    # A pull request carries its circuit's file and neither derived one, so
    # main's index.json and signatures.json are rebuilt on main: by the job at
    # the start of every run and after each merge it makes, and by reindex.yml
    # on a person's push. These are the job's half of that.

    def publish(self, bundles: dict[str, dict[str, Any]]) -> None:
        """What the remote's main holds before the test begins, where one
        survey is not enough: these bundles, by file name, and the derived
        files that go with them."""
        clone = clone_of(self.origin)
        for name, doc in bundles.items():
            (clone / "tracks" / name).write_text(sync_job.canonical.dumps(doc), encoding="utf-8")
        for derived in ("build_index.py", "build_signatures.py"):
            subprocess.run([sys.executable, str(clone / "tools" / derived)], cwd=clone,
                           check=True, capture_output=True)
        git_in(clone, "add", "-A")
        git_in(clone, "commit", "-q", "-m", "seed what is published")
        git_in(clone, "push", "-q", "origin", "HEAD:main")

    def merged_by_hand(self, bundle: Path = TSUKUBA_SURVEY) -> str:
        """A person merges a pull request for another circuit: its bundle
        reaches main, and main's derived files have not heard of it."""
        landed = lands(self.origin, {f"tracks/{bundle.name}": bundle.read_text(encoding="utf-8")},
                       f"Merge a survey of {bundle.stem} by hand")
        self.assertFalse(derived_files_are_current(self.origin))
        return landed

    def test_a_merge_later_in_the_run_does_not_strand_a_pull_request_left_waiting(self) -> None:
        # Production, 2026-11-05. #98 and #107 were waiting, so they held the
        # oldest uploads and were rebuilt first, at 20:37 and 20:38 UTC. #117,
        # a newer upload and so later in the same run, was merged at 20:38:19
        # — and both were in conflict again before the run was over, because
        # all three had rewritten the totals at the top of index.json.
        #
        # Two circuits, published with holes in them, and a fresh survey of
        # each that fills the holes in: both pull requests add metres, as real
        # ones do, and the metres are the total both of them used to rewrite.
        tsukuba = load_survey(TSUKUBA_SURVEY)
        self.publish({TSUKUBA_SURVEY.name: with_holes(tsukuba), SURVEY.name: with_holes(self.existing)})
        service = FakeService(
            [upload_row("upl_1", TSUKUBA, "feedbeef", BOB), upload_row("upl_2", DEEP_FOREST, "feedbeef", BOB)],
            {"upl_1": survey_subset(tsukuba, "feedbeef", every=1),
             "upl_2": survey_subset(self.existing, "feedbeef", every=1)})
        service._policy["gate"]["auto_merge"] = True
        waiting = "sync/tsukuba-circuit"
        forge = LandingForge(self.origin, refuses=(waiting,))
        started_from = head_of(self.origin)
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual([o.action for o in outcomes], ["pull_request", "merged"], self.log.getvalue())
        self.assertEqual(forge.merged, ["sync/deep-forest-raceway"])
        self.assertEqual([m["status"] for m in service.merge_requests], ["awaiting_review", "auto_merged"])
        self.assertTrue(all(m["new_metres"] > 0 for m in service.merge_requests), service.merge_requests)

        # The one left waiting was built on the main the run started from,
        # which the other's merge has since left behind, and it carries its
        # own circuit's bundle and nothing more.
        self.assertEqual(git_in(self.origin, "merge-base", "main", waiting), started_from)
        self.assertNotEqual(head_of(self.origin), started_from)
        self.assertEqual(carried_by(self.origin, waiting), ["tracks/tsukuba-circuit.json"])
        # So it still merges, as it stands: nothing to rebuild, nothing to resolve.
        person = clone_of(self.origin)
        git_in(person, "merge", "-q", "--no-edit", f"origin/{waiting}")
        self.assertEqual(git_in(person, "status", "--porcelain"), "")
        # And main's derived files are the ones its bundles build to: the
        # merged circuit whole, the waiting one still with its holes.
        self.assertTrue(derived_files_are_current(self.origin))
        index = json.loads(self.origin_has("main", "index.json"))
        row = next(c for c in index["configurations"] if c["official_id"] == DEEP_FOREST)
        # Not every record put back is a record of its own: one that sits beside
        # a held one is merged as votes on it (bundle_format.FOLD_RADIUS_M).
        holed = with_holes(self.existing)["edges"]
        whole = len(bundle_format.merge_edges(
            copy.deepcopy(holed), survey_subset(self.existing, "feedbeef", every=1)["edges"]))
        self.assertGreater(whole, len(holed))
        self.assertEqual(row["bundle"]["points"], whole)
        self.assertEqual(index["counts"]["points"], whole + len(with_holes(tsukuba)["edges"]))

    def test_the_pack_and_the_site_are_asked_for_once_main_holds_its_rebuilt_files(self) -> None:
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        service._policy["gate"]["auto_merge"] = True
        forge = LandingForge(self.origin)
        seed = head_of(self.origin)
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "merged", self.log.getvalue())
        # Two commits reached main: the squashed pull request, then the rebuild.
        squash, rebuild = git_in(self.origin, "rev-list", "--reverse", f"{seed}..main").split()
        self.assertEqual(git_in(self.origin, "show", "--name-only", "--format=", squash).split(),
                         ["tracks/deep-forest-raceway.json"])
        self.assertEqual(git_in(self.origin, "log", "-1", "--format=%s", rebuild), REBUILT)
        self.assertIn("after merging sync/deep-forest-raceway",
                      git_in(self.origin, "log", "-1", "--format=%b", rebuild))
        # Only what the merge made stale: the index's row for the circuit.
        # Its box did not move, so its signature did not either.
        self.assertEqual(git_in(self.origin, "show", "--name-only", "--format=", rebuild).split(), ["index.json"])
        # Both workflows were asked for with that rebuild already on main.
        self.assertEqual([d["workflow"] for d in forge.dispatched], ["pack.yml", "pages.yml"])
        for dispatch in forge.dispatched:
            self.assertEqual((dispatch["main"], dispatch["subject"]), (rebuild, REBUILT))
            self.assertTrue(dispatch["current"])
        # The branch went with the merge, and the local `main` stayed where it
        # was: the rebuild is made on a detached checkout and pushed from it.
        self.assertEqual(self.origin_has("sync/deep-forest-raceway", "index.json"), "")
        self.assertEqual(git_in(self.repo, "rev-parse", "refs/heads/main"), seed)
        self.assertEqual(git_in(self.repo, "status", "--porcelain"), "")

    def test_the_start_of_a_run_mends_a_main_whose_derived_files_lag(self) -> None:
        landed = self.merged_by_hand()
        ctx = self.context(FakeService([], {}))
        before = {row["official_id"]: row["provenance"] for row in ctx.signatures["signatures"]}
        self.assertEqual(before[TSUKUBA], "capture")
        ok, _ = run(ctx)

        self.assertTrue(ok, self.log.getvalue())
        self.assertTrue(derived_files_are_current(self.origin))
        # Exactly one commit more, and exactly those two files in it.
        self.assertEqual(git_in(self.origin, "rev-list", f"{landed}..main").split(), [head_of(self.origin)])
        self.assertEqual(git_in(self.origin, "rev-parse", "main^"), landed)
        self.assertEqual(git_in(self.origin, "log", "-1", "--format=%s", "main"), REBUILT)
        self.assertEqual(git_in(self.origin, "show", "--name-only", "--format=", "main").split(),
                         ["index.json", "signatures.json"])
        # The layout check reads what was just built, not what the checkout
        # held when the job started: the circuit is a surveyed row now.
        after = {row["official_id"]: row["provenance"] for row in ctx.signatures["signatures"]}
        self.assertEqual(after[TSUKUBA], "survey")

        # A second run finds nothing to mend, and says so.
        mended = head_of(self.origin)
        ok, _ = run(self.context(FakeService([], {})))
        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(head_of(self.origin), mended)
        self.assertIn("are up to date at the start of a run", self.log.getvalue())

    def test_a_rebuild_main_refuses_because_it_moved_starts_again_from_what_landed(self) -> None:
        self.merged_by_hand(TSUKUBA_SURVEY)
        others: list[str] = []

        def somebody_else(push: int) -> None:
            # Between the job's fetch and its push, once: another circuit,
            # merged by hand, with no derived files of its own either.
            if push == 1:
                others.append(lands(
                    self.origin,
                    {f"tracks/{NORTHERN_ISLE_SURVEY.name}": NORTHERN_ISLE_SURVEY.read_text(encoding="utf-8")},
                    "Merge a survey of Northern Isle Speedway by hand, at the wrong moment"))

        meddler = Meddler(somebody_else)
        ok, _ = run(self.context(FakeService([], {}), git=Git(self.repo, runner=meddler)))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(meddler.pushes, 2)
        self.assertIn("(attempt 1 of 3)", self.log.getvalue())
        # Nothing was forced: the other merge is in main's history, under the rebuild.
        self.assertEqual(git_in(self.origin, "rev-parse", "main^"), others[0])
        self.assertEqual(git_in(self.origin, "log", "-1", "--format=%s", "main"), REBUILT)
        # And the rebuild that got through is of the main that was there by
        # then, all three circuits, not the first attempt's sent again.
        self.assertTrue(derived_files_are_current(self.origin))
        index = json.loads(self.origin_has("main", "index.json"))
        self.assertEqual(index["counts"]["surveyed"], 3)
        self.assertEqual(git_in(self.repo, "status", "--porcelain"), "")

    def test_a_main_that_will_not_stand_still_is_given_up_on_and_the_night_goes_on(self) -> None:
        self.merged_by_hand()

        def somebody_else(push: int) -> None:
            lands(self.origin, {f"NOTES-{push}.md": "something else landed\n"}, "Something else lands")

        meddler = Meddler(somebody_else)
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        ok, outcomes = run(self.context(service, git=Git(self.repo, runner=meddler)))

        # Three attempts and no more, and the files are stale until the next
        # rebuild. That is all it costs: the run is not failed for it, and
        # the circuit that was waiting behind it still gets its pull request.
        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(meddler.pushes, 3)
        self.assertIn("could not be pushed in 3 attempts", self.log.getvalue())
        self.assertFalse(derived_files_are_current(self.origin))
        self.assertEqual(outcomes[0].action, "pull_request", self.log.getvalue())
        self.assertEqual(carried_by(self.origin, "sync/deep-forest-raceway"), ["tracks/deep-forest-raceway.json"])
        self.assertEqual(git_in(self.repo, "status", "--porcelain"), "")

    def test_a_push_main_refuses_for_another_reason_is_not_tried_again(self) -> None:
        landed = self.merged_by_hand()
        # A main nobody may push to, which is what branch protection is.
        hook = self.origin / "hooks" / "pre-receive"
        hook.write_text("#!/bin/sh\necho 'main is protected' >&2\nexit 1\n", encoding="utf-8")
        hook.chmod(0o755)
        meddler = Meddler()
        ok, _ = run(self.context(FakeService([], {}), git=Git(self.repo, runner=meddler)))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(meddler.pushes, 1)
        self.assertIn("main is protected", self.log.getvalue())
        self.assertIn("refused the push for another reason", self.log.getvalue())
        self.assertEqual(head_of(self.origin), landed)
        self.assertEqual(git_in(self.repo, "status", "--porcelain"), "")

    def test_a_builder_that_fails_leaves_nothing_behind_and_does_not_fail_the_run(self) -> None:
        # A bundle filed under an id the catalog does not hold, merged by
        # hand. build_index.py takes it, lists it as unmatched and writes
        # index.json; build_signatures.py refuses it. So one of the two files
        # is rebuilt in the working tree at the moment the rebuild is given up.
        stray = copy.deepcopy(self.existing)
        stray["meta"]["official"]["official_id"] = "ffffff"
        landed = lands(self.origin, {"tracks/stray.json": sync_job.canonical.dumps(stray)},
                       "Merge a bundle under an id nobody has, by hand")
        upload = survey_subset(self.existing, "feedbeef")
        service = FakeService([upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)], {"upl_1": upload})
        forge = FakeForge()
        ok, outcomes = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertIn("could not be rebuilt at the start of a run", self.log.getvalue())
        self.assertIn("signatures.json rebuilt: FAIL", self.log.getvalue())
        self.assertIn("'ffffff' is not in catalog/tracks.json", self.log.getvalue())
        # Main is as the person left it: nothing half-built was pushed.
        self.assertEqual(head_of(self.origin), landed)
        # The night went on. The circuit behind it has its pull request — a
        # draft, because the same bundle fails the branch's own checks — and
        # the index.json the failed rebuild wrote is neither in that pull
        # request nor lying in the working tree for the next one to trip on.
        self.assertEqual(outcomes[0].action, "pull_request", self.log.getvalue())
        branch, _, body, draft = forge.upserts[0]
        self.assertTrue(draft)
        self.assertIn("- signatures.json builds from these bundles: **FAIL**", body)
        self.assertEqual(carried_by(self.origin, branch), ["tracks/deep-forest-raceway.json"])
        self.assertEqual(git_in(self.repo, "status", "--porcelain"), "")

    def test_main_is_never_indexed_from_a_checkout_that_holds_more_than_main(self) -> None:
        # A developer may run the job from their own checkout, and a
        # circuit's turn can fail with its bundle written and not committed.
        # Either way there is a survey in the working tree that is not
        # published, and an index built there would say that it is.
        landed = self.merged_by_hand()
        stray = self.repo / "tracks" / NORTHERN_ISLE_SURVEY.name
        shutil.copy(NORTHERN_ISLE_SURVEY, stray)
        ok, _ = run(self.context(FakeService([], {})))

        self.assertTrue(ok, self.log.getvalue())
        self.assertIn("this checkout holds more than main does", self.log.getvalue())
        self.assertIn(f"tracks/{NORTHERN_ISLE_SURVEY.name}", self.log.getvalue())
        self.assertEqual(head_of(self.origin), landed)
        # Theirs is left where it was, and nothing was built around it.
        self.assertTrue(stray.exists())
        self.assertEqual(git_in(self.repo, "status", "--porcelain"), f"?? tracks/{NORTHERN_ISLE_SURVEY.name}")

    def test_a_dry_run_and_a_run_without_git_leave_a_lagging_main_as_they_found_it(self) -> None:
        landed = self.merged_by_hand()
        checked_out = git_in(self.repo, "rev-parse", "HEAD")
        ok, _ = run(self.context(FakeService([], {}), dry_run=True))
        self.assertTrue(ok)
        ok, _ = run(self.context(FakeService([], {}), git=None, forge=None))
        self.assertTrue(ok)
        self.assertEqual(head_of(self.origin), landed)
        self.assertEqual(git_in(self.repo, "rev-parse", "HEAD"), checked_out)
        self.assertEqual(self.log.getvalue().count("index.json"), 0)


# ── the wire, against a live service ────────────────────────────────────────


# ── pull requests somebody settled on GitHub ───────────────────────────────

BARCELONA = "aa8dc5"
PR_83 = "https://github.com/example/track-data/pull/83"


def waiting_row(row_id: str, pr_url: str, official_id: str = BARCELONA) -> dict[str, Any]:
    return {"id": row_id, "official_id": official_id, "pr_url": pr_url, "branch": f"sync/{official_id}",
            "status": "awaiting_review", "created_at": "2026-09-20T21:44:17Z", "updated_at": "2026-09-20T21:44:17Z"}


class ReconciliationTests(unittest.TestCase):
    """The service is told what became of a pull request by this job and by
    nobody else, so this job has to notice the ones a person settled."""

    def setUp(self) -> None:
        self.log: list[str] = []
        self.service = FakeService([], {})
        self.forge = FakeForge()

    def context(self, **overrides: Any) -> Context:
        fields: dict[str, Any] = dict(service=self.service, repo=None, git=None, forge=self.forge, policy={},
                                      accounts={}, configs={}, signatures={}, log=self.log.append)
        fields.update(overrides)
        return Context(**fields)

    def test_a_pull_request_closed_by_hand_is_settled_as_closed(self) -> None:
        # Production, 2026-09-21: Barcelona's pull request closed on GitHub,
        # its survey already on main another way, nothing pending — and the
        # admin panel still offering a map for it, which could only 404.
        self.service.waiting = [waiting_row("mrq_bcn", PR_83)]
        self.forge.states[PR_83] = "CLOSED"
        settled = sync_job.reconcile_merge_requests(self.context())
        self.assertEqual(self.service.settled, [("mrq_bcn", "closed", "CLOSED")])
        self.assertEqual(settled, [{"id": "mrq_bcn", "official_id": BARCELONA, "pr_url": PR_83, "status": "closed"}])
        self.assertIn("closed on GitHub", self.log[-1])

    def test_one_a_person_merged_is_settled_as_landed(self) -> None:
        self.service.waiting = [waiting_row("mrq_1", PR_83)]
        self.forge.states[PR_83] = "MERGED"
        sync_job.reconcile_merge_requests(self.context())
        self.assertEqual(self.service.settled, [("mrq_1", "auto_merged", "MERGED")])

    def test_one_still_open_is_left_alone(self) -> None:
        self.service.waiting = [waiting_row("mrq_1", PR_83)]
        self.assertEqual(sync_job.reconcile_merge_requests(self.context()), [])
        self.assertEqual(self.service.settled, [])
        self.assertEqual(self.forge.looked_at, [PR_83])

    def test_it_is_never_settled_on_a_guess(self) -> None:
        # GitHub could not be asked — a bad token, an outage, an address that
        # is not a pull request. A row wrongly closed hides a pull request
        # somebody still has to decide about; a stale one only wastes a click.
        self.service.waiting = [waiting_row("mrq_1", PR_83), waiting_row("mrq_2", PR_83 + "0")]
        self.forge.states[PR_83] = ""
        self.forge.states[PR_83 + "0"] = "DRAFT"
        self.assertEqual(sync_job.reconcile_merge_requests(self.context()), [])
        self.assertEqual(self.service.settled, [])
        self.assertEqual(sum("could not tell" in line for line in self.log), 2)

    def test_one_that_cannot_be_settled_does_not_stop_the_rest(self) -> None:
        other = "https://github.com/example/track-data/pull/84"
        self.service.waiting = [waiting_row("mrq_bad", PR_83), waiting_row("mrq_good", other, "0457d4")]
        self.forge.states.update({PR_83: "CLOSED", other: "CLOSED"})
        self.service.refuses_to_settle = {"mrq_bad"}
        settled = sync_job.reconcile_merge_requests(self.context())
        self.assertEqual([row["id"] for row in settled], ["mrq_good"])
        self.assertTrue(any("could not be settled" in line for line in self.log))

    def test_a_run_for_one_circuit_asks_about_that_circuit(self) -> None:
        self.service.waiting = [waiting_row("mrq_bcn", PR_83), waiting_row("mrq_df", PR_83 + "1", DEEP_FOREST)]
        self.forge.states.update({PR_83: "CLOSED", PR_83 + "1": "CLOSED"})
        sync_job.reconcile_merge_requests(self.context(), DEEP_FOREST)
        self.assertEqual(self.service.asked_about, [DEEP_FOREST])
        self.assertEqual([row[0] for row in self.service.settled], ["mrq_df"])

    def test_a_dry_run_and_a_run_without_github_settle_nothing(self) -> None:
        self.service.waiting = [waiting_row("mrq_bcn", PR_83)]
        self.forge.states[PR_83] = "CLOSED"
        for overrides in ({"dry_run": True}, {"report": False}, {"forge": None}):
            self.assertEqual(sync_job.reconcile_merge_requests(self.context(**overrides)), [])
        self.assertEqual(self.service.settled, [])
        self.assertEqual(self.service.asked_about, [])

    def test_a_service_from_before_it_could_be_asked_has_nothing_waiting(self) -> None:
        class Older(sync_job.Service):
            def _request(self, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
                raise ServiceError(404, "not_found", "no such route")

        self.assertEqual(Older("https://example.invalid", "key").waiting_merge_requests(), [])

        class Broken(sync_job.Service):
            def _request(self, method: str, path: str, *args: Any, **kwargs: Any) -> Any:
                raise ServiceError(500, "internal", "a bad minute")

        with self.assertRaises(ServiceError):
            Broken("https://example.invalid", "key").waiting_merge_requests()

    def test_a_night_with_nothing_to_merge_still_settles_what_is_stale(self) -> None:
        # The case the old job could never reach: no uploads pending for the
        # circuit, so it was never visited, so its row was never looked at.
        self.service.waiting = [waiting_row("mrq_bcn", PR_83)]
        self.forge.states[PR_83] = "CLOSED"
        ok, outcomes = run(self.context())
        self.assertTrue(ok)
        self.assertEqual(outcomes, [])
        self.assertEqual(self.service.settled, [("mrq_bcn", "closed", "CLOSED")])
        self.assertEqual(self.service.runs[-1]["detail"]["settled"][0]["pr_url"], PR_83)
        self.assertIn("merge requests settled 1", self.log[-1])

    def test_housekeeping_that_fails_outright_does_not_fail_the_night(self) -> None:
        def broken(official_id: str = "") -> list[dict[str, Any]]:
            raise ServiceError(500, "internal", "a bad minute")

        self.service.waiting_merge_requests = broken  # type: ignore[method-assign]
        ok, _ = run(self.context())
        self.assertTrue(ok)
        self.assertTrue(any("could not be reconciled" in line for line in self.log))


class RunIdTests(unittest.TestCase):
    """Which run a pull request came from, as the service is told it."""

    def test_a_pull_request_reported_outside_a_run_names_none(self) -> None:
        # Sent none, the service keeps the run a row already names. An empty
        # one would say the same thing less plainly, so nothing is sent.
        service = FakeService([], {})
        ctx = Context(service=service, repo=None, git=None, forge=None, policy={}, accounts={},
                      configs={}, signatures={})
        sync_job._report_merge_request(ctx, official_id=DEEP_FOREST, pr_url=PR_83, status="awaiting_review")
        self.assertEqual(service.merge_requests,
                         [{"official_id": DEEP_FOREST, "pr_url": PR_83, "status": "awaiting_review"}])
        ctx.run_id = "job_7"
        sync_job._report_merge_request(ctx, official_id=DEEP_FOREST, pr_url=PR_83, status="awaiting_review")
        self.assertEqual(service.merge_requests[-1]["job_run_id"], "job_7")


# ── what starts the job ────────────────────────────────────────────────────


class WorkflowTests(unittest.TestCase):
    """sync.yml is configuration, and two lines of it are load-bearing."""

    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "sync.yml").read_text(encoding="utf-8")

    def test_it_runs_when_a_person_closes_one_of_its_pull_requests(self) -> None:
        # Nothing else tells the service that somebody pressed Merge. It was
        # also, once, what mended the other open pull requests, which had just
        # gone stale in index.json; they no longer carry it, and what a merge
        # leaves stale now is main's own copy, which this run mends before
        # anything else if nothing has yet.
        self.assertRegex(self.text, r"pull_request:\n\s+types: \[closed\]")

    def test_only_for_its_own_branches_and_never_for_a_fork(self) -> None:
        guard = " ".join(self.text.split("    if: >-")[1].split("runs-on:")[0].split())
        self.assertIn("startsWith(github.head_ref, 'sync/')", guard)
        self.assertIn("startsWith(github.head_ref, 'edit/')", guard)
        self.assertIn("github.event.pull_request.head.repo.full_name == github.repository", guard)
        # A branch name is somebody else's text. It is compared, never run:
        # nothing in a `run:` step may interpolate it.
        for block in self.text.split("run: |")[1:]:
            self.assertNotIn("head_ref", block.split("\n      - ")[0])

    def test_it_works_from_main_whatever_started_it(self) -> None:
        # A conflicted pull request has no test merge to check out, and that
        # is the very one a run on close is there to mend.
        self.assertIn("github.event_name == 'pull_request' && github.event.repository.default_branch", self.text)


# ── what rebuilds main's derived files after a person's merge ───────────────


class ReindexWorkflowTests(unittest.TestCase):
    """reindex.yml is configuration too, and it is the one workflow here that
    pushes to main: what it must never do is as load-bearing as what it does."""

    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "reindex.yml").read_text(encoding="utf-8")
        # Each `run:` step as it is written, down to the next step.
        self.blocks = [block.split("\n      - ")[0] for block in self.text.split("run: |")[1:]]
        # And as the shell reads it: a comment may name what is forbidden.
        self.commands = [line.strip() for block in self.blocks for line in block.splitlines()
                         if line.strip() and not line.strip().startswith("#")]

    def test_it_runs_on_every_push_to_main_and_when_asked(self) -> None:
        # A person's merge is a push to main, and since no pull request
        # carries index.json or signatures.json any more, this is the only
        # thing that rebuilds them after one. By hand as well, for the day the
        # weekly check finds them stale.
        self.assertRegex(self.text, r"\non:\n  push:\n    branches: \[main\]\n  workflow_dispatch:\n")

    def test_it_never_forces_a_push_to_main(self) -> None:
        # A refused push means somebody else's merge reached main first. The
        # answer is to rebuild on what they left; forced, the push would take
        # their merge off main and leave an index that never heard of it.
        # So every push in it is the plain one, written out whole: no flag
        # and no `+` has anywhere to hide.
        pushes = [line for line in self.commands if "git push" in line]
        self.assertTrue(pushes, "it no longer pushes at all")
        for line in pushes:
            self.assertRegex(line, r"^(if )?git push origin HEAD:main(; then)?$")

    def test_nothing_is_interpolated_into_a_run_block(self) -> None:
        # As in sync.yml: a branch name is somebody else's text, and an
        # expression is pasted into the script before the shell sees it,
        # comments included. This one needs none at all, so it has none.
        self.assertTrue(self.blocks)
        for block in self.blocks:
            self.assertNotIn("head_ref", block)
            self.assertNotIn("${{", block)

    def test_a_run_in_progress_is_never_cancelled(self) -> None:
        # Cancelled between its commit and its push, a run would have rebuilt
        # for nothing; the one behind it starts from main as it then is.
        self.assertRegex(self.text, r"\nconcurrency:\n  group: reindex\n  cancel-in-progress: false\n")

    def test_its_commit_is_the_job_s_own_and_carries_the_two_files_only(self) -> None:
        # One subject for the same commit whoever makes it, so `git log` tells
        # one story; and the two files by name, never whatever is staged.
        script = "\n".join(self.commands)
        self.assertIn(f'message="{REBUILT}', script)
        self.assertEqual([line for line in self.commands if line.startswith("git commit")],
                         ['git commit --quiet -m "$message" -- index.json signatures.json'])
        self.assertEqual([line for line in self.commands if line.startswith("git add")],
                         ["git add -- index.json signatures.json"])


# ── an administrator's edit ────────────────────────────────────────────────

DRAWN = "drawn-0a1b2c3d"


def drawn_bundle(existing: dict[str, Any], points: list[tuple[float, float]], side: str = "R",
                 source: str = DRAWN) -> dict[str, Any]:
    """What the editor sends for a border somebody drew: a bundle of its own,
    every record filed under a drawn source."""
    return {
        "format": existing["format"], "version": existing["version"],
        "meta": {"track": existing["meta"]["track"], "runs": 1, "source_runs": {source: 1},
                 "updated_at": "2026-09-21T00:00:00+00:00", "official": existing["meta"]["official"]},
        "edges": [{"x": x, "z": z, "y": None, "hx": 1.0, "hz": 0.0, "side": side, "kind": "edge",
                   "votes": {"edge": {source: [1, 1]}}, "run": 1, "tw": None} for x, z in points],
        "finish_crossings": [], "corners": [], "sections": [],
    }


def edit_document(official_id: str, track: str, *, note: str = "the pit wall is not the track's edge",
                  areas: list[dict[str, Any]] | None = None, smooth: bool | None = None,
                  drawn: dict[str, Any] | None = None, base: str = "") -> dict[str, Any]:
    corrected = corrections.empty(official_id, track)
    corrected["exclude"] = areas or []
    corrected["compile"]["smooth_borders"] = smooth
    return {"format": sync_job.EDIT_FORMAT, "version": sync_job.EDIT_VERSION, "official_id": official_id,
            "note": note, "drawn": drawn, "corrections": corrected, "base": {"corrections_sha256": base}}


def square(x: float, z: float, half: float = 20.0, **overrides: Any) -> dict[str, Any]:
    area = {"id": "a1", "sides": ["R"], "y": None, "only_drawn": False,
            "polygon": [[x - half, z - half], [x + half, z - half], [x + half, z + half], [x - half, z + half]],
            "reason": "the pit wall, recorded as the right-hand border", "by": "Alice",
            "at": "2026-09-21T00:00:00Z"}
    area.update(overrides)
    return area


class EditValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.existing = load_survey()

    def test_an_edit_may_only_add_what_was_drawn(self) -> None:
        # The editor draws; it does not survey. Votes under an installation's
        # id would be somebody's laps, forged.
        forged = drawn_bundle(self.existing, [(9000.0 + i, 9000.0) for i in range(6)], source="20597c92fb01")
        with self.assertRaisesRegex(ValueError, "may only add records under a drawn-"):
            sync_job.validate_edit(edit_document(DEEP_FOREST, "Deep Forest Raceway", drawn=forged), DEEP_FOREST)

    def test_what_else_is_refused(self) -> None:
        good = edit_document(DEEP_FOREST, "Deep Forest Raceway")
        self.assertEqual(sync_job.validate_edit(good, DEEP_FOREST)["note"], good["note"])
        for message, bad in {
            "needs a note": {**good, "note": "  "},
            "filed under": {**good, "official_id": "f18da2"},
            "format must be": {**good, "format": "nope"},
            "started from": {**good, "base": {}},
            "corrections name layout": {**good, "corrections": corrections.empty("f18da2", "Tsukuba Circuit")},
        }.items():
            with self.assertRaisesRegex(ValueError, message):
                sync_job.validate_edit(bad, DEEP_FOREST)
        crossings = drawn_bundle(self.existing, [(9000.0 + i, 9000.0) for i in range(6)])
        crossings["finish_crossings"] = self.existing["finish_crossings"][:1]
        with self.assertRaisesRegex(ValueError, "borders only"):
            sync_job.validate_edit({**good, "drawn": crossings}, DEEP_FOREST)

    def test_drawing_the_same_border_in_twice_adds_it_once(self) -> None:
        # "Is this edit already in main?" is answered by applying it again and
        # seeing nothing change, so applying must be exactly that harmless.
        drawn = drawn_bundle(self.existing, [(9000.0 + i, 9000.0) for i in range(6)])["edges"]
        once = corrections.with_drawn([], drawn)
        twice = corrections.with_drawn(once, drawn)
        self.assertEqual(once, twice)
        self.assertEqual(len(once), 6)


@unittest.skipUnless(HAVE_COMPILER, "needs the datalogger's compiler (app.processing.track_compile)")
class EditEndToEndTests(unittest.TestCase):
    """The same temporary repository, edited instead of surveyed."""

    # The fixtures and not the class: inheriting would run every survey test
    # a second time under this name.
    setUp = EndToEndTests.setUp
    tearDown = EndToEndTests.tearDown
    context = EndToEndTests.context
    origin_has = EndToEndTests.origin_has

    def right_border_spot(self) -> tuple[float, float]:
        edge = next(e for e in self.existing["edges"] if e["side"] == "R")
        return edge["x"], edge["z"]

    def service_with(self, doc: dict[str, Any], **row: Any) -> FakeService:
        service = FakeService([], {})
        service.edits = [{"id": "edt_1", "official_id": DEEP_FOREST, "status": "pending",
                          "created_by": "Alice", "pr_url": "", **row}]
        service.edit_docs = {"edt_1": doc}
        return service

    def test_an_edit_becomes_a_pull_request_a_person_has_to_merge(self) -> None:
        x, z = self.right_border_spot()
        hidden = len(corrections.excluded(self.existing["edges"], {"exclude": [square(x, z)]}))
        self.assertGreater(hidden, 5)
        drawn = drawn_bundle(self.existing, [(9000.0 + i, 9000.0) for i in range(8)])
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway",
                                                  areas=[square(x, z)], drawn=drawn))
        # Auto-merge on, a passing gate or not: an edit is one person's opinion
        # about the evidence, and a machine does not merge those.
        service._policy["gate"]["auto_merge"] = True
        forge = FakeForge(merges=True)
        ok, _ = run(self.context(service, forge))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(forge.merged, [])
        branch, title, body, draft = forge.upserts[0]
        self.assertEqual(branch, "edit/deep-forest-raceway")
        self.assertIn("(editor)", title)
        self.assertFalse(draft, self.log.getvalue())
        self.assertIn("The bundle is not touched", body)
        self.assertIn("the pit wall, recorded as the right-hand border", body)
        self.assertIn(f"keep {hidden} surveyed records out", body)
        self.assertIn("border drawn in: 8 m", body)

        # Everything the edit says is in the corrections, beside the bundle.
        pushed = json.loads(self.origin_has(branch, "corrections/deep-forest-raceway.json"))
        self.assertEqual(pushed["exclude"][0]["id"], "a1")
        self.assertEqual(len(pushed["draw"]), 8)
        self.assertTrue(all(DRAWN in record["votes"]["edge"] for record in pushed["draw"]))

        # The person deciding gets to look at it, and is told where it stands.
        self.assertEqual(service.merge_requests[0]["status"], "awaiting_review")
        self.assertEqual(service.merge_requests[0]["branch"], branch)
        candidate, pr_url = service.candidates[DEEP_FOREST]
        self.assertEqual(service.edit_reports, [("edt_1", "pr_open", "", pr_url)])
        self.assertEqual(service.published, [])
        # And what they look at has the excluded stretch taken out of it.
        untouched = sync_job.compile_geometry(self.existing, sync_job.smooth_borders(service.policy()))
        self.assertLess(candidate["coverage"]["R"]["surveyed_m"], untouched["coverage"]["R"]["surveyed_m"])
        self.assertEqual(service.runs[-1]["detail"]["edits"][0]["action"], "pull_request")

    def test_an_edit_never_touches_the_bundle_so_the_app_still_takes_it(self) -> None:
        # Production, 2026-09-21. The first two edits ever merged put their
        # drawn records in the bundle, under `drawn-…`. The bundle is what the
        # datalogger imports, and its validator takes a source id to be hex:
        # it refused both circuits whole. main went red on "the app still
        # accepts what we ship", and the pack shipped them anyway.
        x, z = self.right_border_spot()
        drawn = drawn_bundle(self.existing, [(9000.0 + i, 9000.0) for i in range(8)])
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway",
                                                  areas=[square(x, z)], drawn=drawn))
        run(self.context(service, FakeForge()))
        branch = "edit/deep-forest-raceway"
        changed = subprocess.run(["git", "diff", "--name-only", "main", branch], cwd=self.origin,
                                 capture_output=True, text=True, check=True).stdout.split()
        # The corrections, and nothing else. Never the bundle — and no longer
        # index.json, which names each circuit's corrections since #101 and
        # which an edit's pull request rewrote for that reason, so that two
        # edits met there and every merge put the rest in conflict. It learns
        # of the file when it is rebuilt on main, once the edit is merged.
        self.assertEqual(changed, ["corrections/deep-forest-raceway.json"])
        self.assertFalse([name for name in changed if name.startswith("tracks/")])
        self.assertEqual(self.origin_has(branch, "index.json"), self.origin_has("main", "index.json"))
        self.assertNotIn("drawn-", self.origin_has(branch, "tracks/deep-forest-raceway.json"))
        # And what was drawn is on the map all the same.
        candidate, _ = service.candidates[DEEP_FOREST]
        untouched = sync_job.compile_geometry(self.existing, sync_job.smooth_borders(service.policy()))
        self.assertEqual(len(candidate["borders"]["R"]), len(
            sync_job.compile_geometry(sync_job.compile_input(self.existing, {}, {
                "exclude": [square(x, z)], "draw": drawn["edges"]}), None)["borders"]["R"]))
        self.assertNotEqual(candidate["borders"]["R"], untouched["borders"]["R"])

    def land(self, branch: str) -> None:
        """What a person pressing Merge on GitHub does."""
        git = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True)  # noqa: E731
        git("fetch", "-q", "origin", branch)
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-edit", f"origin/{branch}")
        git("push", "-q", "origin", "main")

    def test_a_merged_edit_is_published_with_its_corrections_and_reported_applied(self) -> None:
        x, z = self.right_border_spot()
        doc = edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)])
        service = self.service_with(doc)
        forge = FakeForge()
        run(self.context(service, forge))
        pr_url = forge.open["edit/deep-forest-raceway"]
        self.land("edit/deep-forest-raceway")
        forge.open.clear()
        forge.already_merged["edit/deep-forest-raceway"] = pr_url

        ok, _ = run(self.context(service, forge))
        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(service.edit_reports[-1][:2], ("edt_1", "applied"))
        self.assertEqual(len(forge.upserts), 1)  # no second pull request
        official_id, facts = service.published[-1]
        self.assertEqual((official_id, facts["pr_url"]), (DEEP_FOREST, pr_url))
        # What is published is the evidence with the correction applied …
        published = service.compiled[DEEP_FOREST]
        untouched = sync_job.compile_geometry(self.existing, sync_job.smooth_borders(service.policy()))
        self.assertLess(published["coverage"]["R"]["surveyed_m"], untouched["coverage"]["R"]["surveyed_m"])
        # … and a finished edit is not picked up again.
        self.assertEqual(service.open_edits(), [])
        # Main's index.json names the corrections file now, so the pack and
        # the site ship it. The pull request did not carry that line: the run
        # that found the edit merged rebuilt the index on main, before it did
        # anything else.
        index = json.loads(self.origin_has("main", "index.json"))
        row = next(c for c in index["configurations"] if c["official_id"] == DEEP_FOREST)
        self.assertEqual(row["bundle"]["corrections"], "corrections/deep-forest-raceway.json")
        self.assertEqual(index["counts"]["corrected"], 1)
        self.assertEqual(git_in(self.origin, "show", "--name-only", "--format=%s", "main").split("\n"),
                         [REBUILT, "", "index.json"])
        self.assertTrue(derived_files_are_current(self.origin))

    def test_an_edit_that_takes_the_corrections_away_carries_only_that(self) -> None:
        # The other way round: the one file an edit's pull request carries
        # may be a file it removes, and index.json stops naming it only once
        # that is merged and the index rebuilt.
        x, z = self.right_border_spot()
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)]))
        forge = FakeForge()
        run(self.context(service, forge))
        self.land("edit/deep-forest-raceway")
        forge.open.clear()
        run(self.context(service, forge))
        held = self.origin_has("main", "corrections/deep-forest-raceway.json")
        self.assertTrue(held)

        undo = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway",
                                               note="the pit wall is the track's edge after all",
                                               base=sync_job.text_digest(held)))
        ok, _ = run(self.context(undo, forge))
        self.assertTrue(ok, self.log.getvalue())
        branch = "edit/deep-forest-raceway"
        self.assertEqual(undo.edit_reports[-1][:2], ("edt_1", "pr_open"), self.log.getvalue())
        self.assertEqual(carried_by(self.origin, branch), ["corrections/deep-forest-raceway.json"])
        self.assertEqual(self.origin_has(branch, "corrections/deep-forest-raceway.json"), "")
        self.assertEqual(self.origin_has(branch, "index.json"), self.origin_has("main", "index.json"))

    def test_every_pull_request_reported_names_the_run_that_reported_it(self) -> None:
        # The service has always taken `job_run_id` with a merge request and
        # the job never sent it, so no pull request could be traced to a run.
        x, z = self.right_border_spot()
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)]))
        service.uploads = [upload_row("upl_1", DEEP_FOREST, "feedbeef", BOB)]
        service.bundles = {"upl_1": survey_subset(self.existing, "feedbeef")}
        ok, _ = run(self.context(service, FakeForge()))

        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(service.runs[0], {"id": "job_test", "open": True, "scope": ""})
        self.assertEqual([(m["branch"], m["job_run_id"]) for m in service.merge_requests],
                         [("sync/deep-forest-raceway", "job_test"), ("edit/deep-forest-raceway", "job_test")])

    def test_a_correction_outlives_the_next_upload_of_the_very_records_it_hides(self) -> None:
        # The reason corrections exist. A logger uploads its whole bundle on
        # every autosave; were the records deleted, this upload would restore
        # them. They were never deleted, and the area still keeps them out.
        x, z = self.right_border_spot()
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)]))
        forge = FakeForge()
        run(self.context(service, forge))
        self.land("edit/deep-forest-raceway")
        forge.open.clear()
        run(self.context(service, forge))
        corrected = service.compiled[DEEP_FOREST]["coverage"]["R"]["surveyed_m"]

        again = FakeService([upload_row("upl_9", DEEP_FOREST, "feedbeef", BOB)],
                            {"upl_9": survey_subset(self.existing, "feedbeef", every=1)})
        again._policy["gate"]["auto_merge"] = True
        ok, outcomes = run(self.context(again, FakeForge(merges=True)))
        self.assertTrue(ok, self.log.getvalue())
        self.assertEqual(outcomes[0].action, "merged", self.log.getvalue())
        self.assertAlmostEqual(again.compiled[DEEP_FOREST]["coverage"]["R"]["surveyed_m"], corrected, delta=1.0)

    def test_a_pull_request_closed_unmerged_closes_the_edit(self) -> None:
        x, z = self.right_border_spot()
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)]))
        forge = FakeForge()
        run(self.context(service, forge))
        forge.open.clear()  # somebody closed it

        run(self.context(service, forge))
        self.assertEqual(service.edit_reports[-1][:2], ("edt_1", "closed"))
        self.assertEqual(len(forge.upserts), 1)  # and it is not reopened every night

    def branch_head(self, branch: str) -> str:
        return subprocess.run(["git", "rev-parse", f"refs/heads/{branch}"], cwd=self.origin,
                              capture_output=True, text=True, check=True).stdout.strip()

    def test_a_waiting_pull_request_is_left_alone_while_main_stands_still(self) -> None:
        x, z = self.right_border_spot()
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)]))
        forge = FakeForge()
        run(self.context(service, forge))
        pushed = self.branch_head("edit/deep-forest-raceway")
        run(self.context(service, forge))
        # A quiet night leaves a pull request quiet: no push, no edit to it,
        # nothing said to the service that it has not been told.
        self.assertEqual(self.branch_head("edit/deep-forest-raceway"), pushed)
        self.assertEqual(len(forge.upserts), 1)
        self.assertEqual([r[1] for r in service.edit_reports], ["pr_open"])
        self.assertIn("up to date with main", self.log.getvalue())

    def test_a_waiting_pull_request_is_rebuilt_when_main_moves(self) -> None:
        # A survey's pull request is rebuilt from main on every run, and so is
        # an edit's: one left alone falls behind, and what it would publish —
        # the candidate an admin decides from — goes on describing a main that
        # is no longer there.
        x, z = self.right_border_spot()
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)]))
        forge = FakeForge()
        run(self.context(service, forge))
        branch = "edit/deep-forest-raceway"
        before = self.branch_head(branch)

        git = lambda *a: subprocess.run(["git", *a], cwd=self.repo, check=True, capture_output=True, text=True)  # noqa: E731
        git("checkout", "-q", "main")
        (self.repo / "NOTES.md").write_text("something else landed\n", encoding="utf-8")
        git("add", "NOTES.md")
        git("commit", "-q", "-m", "something else lands")
        git("push", "-q", "origin", "main")

        ok, _ = run(self.context(service, forge))
        self.assertTrue(ok, self.log.getvalue())
        self.assertIn("rebuilt on today's main", self.log.getvalue())
        self.assertNotEqual(self.branch_head(branch), before)
        # The same pull request, edited — not a second one.
        self.assertEqual([u[0] for u in forge.upserts], [branch, branch])
        self.assertEqual(len(set(forge.open.values())), 1)
        git("fetch", "-q", "origin")
        self.assertEqual(subprocess.run(["git", "merge-base", "--is-ancestor", "origin/main", f"origin/{branch}"],
                                        cwd=self.repo).returncode, 0)
        # Still the edit it was, and still somebody's to merge.
        pushed = json.loads(self.origin_has(branch, "corrections/deep-forest-raceway.json"))
        self.assertEqual(pushed["exclude"][0]["id"], "a1")
        self.assertEqual(service.edit_reports[-1][:2], ("edt_1", "pr_open"))
        self.assertEqual(forge.merged, [])

    def test_an_edit_started_from_other_corrections_is_stale(self) -> None:
        x, z = self.right_border_spot()
        doc = edit_document(DEEP_FOREST, "Deep Forest Raceway", areas=[square(x, z)], base="0" * 64)
        service = self.service_with(doc)
        forge = FakeForge()
        run(self.context(service, forge))
        self.assertEqual(service.edit_reports[-1][:2], ("edt_1", "stale"))
        self.assertEqual(forge.upserts, [])

    def test_a_forged_edit_is_refused_with_the_reason(self) -> None:
        forged = drawn_bundle(self.existing, [(9000.0 + i, 9000.0) for i in range(6)], source="20597c92fb01")
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", drawn=forged))
        forge = FakeForge()
        run(self.context(service, forge))
        edit_id, status, reason, _ = service.edit_reports[-1]
        self.assertEqual((edit_id, status), ("edt_1", "failed"))
        self.assertIn("may only add records under a drawn-", reason)
        self.assertEqual(forge.upserts, [])

    def test_a_circuits_own_answer_about_smoothing_beats_the_switch(self) -> None:
        if not sync_job.compiler_takes_smooth():
            self.skipTest("the installed compiler is from before it could smooth")
        service = self.service_with(edit_document(DEEP_FOREST, "Deep Forest Raceway", smooth=False,
                                                  note="this circuit's kerbs are better as recorded"))
        service._policy["compile"] = {"smooth_borders": True}
        run(self.context(service, FakeForge()))
        candidate, _ = service.candidates[DEEP_FOREST]
        self.assertIsNone(candidate["smoothing"])
        self.assertIs(sync_job.smoothing_for({"compile": {"smooth_borders": True}}, None), True)
        self.assertIs(sync_job.smoothing_for({"compile": {"smooth_borders": False}},
                                             {"compile": {"smooth_borders": True}}), True)


@unittest.skipUnless(os.environ.get("GT7_SYNC_TEST_URL") and os.environ.get("GT7_SYNC_SERVICE_KEY"),
                     "set GT7_SYNC_TEST_URL and GT7_SYNC_SERVICE_KEY to check the wire against a live service")
class ContractTests(unittest.TestCase):
    """Every request the job makes, made for real, against a service you point it at.

    Meant for a local `wrangler dev` of the sync service. It writes rows there
    — a job run, a merge request, a publication of a circuit called
    `sync-test` — so do not point it at the hosted one.
    """

    @classmethod
    def setUpClass(cls) -> None:
        cls.service = sync_job.Service(os.environ["GT7_SYNC_TEST_URL"], os.environ["GT7_SYNC_SERVICE_KEY"])

    def test_the_read_side_answers_in_the_shapes_the_job_reads(self) -> None:
        policy = self.service.policy()
        self.assertIn("manual_quorum", policy["policy"])
        self.assertIn("auto_merge", policy["gate"])
        self.assertIsInstance(self.service.sources(), dict)
        self.assertIsInstance(self.service.pending_uploads(), list)
        self.assertIsInstance(self.service.kind_decisions("sync-test"), list)
        self.assertIsInstance(self.service.layout_decisions("sync-test"), list)

    def test_the_write_side_accepts_what_the_job_sends(self) -> None:
        run_id = self.service.open_run()
        compiled = {"format": "gt7-datalogger-track-compiled", "version": 1,
                    "borders": {"L": [[[0, 0, None], [1, 0, None]]], "R": [[[0, 2, None], [1, 2, None]]]},
                    "finish": [0, 0, 0, 2], "centerline": [[[0, 1, None, 2], [1, 1, None, 2]]], "road": [],
                    "coverage": {"L": {"surveyed_m": 1, "gap_m": 0, "pct": 100, "closed": True},
                                 "R": {"surveyed_m": 1, "gap_m": 0, "pct": 100, "closed": True}, "road_pct": 100}}
        stored = self.service.put_compiled("sync-test", compiled)
        self.assertEqual(stored["r2_key"], "published/sync-test.json")
        waiting = self.service.put_candidate("sync-test", {**compiled, "finish_crossings": [{"x": 0, "z": 1}]},
                                             "https://example.invalid/pull/1")
        self.assertEqual(waiting["r2_key"], "candidates/sync-test.json")
        gate = evaluate_gate(gate_input(), SETTINGS)
        reply = self.service.report_merge_request(official_id="sync-test", pr_url="https://example.invalid/pull/1",
                                                  branch="sync/sync-test", accounts=1, new_metres=2,
                                                  kind_changes=0, gate=gate, status="awaiting_review",
                                                  job_run_id=run_id)
        self.assertIn("merge_request", reply)
        self.assertEqual(reply["merge_request"]["job_run_id"], run_id)
        published = self.service.publish("sync-test", {"track_name": "Sync Test", "slug": "sync-test",
                                                       "length_m": 2, "coverage": {"left": 100, "right": 100},
                                                       "closed": True, "contributors": 1, "runs": 1,
                                                       "latest_r2_key": stored["r2_key"],
                                                       "merge_status": "auto_merged"})
        self.assertEqual(published["track"]["official_id"], "sync-test")
        issue = self.service.raise_issue(type="gate_failed", official_id="sync-test",
                                         summary="contract test", detail={"failed": ["finish_crossings"]},
                                         trigger={"failed": ["finish_crossings"]})
        self.assertIn(issue["outcome"], ("raised", "already_open", "suppressed"))
        self.service.close_run(run_id, True, {"tracks_touched": 1, "prs_opened": 1, "auto_merged": 0,
                                              "awaiting_review": 1, "issues_raised": 1}, {"scope": "sync-test"})



class ActionsRunTests(unittest.TestCase):
    """The run reports which Actions run it is, so the service can link them."""

    def test_names_the_run_inside_actions(self) -> None:
        env = {"GITHUB_RUN_ID": "42", "GITHUB_REPOSITORY": "owner/repo",
               "GITHUB_SERVER_URL": "https://github.com", "GITHUB_EVENT_NAME": "workflow_dispatch"}
        with mock.patch.dict(os.environ, env):
            self.assertEqual(sync_job.actions_run(), {
                "github_run_id": "42",
                "github_run_url": "https://github.com/owner/repo/actions/runs/42",
                "github_event": "workflow_dispatch",
            })

    def test_says_nothing_outside_actions(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(sync_job.actions_run(), {})


if __name__ == "__main__":
    unittest.main(verbosity=1)
