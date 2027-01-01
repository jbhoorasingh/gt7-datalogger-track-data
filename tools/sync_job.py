"""Merge what the sync service collected, and publish it as pull requests.

The sync service (sync.gt7-datalogger.com) accepts survey bundles from
dataloggers and stores them; it never merges anything. This job is the other
half. Nightly, and on demand, it asks the service what is pending, merges each
circuit's uploads into the bundle this repository already holds with the same
rules `add_bundle.py` applies, compiles the geometry with the datalogger's own
compiler, judges the auto-merge gate, and opens one pull request per changed
circuit. Then it tells the service what became of every upload, so a
contributor's portal says `merged`, `held` or `rejected` with a reason they
can read, instead of `pending` for ever.

Why here and not in the service: the merge rules already exist in Python in
this repository, the datalogger runs the same ones, and GitHub is the source
of truth for track data. A Worker cannot run Python, and a second
implementation of the merge would be a second thing to keep honest.

The job is stateless on purpose. Every run starts from `main`, rebuilds the
`sync/<slug>` branch from every upload still pending for that circuit, and
force-pushes it; a pull request already open for the branch is updated rather
than duplicated. An upload is reported `merged` only when `main` already holds
everything it contributes — the merge produces no diff — which is true the run
after its pull request lands, whether the gate merged it or a person did.
Nothing has to remember which upload went into which pull request.

A pull request carries only what it is about: `sync/<slug>` commits
`tracks/<slug>.json` and nothing else. It used to commit `index.json` and
`signatures.json` too, rebuilt on the branch, and the totals at the top of
those files are a few lines every pull request rewrote — so the moment one
landed, every other open one conflicted. Rebuilding the open branches at the
start of each circuit's turn did not save them: the waiting pull requests hold
the oldest uploads, so they are rebuilt first, and a newer upload auto-merged
later in the same run stranded them again (2026-11-05: #98 and #107 rebuilt at
20:37 and 20:38 UTC, #117 merged at 20:38:19, both conflicted once more). So
the two derived files are rebuilt on `main` itself instead — by this job at the
start of every run and straight after each merge it makes, because a merge
made with `GITHUB_TOKEN` starts no workflow, and by `reindex.yml` on every push
to `main`, which is what a person's merge is (see `reindex_main`). Two pull
requests for different circuits then share no file and cannot conflict.

Two questions are held for a person rather than turned into a pull request,
because a pull request would be the wrong answer to them: a survey whose
confirmed layout disagrees with what `signatures.json` identifies (filing it
would put a circuit under the wrong name), and an update that would shrink
the published perimeter. Both raise an issue the admin resolves in the
service's panel, and both come back through the queue once resolved. Every
other gate failure opens the pull request anyway and raises a `gate_failed`
issue pointing at it: the survey may well be fine, and a person merging it is
the gate's own fallback.

Where the corroboration policy bites. A manual kind — wall, runoff, edge — is
one person's judgement, and the policy (spec §5) lets it decide a metre only
once `MANUAL_QUORUM` distinct accounts agree. The bundle format, though,
resolves `kind` from votes by its own rule; both validators insist the stored
`kind` matches, and the datalogger recomputes it on load and never trusts the
file. So the stored bundle keeps the format's own kinds and every vote, as
evidence, and the policy is applied to what is derived from it: the compiled
geometry the service publishes (a lone voter's wall is not drawn as a wall on
the map). The gate reports kinds that changed without quorum and does not
hold the merge for them: the map already leaves them out, and on a circuit
one account surveys, a second account to agree may never come. The
datalogger resolves kinds from the votes by the bundle format's rule, so in
the app a lone voter's mark does show. A metre where two manual kinds both reach
quorum is a `quorum_conflict` for the admin, whose decision comes back through
`GET /v1/kind-decisions` and is applied to the geometry on the next run.

    python tools/sync_job.py                        # every circuit with pending uploads
    python tools/sync_job.py --official-id 0457d4   # one configuration
    python tools/sync_job.py --dry-run              # fetch, merge, judge; write and report nothing
    python tools/sync_job.py --no-git               # write tracks/, open no pull request
    python tools/sync_job.py --publish-existing     # compile and publish every survey already here

Needs the service key in `GT7_SYNC_SERVICE_KEY`; the datalogger installed for
its compiler (`pip install "gt7-datalogger @ git+https://github.com/jbhoorasingh/gt7-datalogger@main#subdirectory=backend"`,
or `GT7_DATALOGGER_BACKEND=/path/to/gt7-datalogger/backend` from a checkout);
and, for pull requests, `git` and `gh` with `GH_TOKEN`. The service address
defaults to the hosted one and `GT7_SYNC_URL` overrides it.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
# A datalogger checkout stands in for an installed one, for runs on a laptop.
if os.environ.get("GT7_DATALOGGER_BACKEND"):
    sys.path.insert(0, os.environ["GT7_DATALOGGER_BACKEND"])
import canonical  # noqa: E402
import corrections as corrections_format  # noqa: E402
from add_bundle import merge_into  # noqa: E402
from build_index import configurations, slugify  # noqa: E402
from build_signatures import (  # noqa: E402
    CENTER_TOLERANCE_M,
    EXTENT_TOLERANCE,
    LENGTH_TOLERANCE,
    MIN_PATH_POINTS,
    box,
    heading_agreement,
)
from bundle_format import (  # noqa: E402
    AUTO_KINDS,
    KIND_ORDER,
    MANUAL_KINDS,
    edge_key,
    resolve_kind,
    validate_document,
)

ROOT = HERE.parent
DEFAULT_SERVICE = "https://sync.gt7-datalogger.com"
KEY_ENV = "GT7_SYNC_SERVICE_KEY"
URL_ENV = "GT7_SYNC_URL"
BRANCH_PREFIX = "sync/"
WORKFLOW = ".github/workflows/sync.yml"
USER_AGENT = "gt7-datalogger-track-data sync job (+https://github.com/jbhoorasingh/gt7-datalogger-track-data)"

# A hand-traced source: a contributor, never a quorum on its own.
DRAWN_PREFIX = "drawn-"

# How the compiled centre line is thinned for an issue's detail: enough to
# draw the shape beside the signature's line, not so much that one issue is
# a megabyte of coordinates.
LINE_POINTS = 200

# How far from the confirmed layout's line a surveyed record may lie and still
# be on that circuit. A wall across the widest run-off is nearer than this to
# the line; the nearest corner of any other circuit a logger could have been
# taken to is not. Every record of every survey in the repository lies within
# 40 m of its own circuit's line, so 60 has room on both sides.
ELSEWHERE_M = 60.0
# How much of a run has to lie beyond that before the run is read as driven
# somewhere else. A run on its own circuit has none; a run on a longer
# configuration of the same venue shares road with the confirmed one and has
# about half (53 % for Lago Maggiore's Full Course inside an East End survey);
# a run on another circuit has nearly all.
ELSEWHERE_RUN_FRACTION = 0.2

# Text the service shows the contributor. Written for them, not for a log.
REASON_AWAITING = "waiting for a person to review the pull request"

# The two files that follow the bundles. Committed on `main` and nowhere else:
# see `reindex_main`.
DERIVED_FILES = ["index.json", "signatures.json"]
# Everything the two builders read to make them.
DERIVED_INPUTS = ["catalog", "corrections", "tracks", "vendor"]
# How many times a rebuild of them is tried when `main` moves underneath it.
REINDEX_ATTEMPTS = 3
# Said in every pull request's body, for whoever expects the two files in the
# diff and wonders where they went.
DERIVED_NOTE = ("`index.json` and `signatures.json` are not in this pull request: they are rebuilt on "
                "`main` once it merges, so that no two pull requests share a file.")


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def actions_run() -> dict[str, str]:
    """Which GitHub Actions run this is, so the service's Jobs screen can link
    the run it was told about to the run GitHub shows. Empty outside Actions."""
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    if not run_id:
        return {}
    server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    return {
        "github_run_id": run_id,
        "github_run_url": f"{server}/{repository}/actions/runs/{run_id}" if repository else "",
        "github_event": os.environ.get("GITHUB_EVENT_NAME", ""),
    }


# ── the service, as the job talks to it ────────────────────────────────────


class ServiceError(RuntimeError):
    """The service said no. `status` and `code` are its error contract."""

    def __init__(self, status: int, code: str, reason: str) -> None:
        super().__init__(f"{status} {code}: {reason}")
        self.status = status
        self.code = code
        self.reason = reason


class Service:
    """Every call the job makes, under the job's key and nothing else.

    Standard-library HTTP, like the rest of this repository's tools: the job
    must run on a bare Python in CI and needs no session, no browser and no
    third-party client to talk to an endpoint that answers JSON.
    """

    def __init__(self, base: str, key: str, opener: Callable[..., Any] = urllib.request.urlopen) -> None:
        self.base = base.rstrip("/")
        self.key = key
        self.opener = opener

    def _request(self, method: str, path: str, body: Any = None,
                 params: dict[str, Any] | None = None, raw: bool = False) -> Any:
        query = {k: v for k, v in (params or {}).items() if v not in (None, "")}
        url = self.base + path + (f"?{urllib.parse.urlencode(query)}" if query else "")
        data = json.dumps(body).encode("utf-8") if body is not None else None
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Authorization", f"Bearer {self.key}")
        request.add_header("Accept", "application/json")
        request.add_header("User-Agent", USER_AGENT)
        if data is not None:
            request.add_header("Content-Type", "application/json")
        try:
            with self.opener(request, timeout=120) as response:
                text = response.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")
            try:
                doc = json.loads(detail)
                raise ServiceError(exc.code, str(doc.get("error", "")), str(doc.get("reason", ""))) from None
            except ValueError:
                raise ServiceError(exc.code, "http_error", detail[:200]) from None
        if raw:
            return text
        return json.loads(text) if text else {}

    # -- reading --

    def policy(self) -> dict[str, Any]:
        return self._request("GET", "/v1/policy")

    def pending_uploads(self, official_id: str = "") -> list[dict[str, Any]]:
        """The whole queue, oldest first, however many pages it is."""
        uploads: list[dict[str, Any]] = []
        since = ""
        while True:
            page = self._request("GET", "/v1/tracks/uploads",
                                 params={"limit": 200, "official_id": official_id, "since": since})
            uploads.extend(page.get("uploads", []))
            since = page.get("next_since") or ""
            if not since:
                return uploads

    def fetch_bundle(self, upload: dict[str, Any]) -> dict[str, Any]:
        text = self._request("GET", f"/v1/tracks/uploads/{upload['id']}/bundle", raw=True)
        return json.loads(text)

    def sources(self) -> dict[str, str]:
        """Every installation's account: what corroboration counts by."""
        out: dict[str, str] = {}
        cursor = ""
        while True:
            page = self._request("GET", "/v1/sources", params={"limit": 200, "cursor": cursor})
            for row in page.get("sources", []):
                out[str(row["source_id"])] = str(row["user_id"])
            cursor = page.get("cursor") or ""
            if not cursor:
                return out

    def kind_decisions(self, official_id: str) -> list[dict[str, Any]]:
        page = self._request("GET", "/v1/kind-decisions", params={"official_id": official_id, "limit": 200})
        return list(page.get("decisions", []))

    def layout_decisions(self, official_id: str) -> list[dict[str, Any]]:
        page = self._request("GET", "/v1/layout-decisions", params={"official_id": official_id, "limit": 200})
        return list(page.get("decisions", []))

    def coverage_decisions(self, official_id: str) -> list[dict[str, Any]]:
        page = self._request("GET", "/v1/coverage-decisions", params={"official_id": official_id, "limit": 200})
        return list(page.get("decisions", []))

    def merge_approvals(self, official_id: str) -> list[dict[str, Any]]:
        """The pull requests an administrator approved from the issue queue.

        A service from before approvals were offered answers 404; that is no
        approvals, not a failed run."""
        try:
            page = self._request("GET", "/v1/merge-approvals", params={"official_id": official_id, "limit": 200})
        except ServiceError as error:
            if error.status == 404:
                return []
            raise
        return list(page.get("decisions", []))

    # -- reporting --

    def open_run(self, scope: str = "") -> str:
        reply = self._request("POST", "/v1/job/runs",
                              body={"started_at": now_iso(), "detail": {"scope": scope or "all", **actions_run()}})
        return str(reply["run"]["id"])

    def close_run(self, run_id: str, ok: bool, counters: dict[str, int], detail: dict[str, Any]) -> None:
        self._request("POST", "/v1/job/runs",
                      body={"id": run_id, "finished_at": now_iso(), "ok": ok, **counters,
                            "detail": {**actions_run(), **detail}})

    def report_status(self, upload_id: str, status: str, reason: str = "", pr_url: str = "") -> None:
        body: dict[str, Any] = {"status": status, "reason": reason[:500]}
        if pr_url:
            body["pr_url"] = pr_url
        self._request("POST", f"/v1/tracks/uploads/{upload_id}/status", body=body)

    def report_merge_request(self, **fields: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/merge-requests", body=fields)

    def raise_issue(self, **fields: Any) -> dict[str, Any]:
        return self._request("POST", "/v1/issues", body=fields)

    def put_compiled(self, official_id: str, compiled: dict[str, Any]) -> dict[str, Any]:
        return self._request("PUT", f"/v1/tracks/{official_id}/compiled", body=compiled)

    def put_candidate(self, official_id: str, compiled: dict[str, Any], pr_url: str) -> dict[str, Any]:
        return self._request("PUT", f"/v1/tracks/{official_id}/candidate", body=compiled,
                             params={"pr_url": pr_url})

    def publish(self, official_id: str, facts: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", f"/v1/tracks/{official_id}/published", body=facts)

    def waiting_merge_requests(self, official_id: str = "") -> list[dict[str, Any]]:
        """The pull requests the service still believes are waiting. One from
        before it could be asked has no such route, and nothing to say."""
        try:
            reply = self._request("GET", "/v1/merge-requests", params={"official_id": official_id})
        except ServiceError as exc:
            if exc.status in (404, 405):
                return []
            raise
        return list(reply.get("merge_requests", []))

    def settle_merge_request(self, merge_request_id: str, status: str, pr_state: str) -> dict[str, Any]:
        return self._request("POST", f"/v1/merge-requests/{merge_request_id}/status",
                             body={"status": status, "pr_state": pr_state})

    def open_edits(self, official_id: str = "") -> list[dict[str, Any]]:
        """Edits an administrator made that are not finished with: waiting to
        become a pull request, or waiting for theirs to be merged. A service
        from before the editor existed has no such route and no edits."""
        try:
            return list(self._request("GET", "/v1/edits", params={"official_id": official_id}).get("edits", []))
        except ServiceError as exc:
            if exc.status == 404:
                return []
            raise

    def fetch_edit(self, edit_id: str) -> dict[str, Any]:
        return json.loads(self._request("GET", f"/v1/edits/{edit_id}/document", raw=True))

    def report_edit(self, edit_id: str, status: str, reason: str = "", pr_url: str = "") -> None:
        body: dict[str, Any] = {"status": status, "reason": reason[:500]}
        if pr_url:
            body["pr_url"] = pr_url
        self._request("POST", f"/v1/edits/{edit_id}/status", body=body)


# ── the corroboration policy (spec §5) ─────────────────────────────────────


def corroborate(votes: dict[str, dict[str, list[int]]], source_to_account: dict[str, str],
                quorum: int) -> dict[str, Any]:
    """The kind one metre publishes as, given its votes and who owns each source.

    Only the manual kinds that reached quorum, plus the whole inferred tier,
    are allowed into the resolution; the answer is then the format's own
    `resolve_kind` over that filtered set, so a metre the policy does not
    change resolves exactly as it would have. Distinctness is counted per
    account, not per source id, because source ids are free and accounts are
    not; every drawn source together counts as one contributor and never as a
    quorum on its own; a source bound to no account is evidence, not a voice.
    """
    wanted = max(1, int(quorum)) if isinstance(quorum, (int, float)) and math.isfinite(quorum) else 1

    evidence: list[dict[str, Any]] = []
    for kind in MANUAL_KINDS:
        bucket = votes.get(kind)
        if not bucket:
            continue
        sources = sorted(bucket)
        accounts: set[str] = set()
        unmapped: list[str] = []
        drawn = False
        for source in sources:
            if source.startswith(DRAWN_PREFIX):
                drawn = True
                continue
            account = source_to_account.get(source)
            if account is None:
                unmapped.append(source)
            else:
                accounts.add(account)
        contributors = len(accounts) + (1 if drawn else 0)
        evidence.append({
            "kind": kind,
            "sources": sources,
            "accounts": sorted(accounts),
            "drawn": drawn,
            "unmapped": unmapped,
            "contributors": contributors,
            "quorum": len(accounts) >= 1 and contributors >= wanted,
        })

    allowed: dict[str, dict[str, list[int]]] = {}
    corroborated: list[str] = []
    pending: list[str] = []
    for item in evidence:
        if item["quorum"]:
            corroborated.append(item["kind"])
            allowed[item["kind"]] = votes[item["kind"]]
        else:
            pending.append(item["kind"])
    for kind in AUTO_KINDS:
        if votes.get(kind):
            allowed[kind] = votes[kind]

    kind = resolve_kind(allowed)
    return {
        "kind": kind,
        "tier": "manual" if kind in MANUAL_KINDS else "inferred",
        "pending": pending,
        "corroborated": corroborated,
        "evidence": evidence,
    }


def cell_of(edge: dict[str, Any]) -> tuple[int, int, str]:
    return edge_key(edge)


def policy_kinds(doc: dict[str, Any], accounts: dict[str, str], quorum: int,
                 decisions: dict[tuple[int, int, str], str] | None = None) -> dict[str, Any]:
    """Every metre's published kind under the policy, and what the policy noticed.

    Returns `kinds` (cell → kind), `pending` (cells with a manual kind waiting
    for quorum), `conflicts` (cells where two manual kinds both reached it)
    and `decided` (cells an admin's decision settled). A decision wins over
    everything: it is the answer to the conflict the job raised.
    """
    decisions = decisions or {}
    kinds: dict[tuple[int, int, str], str] = {}
    pending: list[tuple[int, int, str]] = []
    conflicts: list[dict[str, Any]] = []
    decided: list[tuple[int, int, str]] = []
    for edge in doc.get("edges", []):
        cell = cell_of(edge)
        verdict = corroborate(edge.get("votes", {}), accounts, quorum)
        kind = verdict["kind"]
        if cell in decisions and decisions[cell] in KIND_ORDER:
            kind = decisions[cell]
            decided.append(cell)
        elif len(verdict["corroborated"]) > 1:
            conflicts.append({
                "side": edge["side"], "x": edge["x"], "z": edge["z"],
                "kinds": list(verdict["corroborated"]),
                "evidence": verdict["evidence"],
            })
        if verdict["pending"]:
            pending.append(cell)
        kinds[cell] = kind
    return {"kinds": kinds, "pending": pending, "conflicts": conflicts, "decided": decided}


def publishable_copy(doc: dict[str, Any], kinds: dict[tuple[int, int, str], str]) -> dict[str, Any]:
    """The document the compiler sees: the policy's kinds, everything else as stored.

    Never written to disk. Both validators would refuse it, rightly — its
    kinds do not follow from its votes — and it exists only so the geometry
    the service publishes draws what the policy decided.
    """
    out = copy.deepcopy(doc)
    for edge in out.get("edges", []):
        edge["kind"] = kinds.get(cell_of(edge), edge.get("kind", "auto"))
    return out


def compile_input(doc: dict[str, Any], kinds: dict[tuple[int, int, str], str],
                  corrected: dict[str, Any] | None) -> dict[str, Any]:
    """The document the compiler sees: the policy's kinds, and nothing a
    correction keeps out.

    Both are judgements about the evidence and neither is made to it. The
    bundle in tracks/ keeps every record and every vote; `corrections/` says
    which records the map should not draw (see `corrections.py` for why a
    deletion cannot simply be a deletion), and this is the one place the two
    meet. Never written to disk.
    """
    return corrections_format.apply(publishable_copy(doc, kinds), corrected)


def with_authored(compiled: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    """The compiled geometry with the bundle's corners, sections and sector
    boundaries riding along.

    The compiler draws what was surveyed and knows nothing of what was
    authored: where somebody marked each apex and what they called it. Those
    live in the bundle, are kept through a merge rather than recomputed, and
    are corrected here by pull request — so the bundle on `main` is the one
    authority for them, and the service, which only ever sees the compiled
    document, has no other way to learn them. They are copied rather than
    compiled: the service draws a corner at its apex and prints its name.

    A copy, so the geometry the gate measured is the geometry it measured.
    """
    out = dict(compiled)
    out["corners"] = copy.deepcopy(doc.get("corners") or [])
    out["sections"] = copy.deepcopy(doc.get("sections") or [])
    out["sectors"] = copy.deepcopy(doc.get("sectors") or [])
    return out


def candidate_document(compiled: dict[str, Any], doc: dict[str, Any]) -> dict[str, Any]:
    """What a pull request left waiting would publish, for the admin deciding on it.

    The compiled geometry with the bundle's corners and sections, as it would
    be published, and one thing more: the finish crossings as they were
    recorded. The gate judges how far apart they are, the compiled document
    carries only the line averaged through them, and a person asked to
    overrule "spread 14 m" needs to see whether that is across the road or
    along it.
    """
    out = with_authored(compiled, doc)
    out["finish_crossings"] = copy.deepcopy(doc.get("finish_crossings") or [])
    return out


def send_candidate(ctx: Context, official_id: str, compiled: dict[str, Any],
                   doc: dict[str, Any], pr_url: str) -> None:
    """Hand the service the geometry of a pull request nobody has merged yet.

    An aid to whoever reviews it, and nothing the merge depends on: a service
    that predates the endpoint answers 404, and one that is having a bad
    minute answers worse, and neither is a reason to fail a run whose pull
    request is open and whose uploads are accounted for. It says so and goes on.
    """
    try:
        ctx.service.put_candidate(official_id, candidate_document(compiled, doc), pr_url)
    except ServiceError as exc:
        ctx.log(f"  the service did not take the pull request's geometry ({exc}); nothing else depends on it")


def stored_kinds(doc: dict[str, Any] | None) -> dict[tuple[int, int, str], str]:
    """The format's own kinds, as the file on disk carries them."""
    if not doc:
        return {}
    return {cell_of(e): resolve_kind(e.get("votes", {})) for e in doc.get("edges", [])}


def kind_changes(before: dict[str, Any] | None, after: dict[str, Any],
                 accounts: dict[str, str], quorum: int) -> list[dict[str, Any]]:
    """Metres whose stored kind this merge changes, and whether the policy agrees.

    A change to an inferred kind is always corroborated — it is physics. A
    change to a manual kind is corroborated only when the policy would decide
    that kind too, which is what stops one person's wall auto-merging.
    """
    was = stored_kinds(before)
    if not was:
        return []
    by_cell = {cell_of(e): e for e in after.get("edges", [])}
    changes: list[dict[str, Any]] = []
    for cell, edge in by_cell.items():
        old = was.get(cell)
        new = resolve_kind(edge.get("votes", {}))
        if old is None or old == new:
            continue
        corroborated = new in AUTO_KINDS or corroborate(edge.get("votes", {}), accounts, quorum)["kind"] == new
        changes.append({"side": edge["side"], "x": edge["x"], "z": edge["z"],
                        "from": old, "to": new, "corroborated": corroborated})
    return changes


def new_metres(before: dict[str, Any] | None, after: dict[str, Any]) -> int:
    had = {cell_of(e) for e in (before or {}).get("edges", [])}
    return sum(1 for e in after.get("edges", []) if cell_of(e) not in had)


# ── which layout the survey is of ──────────────────────────────────────────


def centreline_length(compiled: dict[str, Any] | None) -> float | None:
    """How far a car drives round the compiled centre line, or None without one."""
    if not compiled:
        return None
    total = 0.0
    seen = False
    for run in compiled.get("centerline") or []:
        for a, b in zip(run, run[1:]):
            total += math.hypot(b[0] - a[0], b[1] - a[1])
            seen = True
    return total if seen else None


def _box_matches(sig: dict[str, float], row: dict[str, Any]) -> bool:
    for lo, hi in (("min_x", "max_x"), ("min_z", "max_z")):
        if abs((sig[lo] + sig[hi]) / 2 - (row[lo] + row[hi]) / 2) > CENTER_TOLERANCE_M:
            return False
        extent, row_extent = sig[hi] - sig[lo], row[hi] - row[lo]
        if row_extent > 0 and abs(extent - row_extent) / row_extent > EXTENT_TOLERANCE:
            return False
    return True


def identify_layout(doc: dict[str, Any], compiled: dict[str, Any] | None,
                    signatures: dict[str, Any]) -> dict[str, Any]:
    """What `signatures.json` says this survey is of, walked in driving order.

    A signature row is a box, a length and a racing line in travel order, and
    a forward row carries its reverse twin. The box says which venue and
    configuration family; the length narrows it when a compiled centre line
    is there to measure; the survey's own recorded headings against the row's
    line say which way round — which is the one thing that tells a layout from
    its reverse. The question asked is whether the contributor's confirmed
    layout is among the readings the geometry supports, because two
    configurations of one venue can share a box entirely and the honest answer
    then is "either", not a coin toss.
    """
    claimed = str(((doc.get("meta") or {}).get("official") or {}).get("official_id", ""))
    edges = doc.get("edges", [])
    if not edges:
        return {"agrees": False, "signature_official_id": "", "candidates": [], "reason": "no edges"}
    sig = box(edges)
    length = centreline_length(compiled)

    rows = list(signatures.get("signatures", []))
    by_box = [row for row in rows if _box_matches(sig, row)]
    by_length = [row for row in by_box
                 if length is None or row.get("length_m", 0) <= 0
                 or abs(length - row["length_m"]) / row["length_m"] <= LENGTH_TOLERANCE]
    candidates = by_length or by_box

    readings: list[dict[str, Any]] = []
    for row in candidates:
        path = [tuple(p) for p in (row.get("path") or [])]
        twin = (row.get("reverse") or {}).get("official_id", "")
        if len(path) >= MIN_PATH_POINTS:
            agree, disagree = heading_agreement(edges, path)
            official_id = twin if (disagree > agree and twin) else row["official_id"]
            readings.append({"official_id": official_id, "row": row["official_id"],
                             "agree": agree, "disagree": disagree,
                             "signature_line": path})
        else:
            # No line to read direction from: the row and its twin are both
            # possible, and the geometry cannot say which.
            for official_id in (row["official_id"], twin):
                if official_id:
                    readings.append({"official_id": official_id, "row": row["official_id"],
                                     "agree": 0, "disagree": 0, "signature_line": []})

    consistent = [r for r in readings if r["official_id"] == claimed]
    best = max(readings, key=lambda r: (r["agree"] - r["disagree"], r["agree"]), default=None)
    chosen = consistent[0] if consistent else best
    return {
        # True: the geometry supports the confirmed layout. False: it supports
        # another. None: no signature describes this venue at all, which is a
        # first survey for a person to read, not a survey filed under the
        # wrong name — the gate reports it and the pull request waits.
        "agrees": True if consistent else (False if readings else None),
        "contributor_official_id": claimed,
        "signature_official_id": chosen["official_id"] if chosen else "",
        "candidates": sorted({r["official_id"] for r in readings}),
        "heading_agree": chosen["agree"] if chosen else 0,
        "heading_disagree": chosen["disagree"] if chosen else 0,
        "signature_line": [[float(x), float(z)] for x, z in chosen["signature_line"]] if chosen else [],
        "length_m": round(length, 1) if length is not None else None,
        "box": sig,
    }


def thinned(line: list[Any], points: int = LINE_POINTS) -> list[Any]:
    """`line` at no more than `points` points, taken evenly along all of it.

    Thinned and never cut short: the first 200 points of a 300-point lap are
    two thirds of a circuit, drawn as an open squiggle nobody recognises —
    which is what the signature's side of a `layout_mismatch` used to show for
    every circuit longer than four kilometres.
    """
    if len(line) <= points:
        return list(line)
    step = len(line) / points
    return [line[int(i * step)] for i in range(points)]


def contributor_line(compiled: dict[str, Any] | None, points: int = LINE_POINTS) -> list[list[float]]:
    """The compiled centre line, thinned, for an issue a person will look at."""
    if not compiled:
        return []
    line: list[list[float]] = []
    for run in compiled.get("centerline") or []:
        line.extend([round(float(p[0]), 1), round(float(p[1]), 1)] for p in run)
    return thinned(line, points)


# ── runs driven somewhere else ─────────────────────────────────────────────


def _signature_row(signatures: dict[str, Any], official_id: str) -> dict[str, Any] | None:
    """The row describing `official_id`'s road: its own, or its forward twin's."""
    for row in signatures.get("signatures", []):
        if row.get("official_id") == official_id or (row.get("reverse") or {}).get("official_id") == official_id:
            return row
    return None


def _beyond(path: list[Any], reach: float) -> Callable[[dict[str, Any]], bool]:
    """A test for "this point is further than `reach` from every point of `path`"."""
    grid: dict[tuple[int, int], list[tuple[float, float]]] = {}
    for px, pz in path:
        grid.setdefault((math.floor(px / reach), math.floor(pz / reach)), []).append((px, pz))

    def beyond(point: dict[str, Any]) -> bool:
        x, z = point["x"], point["z"]
        cx, cz = math.floor(x / reach), math.floor(z / reach)
        return not any(math.hypot(px - x, pz - z) <= reach
                       for a in (-1, 0, 1) for b in (-1, 0, 1)
                       for px, pz in grid.get((cx + a, cz + b), ()))
    return beyond


def runs_elsewhere(doc: dict[str, Any], signatures: dict[str, Any]) -> dict[str, Any] | None:
    """The runs of a survey that were not driven on the circuit it names.

    A logger that is not told the circuit changed keeps surveying into the
    file it has open, and the upload that arrives is one circuit's survey with
    another circuit's laps inside it. Read whole, such a file has the box of
    neither: Blue Moon Bay with three runs of Watkins Glen in it is as wide as
    the one and as tall as the other, which is the box of Sardegna, and that
    is what the administrator was shown — a circuit nobody drove.

    So the survey is read a run at a time against the line of the layout it
    confirms. A run most of whose records lie on that line is the survey; a
    run with more than `ELSEWHERE_RUN_FRACTION` of them beyond `ELSEWHERE_M`
    was driven somewhere else, and is returned whole — the stretch it shares
    with the confirmed layout included, because a run on a longer
    configuration leaves the junction's kerbs behind as well.

    None when there is nothing to say: the layout has no line to measure
    against, every run is on it, or no run is — a survey that is entirely
    somewhere else is an ordinary wrong name, and `identify_layout` reads it.
    """
    claimed = str(((doc.get("meta") or {}).get("official") or {}).get("official_id", ""))
    row = _signature_row(signatures, claimed)
    path = (row or {}).get("path") or []
    edges = doc.get("edges", [])
    if len(path) < MIN_PATH_POINTS or not edges:
        return None
    beyond = _beyond(path, ELSEWHERE_M)

    by_run: dict[Any, list[dict[str, Any]]] = {}
    for edge in edges:
        by_run.setdefault(edge.get("run"), []).append(edge)
    away = sorted((run for run, records in by_run.items()
                   if sum(1 for e in records if beyond(e)) > ELSEWHERE_RUN_FRACTION * len(records)),
                  key=lambda run: (run is None, run))
    if not away or len(away) == len(by_run):
        return None

    kept = copy.deepcopy(doc)
    kept["edges"] = [e for e in kept["edges"] if e.get("run") not in away]
    # A finish line crossed on the other circuit is not this one's finish line.
    crossings = kept.get("finish_crossings") or []
    kept["finish_crossings"] = [c for c in crossings if not beyond(c)]
    elsewhere = copy.deepcopy(doc)
    elsewhere["edges"] = [e for e in elsewhere["edges"] if e.get("run") in away]
    return {
        "runs": away,
        "edges": len(elsewhere["edges"]),
        "crossings": len(crossings) - len(kept["finish_crossings"]),
        # The survey without them: what is merged once a person has agreed.
        # `meta` still counts every run the logger drove; which source drove
        # which is not recorded, so the count is left as the logger wrote it.
        "kept": kept,
        # Only they, under the same name: what `identify_layout` is asked
        # about, to say where they were driven.
        "elsewhere": elsewhere,
    }


# ── the auto-merge gate (spec §6) ──────────────────────────────────────────


def crossing_spread(crossings: list[dict[str, Any]]) -> float | None:
    """The greatest distance between any two crossings: a diameter, not a
    distance from a mean, because the ends are what say whether the finish
    line was found twice or approximated once."""
    if len(crossings) < 2:
        return 0.0
    worst = 0.0
    for i, a in enumerate(crossings):
        for b in crossings[i + 1:]:
            try:
                d = math.hypot(a["x"] - b["x"], a["z"] - b["z"])
            except (KeyError, TypeError):
                return None
            if not math.isfinite(d):
                return None
            worst = max(worst, d)
    return worst


def along_line_spread(crossings: list[dict[str, Any]]) -> float | None:
    """The spread of the crossings along the direction of travel only.

    Not the rule — the gate measures the Euclidean diameter, as the spec and
    the service's reference implementation do — but printed beside it, because
    on every survey this repository holds the two disagree by an order of
    magnitude: a car crosses the finish line at a different place across the
    road each lap (10–15 m of spread), while where it crosses along the road
    agrees to a metre or two. A reviewer reading "12.8 m" deserves to see
    "0.6 m along the line" next to it before deciding what the figure means.
    """
    if len(crossings) < 2:
        return 0.0
    try:
        hx = sum(float(c["hx"]) for c in crossings) / len(crossings)
        hz = sum(float(c["hz"]) for c in crossings) / len(crossings)
        norm = math.hypot(hx, hz)
        if norm == 0:
            return None
        along = [float(c["x"]) * hx / norm + float(c["z"]) * hz / norm for c in crossings]
    except (KeyError, TypeError, ValueError):
        return None
    return max(along) - min(along)


def gate_coverage(compiled: dict[str, Any] | None) -> dict[str, dict[str, Any]] | None:
    if not compiled:
        return None
    cov = compiled.get("coverage") or {}
    gaps = compiled.get("gaps") or {}
    out: dict[str, dict[str, Any]] = {}
    for label, side in (("left", "L"), ("right", "R")):
        s = cov.get(side) or {}
        out[label] = {"pct": float(s.get("pct", 0) or 0), "closed": bool(s.get("closed")),
                      "gaps": len(gaps.get(side) or [])}
    return out


def _metres(value: float) -> str:
    return f"{round(value * 100) / 100:g} m"


def _percent(value: float) -> str:
    return f"{round(value * 10) / 10:g}%"


def _side_complete(side: dict[str, Any]) -> bool:
    return bool(side["closed"]) and side["gaps"] == 0 and side["pct"] >= 100


def _describe_side(side: dict[str, Any]) -> str:
    gaps = "1 gap" if side["gaps"] == 1 else f"{side['gaps']} gaps"
    return f"{_percent(side['pct'])}, {'closed' if side['closed'] else 'open'}, {gaps}"


def _line_moved(before: Any, after: Any) -> float | None:
    """How far a finish line's middle moved: None when there is no line after."""
    try:
        bx, bz = (before[0] + before[2]) / 2, (before[1] + before[3]) / 2
        ax, az = (after[0] + after[2]) / 2, (after[1] + after[3]) / 2
    except (IndexError, KeyError, TypeError):
        return None
    return math.hypot(ax - bx, az - bz)


def evaluate_gate(inp: dict[str, Any], settings: dict[str, Any]) -> dict[str, Any]:
    """Every criterion, whichever way it went, in the shape the service prints.

    Mirrors `src/domain/policy.ts` in the sync service, which is the reference
    implementation and the thing the admin panel renders these documents
    with. A criterion that cannot be evaluated fails rather than abstains: the
    cost of that is a pull request a human reads, and the cost of the other
    choice is an unreviewed regression.
    """
    min_crossings = max(1, int(settings.get("min_finish_crossings", 3)))
    max_spread = float(settings.get("crossing_spread_m", 5))
    require_full = bool(settings.get("require_full_coverage", True))
    criteria: list[dict[str, Any]] = []

    crossings = list(inp.get("crossings") or [])
    spread = crossing_spread(crossings)
    along = along_line_spread(crossings)
    spread_value = ("not a position" if spread is None else
                    _metres(spread) + (f" ({_metres(along)} along the line)" if along is not None else ""))
    # The crossings place the finish line, and they only have to prove it once.
    # A circuit that already publishes one keeps it unless an update moves it:
    # a survey that adds border somewhere else does not have to cross the line
    # again, and before this rule most updates waited for a person on exactly
    # that, with nothing on the map at stake.
    before_line = inp.get("previous_finish") if inp.get("published") else None
    if before_line:
        moved = _line_moved(before_line, inp.get("finish"))
        criteria.append({"id": "finish_crossings", "label": "Finish crossings", "pass": True,
                         "value": f"{len(crossings)}; not required, the published finish line stays",
                         "expected": f"at least {min_crossings} before the first finish line is published"})
        criteria.append({"id": "crossing_spread", "label": "Crossing spread", "pass": True,
                         "value": f"{spread_value}; not required, the published finish line stays",
                         "expected": f"within {_metres(max_spread)} before the first finish line is published"})
        criteria.append({"id": "finish_line_held", "label": "Finish line held",
                         "pass": moved is not None and moved <= max_spread,
                         "value": "no finish line after the merge" if moved is None
                         else f"moves {_metres(moved)}",
                         "expected": f"the published finish line moves no more than {_metres(max_spread)}"})
    else:
        criteria.append({"id": "finish_crossings", "label": "Finish crossings",
                         "pass": len(crossings) >= min_crossings,
                         "value": str(len(crossings)), "expected": f"at least {min_crossings}"})
        criteria.append({"id": "crossing_spread", "label": "Crossing spread",
                         "pass": spread is not None and spread <= max_spread,
                         "value": spread_value, "expected": f"within {_metres(max_spread)}"})

    contributor = str(inp.get("contributor_official_id", "")).strip()
    signature = str(inp.get("signature_official_id", "")).strip()
    accepted = inp.get("layout_accepted_at")
    if accepted:
        criteria.append({"id": "layout_agreement", "label": "Layout agreement", "pass": True,
                         "value": f"{contributor}, accepted by the administrator on {accepted}",
                         "expected": "the confirmed layout and the signature name the same configuration"})
    else:
        criteria.append({"id": "layout_agreement", "label": "Layout agreement",
                         "pass": contributor != "" and contributor == signature,
                         "value": (contributor or "neither side named a layout") if contributor == signature
                         else f"contributor {contributor or '(none)'}, signature {signature or '(none)'}",
                         "expected": "the confirmed layout and the signature name the same configuration"})

    coverage = inp["coverage"]
    if not inp.get("published"):
        complete = _side_complete(coverage["left"]) and _side_complete(coverage["right"])
        criteria.append({"id": "perimeter_complete", "label": "Perimeter complete",
                         "pass": complete or not require_full,
                         "value": f"left {_describe_side(coverage['left'])}; right {_describe_side(coverage['right'])}",
                         "expected": "both sides closed, 100%, no gaps" if require_full
                         else "not required on this deployment"})
    else:
        before = inp.get("previous_coverage")
        comparable = before is not None
        if comparable:
            lb, rb = before["left"]["pct"], before["right"]["pct"]
            la, ra = coverage["left"]["pct"], coverage["right"]["pct"]
        held = comparable and la >= lb and ra >= rb
        value = (f"left {_percent(lb)} → {_percent(la)}; right {_percent(rb)} → {_percent(ra)}"
                 if comparable else "no published coverage to compare against")
        # A loss a person accepted, for these uploads, through the queue: the
        # criterion passes with their decision on it, as the layout one does.
        accepted_coverage = inp.get("coverage_accepted_at")
        if accepted_coverage and not held:
            criteria.append({"id": "coverage_held", "label": "Coverage held", "pass": True,
                             "value": f"{value}, accepted by the administrator on {accepted_coverage}",
                             "expected": "neither side lower than what is published"})
        else:
            criteria.append({"id": "coverage_held", "label": "Coverage held", "pass": held,
                             "value": value,
                             "expected": "neither side lower than what is published"})

        changes = list(inp.get("kind_changes") or [])
        uncorroborated = [c for c in changes if not c["corroborated"]]
        first = uncorroborated[0] if uncorroborated else None
        # Information, not a condition. The geometry the service publishes is
        # compiled with `policy_kinds`, so a manual kind nobody else agrees
        # with is not drawn whatever the stored bundle says. Holding the merge
        # for it held nothing on the map, and on a circuit with one contributor,
        # which is most of them, the second account never comes. A real
        # disagreement between accounts is a `quorum_conflict` issue on its own.
        # The datalogger resolves kinds from the votes by the bundle format's
        # own rule, so there a lone account's mark does show.
        criteria.append({"id": "kind_changes", "label": "Kind changes", "pass": True,
                         "value": (f"{len(changes)} change{'' if len(changes) == 1 else 's'}, all corroborated"
                                   if not uncorroborated else
                                   f"{len(uncorroborated)} of {len(changes)} not corroborated, so not drawn"
                                   " on the published map"
                                   + (f" (first at ({first['x']:.1f}, {first['z']:.1f}) side {first['side']}: "
                                      f"{first['from']} → {first['to']})" if first else "")),
                         "expected": "information only: the published map applies the corroboration policy"})

    failed = [c["id"] for c in criteria if not c["pass"]]
    return {"pass": not failed, "mode": "update" if inp.get("published") else "first_publication",
            "criteria": criteria, "failed": failed}


# ── the repository: files, git, and the forge ──────────────────────────────


class Repository:
    """This checkout: the bundles, the derived files, and the checks."""

    def __init__(self, root: Path = ROOT, python: str = sys.executable) -> None:
        self.root = Path(root)
        self.python = python

    def catalog_configurations(self) -> list[dict[str, Any]]:
        return configurations(json.loads((self.root / "catalog" / "tracks.json").read_text(encoding="utf-8")))

    def signatures(self) -> dict[str, Any]:
        path = self.root / "signatures.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"signatures": []}

    def bundle_path(self, slug: str) -> Path:
        return self.root / "tracks" / f"{slug}.json"

    def read_bundle(self, slug: str) -> tuple[dict[str, Any] | None, str]:
        path = self.bundle_path(slug)
        if not path.exists():
            return None, ""
        text = path.read_text(encoding="utf-8")
        return validate_document(json.loads(text)), text

    def write_bundle(self, slug: str, doc: dict[str, Any]) -> Path:
        path = self.bundle_path(slug)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(canonical.dumps(doc), encoding="utf-8")
        return path

    def corrections_path(self, slug: str) -> Path:
        return self.root / corrections_format.DIRECTORY / f"{slug}.json"

    def read_corrections(self, slug: str) -> tuple[dict[str, Any] | None, str]:
        """This checkout's corrections for a circuit, and their text: the text
        is what an edit says it started from."""
        path = self.corrections_path(slug)
        if not path.exists():
            return None, ""
        text = path.read_text(encoding="utf-8")
        return corrections_format.validate(json.loads(text)), text

    def write_corrections(self, slug: str, doc: dict[str, Any]) -> Path | None:
        """Write them, or take the file away when they no longer say anything —
        a file of nothing is one more thing for a reviewer to open."""
        path = self.corrections_path(slug)
        if corrections_format.is_empty(doc):
            if path.exists():
                path.unlink()
                return path
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(corrections_format.dumps(doc), encoding="utf-8")
        return path

    def _tool(self, script: str, *args: str) -> tuple[bool, str]:
        # A tool that imports the app finds it where this job did: installed,
        # or in the checkout GT7_DATALOGGER_BACKEND names.
        env = dict(os.environ)
        backend = env.get("GT7_DATALOGGER_BACKEND")
        if backend:
            env["PYTHONPATH"] = os.pathsep.join(filter(None, [backend, env.get("PYTHONPATH", "")]))
        run = subprocess.run([self.python, str(self.root / "tools" / script), *args],
                             cwd=self.root, capture_output=True, text=True, env=env)
        return run.returncode == 0, (run.stdout + run.stderr).strip()

    def rebuild_derived(self) -> list[tuple[str, bool, str]]:
        """index.json and signatures.json follow the bundles; both are committed
        — on `main`, by `reindex_main`, and no longer on a pull request's
        branch, where they were the one thing every pull request had in common
        and so the one thing every pull request conflicted over."""
        return [("index.json rebuilt", *self._tool("build_index.py")),
                ("signatures.json rebuilt", *self._tool("build_signatures.py"))]

    def checks(self) -> list[tuple[str, bool, str]]:
        """What validate.yml would ask, asked here — a pull request opened with
        GITHUB_TOKEN does not start workflows, so the answers go in the body.

        Of the two derived files it asks whether they can be built, not
        whether the committed copies match. A branch does not carry them, so
        the copies in this checkout are main's and say nothing about the
        branch; what a branch can still do is break the build, and a pull
        request that would is a draft. `--verify` writes nothing, which
        matters as much as what it answers: a rebuilt index.json left in the
        working tree makes the next circuit's `git checkout -B` refuse to go,
        the moment main's copy has moved.
        """
        return [("every bundle is valid", *self._tool("validate.py")),
                ("index.json builds from these bundles", *self._tool("build_index.py", "--verify")),
                ("signatures.json builds from these bundles", *self._tool("build_signatures.py", "--verify")),
                # The bundle is what the datalogger imports, and this job
                # already has the app, for its compiler. validate.py is this
                # repository's opinion of a bundle; this is the app's, and the
                # two differed the day it mattered: a `drawn-` source id passed
                # the one, was refused by the other, and two circuits shipped
                # that no app would load. A pull request the app would refuse
                # is a draft, and says so.
                ("the app accepts every bundle unchanged", *self._tool("check_app_agrees.py"))]


class Git:
    """The few git operations the job needs, against this checkout."""

    def __init__(self, root: Path, runner: Callable[..., Any] = subprocess.run) -> None:
        self.root = Path(root)
        self.runner = runner

    def run(self, *args: str, check: bool = True) -> str:
        result = self.runner(["git", *args], cwd=self.root, capture_output=True, text=True)
        if check and result.returncode != 0:
            raise RuntimeError(f"git {' '.join(args)}: {result.stderr.strip() or result.stdout.strip()}")
        return result.stdout.strip()

    def prepare_branch(self, branch: str, base: str = "origin/main") -> None:
        """Start the branch again from the base, whatever it held before."""
        remote, _, ref = base.partition("/")
        self.run("fetch", remote, ref)
        self.run("checkout", "-B", branch, base)

    def checkout_detached(self, base: str = "origin/main") -> str:
        """The base as the remote has it now, checked out on no branch; the
        commit that is.

        Detached on purpose. The job never creates or moves a local `main`: a
        developer may run it from their own checkout, and their `main` is
        theirs to move.
        """
        remote, _, ref = base.partition("/")
        self.run("fetch", remote, ref)
        self.run("checkout", "-q", "--detach", base)
        return self.run("rev-parse", "HEAD")

    def differs(self, paths: list[str]) -> str:
        """What under these paths is not as the commit checked out has it —
        changed, staged or untracked — in `git status`'s words; nothing when
        they match."""
        return self.run("status", "--porcelain", "--", *paths)

    def restore(self, paths: list[str], check: bool = True) -> None:
        """Put these files back as the commit checked out has them — these
        and no others, staged or not. Never a `reset --hard`: whatever else
        is in this working tree is not this job's to throw away."""
        self.run("checkout", "HEAD", "--", *paths, check=check)

    def commit(self, paths: list[str], message: str) -> bool:
        """Stage and commit these paths and no others; False when they hold
        nothing new.

        Whatever else happens to be staged stays staged and stays out of the
        commit. A pull request carries one file, and the commit that rebuilds
        main's derived files carries those two; neither is the place for
        something a failed step, or a developer, left in the index.
        """
        self.run("add", "--", *paths)
        staged = self.runner(["git", "diff", "--cached", "--quiet", "--", *paths], cwd=self.root,
                             capture_output=True, text=True)
        if staged.returncode == 0:
            return False
        self.run("commit", "-q", "-m", message, "--", *paths)
        return True

    def commit_all(self, paths: list[str], message: str) -> bool:
        """Like `commit`, for paths that may not be there: an edit can take a
        corrections file away, or never have had one, and `git add` refuses a
        pathspec that matches nothing on disk or in the index."""
        known = [path for path in paths
                 if (self.root / path).exists()
                 or self.run("ls-files", "--", path, check=False)]
        return self.commit(known, message) if known else False

    def remote_is_current(self, branch: str, base: str = "origin/main", remote: str = "origin") -> bool:
        """Whether the branch on the remote already IS what was just committed
        here: the same tree, on top of today's base.

        Both halves matter. The same tree on an old base was, when every pull
        request here rewrote index.json, a pull request that conflicted the
        moment anything else landed. A branch carries only its own circuit's
        file now and no longer conflicts over that, but it is still rebuilt
        on today's base: what it would publish — the candidate an
        administrator decides from — is measured against main, and should be
        measured against the main that is there. And a new base with a
        different tree is a pull request that says something else. Anything
        that cannot be established is "no": pushing again is harmless, and not
        pushing a branch that needed it is how a pull request stays broken.
        """
        if self.runner(["git", "fetch", "-q", remote, branch], cwd=self.root,
                       capture_output=True, text=True).returncode != 0:
            return False
        theirs = self.run("rev-parse", "--verify", "-q", f"{remote}/{branch}^{{tree}}", check=False)
        ours = self.run("rev-parse", "HEAD^{tree}", check=False)
        if not theirs or theirs != ours:
            return False
        return self.runner(["git", "merge-base", "--is-ancestor", base, f"{remote}/{branch}"],
                           cwd=self.root, capture_output=True, text=True).returncode == 0

    def push_force(self, branch: str, remote: str = "origin") -> None:
        self.run("push", "--force", "-q", remote, branch)

    def push_head(self, ref: str = "main", remote: str = "origin") -> tuple[bool, str]:
        """Push the commit checked out to a branch on the remote; whether it
        was taken, and git's own words when it was not.

        An ordinary push and never a forced one. `push_force` is for the
        job's own branches, which nobody else writes to; this is for `main`,
        where a refusal means somebody else got there first and the answer is
        to start again from what they left, not to overwrite it.
        """
        result = self.runner(["git", "push", remote, f"HEAD:{ref}"], cwd=self.root,
                             capture_output=True, text=True)
        # Without git's advice to pull, which is a paragraph and not for a log.
        words = [line for line in (result.stderr or result.stdout).splitlines()
                 if line.strip() and not line.startswith("hint:")]
        return result.returncode == 0, "\n".join(words)

    def current_branch(self) -> str:
        return self.run("rev-parse", "--abbrev-ref", "HEAD")


class Forge:
    """GitHub, through `gh`: pull requests, merging, and asking workflows to run."""

    def __init__(self, runner: Callable[..., Any] = subprocess.run, root: Path = ROOT) -> None:
        self.runner = runner
        self.root = Path(root)

    def gh(self, *args: str, check: bool = True) -> str:
        result = self.runner(["gh", *args], cwd=self.root, capture_output=True, text=True)
        if check and result.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args)}: {result.stderr.strip() or result.stdout.strip()}")
        return result.stdout.strip()

    def open_pr_url(self, branch: str) -> str:
        return self.gh("pr", "list", "--head", branch, "--state", "open", "--json", "url",
                       "--jq", ".[0].url // empty", check=False)

    def merged_pr_url(self, branch: str) -> str:
        return self.gh("pr", "list", "--head", branch, "--state", "merged", "--json", "url",
                       "--jq", ".[0].url // empty", check=False)

    def pr_state(self, pr_url: str) -> str:
        """OPEN, MERGED or CLOSED, as GitHub has it — or nothing, when it could
        not be asked. By address and not by branch: `sync/<slug>` is the same
        branch every night, and last month's pull request had it too."""
        return self.gh("pr", "view", pr_url, "--json", "state", "--jq", ".state", check=False).strip().upper()

    def upsert(self, branch: str, title: str, body: str, draft: bool) -> str:
        body_file = self.root / ".git" / f"sync-{branch.replace('/', '-')}.md"
        body_file.write_text(body, encoding="utf-8")
        url = self.open_pr_url(branch)
        if url:
            self.gh("pr", "edit", branch, "--title", title, "--body-file", str(body_file))
            return url
        args = ["pr", "create", "--base", "main", "--head", branch, "--title", title,
                "--body-file", str(body_file)]
        if draft:
            args.append("--draft")
        return self.gh(*args)

    def merge(self, branch: str, attempts: int = 5, wait: Callable[[float], None] = time.sleep) -> bool:
        # Mergeability is computed asynchronously; a pull request created a
        # moment ago is not always mergeable yet.
        self.gh("pr", "ready", branch, check=False)
        for attempt in range(1, attempts + 1):
            if self.runner(["gh", "pr", "merge", branch, "--squash", "--delete-branch"],
                           cwd=self.root, capture_output=True, text=True).returncode == 0:
                return True
            if attempt < attempts:
                wait(10)
        return False

    def workflow_run(self, workflow: str) -> None:
        # A merge made with GITHUB_TOKEN starts no workflow, so the pack and the
        # site are asked for by name; workflow_dispatch is the documented
        # exception to that rule.
        self.gh("workflow", "run", workflow, "--ref", "main", check=False)


# ── the compiler ───────────────────────────────────────────────────────────


def _compiler() -> Any:
    try:
        from app.processing import track_compile
    except ImportError:  # pragma: no cover - the message is the test
        raise SystemExit(
            "This job needs the datalogger's compiler, which the repository's own tools do not:\n"
            '  pip install "gt7-datalogger @ git+https://github.com/jbhoorasingh/gt7-datalogger'
            '@main#subdirectory=backend"'
        ) from None
    return track_compile


def smooth_borders(policy: dict[str, Any]) -> bool | None:
    """What the administrator said about smoothing the published borders.

    `compile.smooth_borders` in the service's settings, served with the rest
    of the policy. None is a service from before the switch existed, which
    said nothing — and then the compiler does whatever it does by default,
    rather than this job inventing an answer on the administrator's behalf.
    Only a real boolean counts: a switch that read "off" as true would go on
    smoothing a map its owner had said not to.
    """
    value = (policy.get("compile") or {}).get("smooth_borders")
    return value if isinstance(value, bool) else None


def smoothing_for(policy: dict[str, Any], corrected: dict[str, Any] | None) -> bool | None:
    """Whether this circuit's borders are smoothed: its own answer, from its
    corrections, and the service-wide switch when it has none."""
    own = corrections_format.smooth_override(corrected)
    return own if own is not None else smooth_borders(policy)


def compiler_takes_smooth() -> bool:
    """Whether the installed compiler can be told. One from before it learned
    to smooth cannot, and does not smooth either."""
    import inspect

    return "smooth" in inspect.signature(_compiler().compile_bundle).parameters


def compile_geometry(doc: dict[str, Any], smooth: bool | None = None) -> dict[str, Any]:
    """The datalogger's own compiler, which this repository never re-implements.

    `smooth` is the administrator's answer (see `smooth_borders`). Every
    compile in a run gets the same one — a circuit's published geometry and
    its candidate above all, because "coverage held" compares the two, and a
    smoothed border is a fraction shorter than the same border as recorded.
    """
    compiler = _compiler()
    if smooth is None or not compiler_takes_smooth():
        return compiler.compile_bundle(doc)
    return compiler.compile_bundle(doc, smooth=smooth)


# ── main's derived files ───────────────────────────────────────────────────
#
# index.json and signatures.json are built from the bundles, the catalog and
# the vendored captures. They are committed all the same, because people, the
# local tools and the landing page (which prints the totals from main's
# index.json) read them without building anything — but committed on `main`
# only. A pull request used to carry its own rebuild of both, and the totals
# at the top of each are a few lines every one of them rewrote: the moment a
# pull request landed, every other open one read "This branch has conflicts
# that must be resolved". Rebuilding the open branches each night did not hold
# (see the module docstring for the night it visibly failed), and a person
# merging two pull requests in a row on GitHub met the same wall with no job
# in between.
#
# So a branch carries its circuit's own file, and main's derived files are
# rebuilt on main after every merge by whoever can. A person's merge is a
# push, and `reindex.yml` runs on every push to main. This job's merge is made
# with GITHUB_TOKEN and starts no workflow, so the job does it itself: straight
# after each merge, and at the start of every run in case a merge reached main
# and its rebuild did not.
#
# Both builders are pure functions of the tree — no timestamp, sorted inputs —
# so a rebuild here is the rebuild anyone else would have made, two of them
# racing produce the same commit content, and a second one is a no-op. For the
# few seconds between a merge and its rebuild main's copies lag; nothing in CI
# trusts them for that reason, and builds what it needs instead.


def reindex_main(ctx: Context, why: str, indent: str = "") -> bool:
    """Bring main's index.json and signatures.json up to date with main's
    bundles, and read the signatures back. True when main holds current
    copies afterwards.

    `origin/main` is checked out detached, the two files are rebuilt, and if
    they changed they are committed — those two files and nothing else — and
    pushed with an ordinary push. A refusal because main moved in the
    meantime means somebody else's merge got there first: it starts again
    from what they left, `REINDEX_ATTEMPTS` times in all, and never forces.
    Nothing is built from a checkout that holds a bundle main does not: the
    files describe what is published, and only that.

    A builder that fails leaves main's copies as they are, in the working
    tree as well: the two files are put back, because a rebuilt file left
    lying there would stop the next circuit's checkout the moment main's copy
    moved, or be swept into somebody's commit.

    `ctx.signatures` is read again whenever the files could be built. It was
    loaded once, from whatever the checkout held when the job started, and
    the layout check should read signatures that match main's bundles as they
    are now — a first survey merged a minute ago included.

    Housekeeping, and it must not fail a night that merged: whatever goes
    wrong is said in the log and the run goes on. Main's copies are then
    stale until `reindex.yml` or the next run rebuilds them, which costs a
    reader of the raw file a stale total and costs the pack and the site
    nothing, since they build their own.
    """
    if ctx.dry_run or ctx.git is None:
        return False

    def say(line: str) -> None:
        ctx.log(indent + line)

    try:
        return _reindex_main(ctx, ctx.git, why, say)
    except Exception as exc:  # noqa: BLE001 - housekeeping must not fail a night that merged
        say(f"main's index.json and signatures.json could not be rebuilt {why}: {exc}")
        return False


def _reindex_main(ctx: Context, git: Git, why: str, say: Callable[[str], None]) -> bool:
    message = ("Rebuild index.json and signatures.json\n\n"
               f"Made by {WORKFLOW} {why}.\n"
               "Both files are built from the bundles, and no pull request carries them:\n"
               "main's copies are rebuilt after every merge instead.")
    built_on = ""
    for attempt in range(1, REINDEX_ATTEMPTS + 1):
        base = git.checkout_detached()
        if base == built_on:
            # Refused, and main is where it was: not somebody else's merge,
            # then, but something a second try would not change.
            say("main has not moved, so it refused the push for another reason; "
                "its index.json and signatures.json are left as they are")
            return False
        strays = git.differs(DERIVED_INPUTS)
        if strays:
            # A rebuild here is main's only while this tree is main's. A
            # bundle a circuit's turn left half-written, or one a developer
            # has not committed, would be indexed and pushed as if it were
            # published.
            say("this checkout holds more than main does, so main's index.json and signatures.json "
                f"are not rebuilt from it:\n{strays}")
            return False
        try:
            built = ctx.repo.rebuild_derived()
            failed = [(name, output) for name, ok, output in built if not ok]
            if failed:
                git.restore(DERIVED_FILES)
                say(f"main's index.json and signatures.json could not be rebuilt {why}; "
                    "its copies are left as they are")
                for name, output in failed:
                    say(f"  {name}: FAIL\n{output}")
                return False
            ctx.signatures = ctx.repo.signatures()
            if not git.commit(DERIVED_FILES, message):
                say(f"main's index.json and signatures.json are up to date {why}")
                return True
        except Exception:
            # Whatever stopped it, the two files do not stay behind rebuilt.
            # Quietly: the failure worth reading is the one that got us here.
            git.restore(DERIVED_FILES, check=False)
            raise
        pushed, refusal = git.push_head("main")
        if pushed:
            say(f"main's index.json and signatures.json rebuilt {why} "
                f"({git.run('rev-parse', '--short', 'HEAD')})")
            return True
        built_on = base
        say(f"main did not take the rebuilt index.json and signatures.json "
            f"(attempt {attempt} of {REINDEX_ATTEMPTS}): {refusal}")
    say(f"main's index.json and signatures.json could not be pushed in {REINDEX_ATTEMPTS} attempts; "
        "its copies are stale until the next rebuild")
    return False


# ── one circuit ────────────────────────────────────────────────────────────


@dataclass
class Context:
    service: Service
    repo: Repository
    git: Git | None
    forge: Forge | None
    policy: dict[str, Any]
    accounts: dict[str, str]
    configs: dict[str, dict[str, Any]]
    signatures: dict[str, Any]
    dry_run: bool = False
    report: bool = True
    log: Callable[[str], None] = print
    # The run the service opened for this one, once it has: sent with every
    # pull request reported, so the service can say which run it came from.
    run_id: str = ""


@dataclass
class Outcome:
    official_id: str
    name: str
    slug: str
    action: str = "nothing"  # merged | pull_request | held | rejected | nothing
    uploads: list[str] = field(default_factory=list)
    pr_url: str = ""
    gate: dict[str, Any] | None = None
    issues_raised: int = 0
    auto_merged: bool = False
    reason: str = ""


def _decisions_by_cell(decisions: list[dict[str, Any]]) -> dict[tuple[int, int, str], str]:
    out: dict[tuple[int, int, str], str] = {}
    for decision in decisions:
        detail = decision.get("detail") or {}
        try:
            cell = (round(float(detail["x"])), round(float(detail["z"])), str(detail["side"]))
        except (KeyError, TypeError, ValueError):
            continue
        out[cell] = str(decision.get("kind", ""))
    return out


def _report(ctx: Context, upload_ids: list[str], status: str, reason: str = "", pr_url: str = "") -> None:
    if not ctx.report or ctx.dry_run:
        return
    for upload_id in upload_ids:
        ctx.service.report_status(upload_id, status, reason, pr_url)


def _raise(ctx: Context, outcome: Outcome, **issue: Any) -> None:
    outcome.issues_raised += 1
    if not ctx.report or ctx.dry_run:
        ctx.log(f"  would raise {issue.get('type')}: {issue.get('summary')}")
        return
    reply = ctx.service.raise_issue(**issue)
    ctx.log(f"  {issue.get('type')} {reply.get('outcome', '?')}: {issue.get('summary')}")


def _report_merge_request(ctx: Context, **fields: Any) -> None:
    """Tell the service about a pull request, and which run it came from.

    The service has always taken `job_run_id` and the job never sent it, so
    no merge request named its run, and the service's history of a circuit,
    which finds the runs that touched it through its merge requests, showed
    none. Left out when there is no run to name — a circuit processed outside
    `run` — which the service reads as "keep what the row says".
    """
    if ctx.run_id:
        fields["job_run_id"] = ctx.run_id
    ctx.service.report_merge_request(**fields)


def publication_facts(config: dict[str, Any], doc: dict[str, Any], compiled: dict[str, Any],
                      accounts: dict[str, str], r2_key: str, pr_url: str,
                      merge_status: str) -> dict[str, Any]:
    """What the public Tracks page shows, from the merged document and its geometry."""
    cov = compiled.get("coverage") or {}
    sources = list((doc.get("meta") or {}).get("source_runs", {}).keys())
    known = {accounts[s] for s in sources if s in accounts}
    unmapped = [s for s in sources if s not in accounts and not s.startswith(DRAWN_PREFIX)]
    left = (cov.get("L") or {})
    right = (cov.get("R") or {})
    return {
        "track_name": config["official_name"],
        "slug": slugify(config["official_name"]),
        "length_m": int(round(float(config.get("length_m") or 0))),
        "coverage": {"left": float(left.get("pct", 0) or 0), "right": float(right.get("pct", 0) or 0)},
        "closed": bool(left.get("closed")) and bool(right.get("closed")),
        "contributors": len(known) + len(unmapped),
        "runs": int((doc.get("meta") or {}).get("runs", 0) or 0),
        "latest_r2_key": r2_key,
        "pr_url": pr_url,
        "merge_status": merge_status,
        "published_at": now_iso(),
    }


def pr_body(outcome: Outcome, config: dict[str, Any], uploads: list[dict[str, Any]],
            policy_report: dict[str, Any], checks: list[tuple[str, bool, str]],
            new_m: int, changes: list[dict[str, Any]], accounts_count: int) -> str:
    gate = outcome.gate or {"criteria": [], "pass": False, "mode": "first_publication"}
    lines = [
        f"{len(uploads)} survey upload{'' if len(uploads) == 1 else 's'} of **{config['official_name']}** "
        f"(`{config['official_id']}`) from the sync service, merged into `tracks/{outcome.slug}.json` "
        f"with the same rules `add_bundle.py` applies.",
        "",
        f"- contributing accounts: {accounts_count}",
        f"- new metres of border: {new_m}",
        f"- metres whose stored kind changed: {len(changes)}"
        + (f" ({sum(1 for c in changes if not c['corroborated'])} not corroborated)" if changes else ""),
        f"- metres with a manual kind still waiting for quorum: {len(policy_report.get('pending', []))}",
        f"- quorum conflicts raised for the administrator: {len(policy_report.get('conflicts', []))}",
        "",
        f"## Gate — {'passed' if gate['pass'] else 'not passed'} ({gate['mode'].replace('_', ' ')})",
        "",
        "| criterion | result | value | expected |",
        "| --- | --- | --- | --- |",
    ]
    for c in gate["criteria"]:
        lines.append(f"| {c['label']} | {'pass' if c['pass'] else '**FAIL**'} | {c['value']} | {c['expected']} |")
    lines += ["", "## Uploads", ""]
    for upload in uploads:
        lines.append(f"- `{upload['id']}` — {upload.get('edges', 0)} records, {upload.get('runs', 0)} runs, "
                     f"received {upload.get('received_at', '')}, account `{upload.get('user_id', '')}`")
    lines += ["", "## Checks", ""]
    for name, ok, _ in checks:
        lines.append(f"- {name}: {'pass' if ok else '**FAIL**'}")
    lines += [
        "",
        f"_Opened by `{WORKFLOW}`. Run in this job, not on the pull request: one opened with "
        "`GITHUB_TOKEN` does not start workflows, so `validate` will not run on it by itself. "
        "Pushing any commit of your own to this branch will start it._",
        "",
        DERIVED_NOTE,
    ]
    return "\n".join(lines) + "\n"


# Coverage figures are rounded to a tenth of a percent before they are sent,
# so two readings of the same map can differ by that much.
LEVEL_SLACK_PCT = 0.05


def _within_levels(levels: Any, before: dict[str, Any] | None, after: dict[str, Any] | None) -> bool:
    """Whether a merge loses no more than an accepted loss did.

    The acceptance is of a published figure going down to another. It holds
    while the map is still at that published figure, for any merge that keeps
    at least the figure accepted. Once the published map has moved, it is a
    different question. A side that does not go down needs nothing.
    """
    if not isinstance(levels, dict) or not levels or not before or not after:
        return False
    lowered = False
    for side in ("left", "right"):
        then, now = before[side]["pct"], after[side]["pct"]
        if now >= then:
            continue
        lowered = True
        level = levels.get(side)
        if not isinstance(level, dict):
            return False
        try:
            same_map = abs(float(level["before_pct"]) - then) <= LEVEL_SLACK_PCT
            enough = now >= float(level["after_pct"]) - LEVEL_SLACK_PCT
        except (KeyError, TypeError, ValueError):
            return False
        if not (same_map and enough):
            return False
    return lowered


def coverage_acceptance(decisions: list[dict[str, Any]], merged_ids: list[str],
                        before: dict[str, Any] | None = None,
                        after: dict[str, Any] | None = None) -> str:
    """When a person accepted the coverage these uploads lose, if they did.

    A `coverage_regressed` issue is measured over a set of uploads. The
    acceptance holds for a merge made of those uploads (or fewer of them,
    when one was rejected since).

    It also holds, when the decision carries the figures it accepted
    (`levels`) and the coverage before and after is given, for any merge
    that starts from the same published map and loses no more. Without that,
    every survey that arrived later was a new question, and a logger re-sends
    its whole survey each time it saves, so on a circuit somebody was still
    driving the answer was never used. A merge that loses more, or a map that
    has changed since, is still asked about. The newest acceptance that holds
    is the one named on the gate.
    """
    wanted = {str(upload_id) for upload_id in merged_ids}
    if not wanted:
        return ""
    latest = ""
    for decision in decisions:
        covered = {str(upload_id) for upload_id in (decision.get("uploads") or [])}
        if not covered and decision.get("upload_id"):
            covered = {str(decision["upload_id"])}
        if wanted <= covered or _within_levels(decision.get("levels"), before, after):
            latest = max(latest, str(decision.get("decided_at") or ""))
    return latest


def process_track(ctx: Context, official_id: str, uploads: list[dict[str, Any]]) -> Outcome:
    config = ctx.configs.get(official_id)
    ids = [u["id"] for u in uploads]
    if config is None:
        outcome = Outcome(official_id, official_id, "", "rejected", ids,
                          reason="this layout id is not in catalog/tracks.json, so there is nowhere to file it")
        ctx.log(f"{official_id}: {outcome.reason}")
        _report(ctx, ids, "rejected", outcome.reason)
        return outcome

    slug = slugify(config["official_name"])
    outcome = Outcome(official_id, config["official_name"], slug, uploads=ids)
    branch = BRANCH_PREFIX + slug
    ctx.log(f"{official_id}  {config['official_name']}: {len(uploads)} pending")

    # Start from main, so the branch is rebuilt from what is published now.
    if ctx.git is not None and not ctx.dry_run:
        ctx.git.prepare_branch(branch)

    existing, existing_text = ctx.repo.read_bundle(slug)
    # What a person decided this circuit's evidence gets wrong. Uploads never
    # change it; it is read so that what they compile to is judged, and
    # published, with it applied — before and after alike.
    corrected, _ = ctx.repo.read_corrections(slug)

    # Fetch and validate each upload; a document the repository would refuse
    # is refused now, with the validator's own words for the contributor.
    docs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for upload in uploads:
        try:
            doc = validate_document(ctx.service.fetch_bundle(upload))
            claimed = str(((doc.get("meta") or {}).get("official") or {}).get("official_id", ""))
            if claimed != official_id:
                raise ValueError(f"the bundle names layout {claimed!r}, but was filed under {official_id!r}")
        except (ValueError, KeyError, TypeError, ServiceError) as exc:
            reason = f"the survey could not be merged: {exc}"
            ctx.log(f"  {upload['id']} rejected: {exc}")
            _report(ctx, [upload["id"]], "rejected", reason)
            continue
        docs.append((upload, doc))
    if not docs:
        outcome.action = "rejected"
        return outcome

    # The corroboration policy counts accounts; every source in every upload
    # belongs to the account that uploaded it.
    accounts = dict(ctx.accounts)
    for upload, doc in docs:
        accounts.setdefault(str(upload["source_id"]), str(upload["user_id"]))
        for source in (doc.get("meta") or {}).get("source_runs", {}):
            accounts.setdefault(str(source), str(upload["user_id"]))
    quorum = int((ctx.policy.get("policy") or {}).get("manual_quorum", 2))
    gate_settings = ctx.policy.get("gate") or {}

    # A survey with another circuit's laps in it is not merged as it stands.
    # Until a person has looked, it is held and shown; once they have accepted
    # the contributor's layout, those runs are left out and the rest goes on.
    accepted = ctx.service.layout_decisions(official_id)
    accepted_at = str(accepted[-1].get("decided_at", "")) if accepted else ""
    mixed = [(i, found) for i, (_, doc) in enumerate(docs)
             if (found := runs_elsewhere(doc, ctx.signatures)) is not None]
    if mixed and not accepted_at:
        index, found = mixed[0]
        upload = docs[index][0]
        where = identify_layout(found["elsewhere"], None, ctx.signatures)
        if where["signature_official_id"] == official_id:
            # Not on this layout's line and yet read as this layout: the
            # reading has nothing to offer, and naming it would be nonsense.
            where["signature_official_id"], where["signature_line"] = "", []
        decisions = _decisions_by_cell(ctx.service.kind_decisions(official_id))
        kinds = policy_kinds(found["kept"], accounts, quorum, decisions)["kinds"]
        line = contributor_line(compile_geometry(compile_input(found["kept"], kinds, corrected),
                                                 smoothing_for(ctx.policy, corrected)))
        runs = ", ".join(str(run) for run in found["runs"])
        summary = (f"the survey of {official_id} holds {len(found['runs'])} "
                   f"run{'' if len(found['runs']) == 1 else 's'} driven elsewhere ({runs}); signatures.json "
                   f"places {'it' if len(found['runs']) == 1 else 'them'} on "
                   f"{where['signature_official_id'] or 'no configuration it knows'}")
        merged_ids = [u["id"] for u, _ in docs]
        _raise(ctx, outcome, type="layout_mismatch", official_id=official_id,
               upload_id=upload["id"], user_id=upload["user_id"], summary=summary,
               detail={
                   "contributor_official_id": official_id,
                   "signature_official_id": where["signature_official_id"],
                   "candidates": where["candidates"],
                   "heading_agree": where["heading_agree"],
                   "heading_disagree": where["heading_disagree"],
                   "runs_elsewhere": found["runs"],
                   "records_elsewhere": found["edges"],
                   "records_on_layout": len(found["kept"]["edges"]),
                   "crossings_elsewhere": found["crossings"],
                   "uploads": merged_ids,
                   "contributor_line": line,
                   "signature_line": thinned(where["signature_line"]),
               },
               trigger={"contributor": official_id, "signature": where["signature_official_id"],
                        "runs_elsewhere": found["runs"]})
        outcome.action = "held"
        outcome.reason = summary
        _report(ctx, merged_ids, "held", f"held for a layout check: {summary}")
        return outcome
    for index, found in mixed:
        upload = docs[index][0]
        ctx.log(f"  {upload['id']}: leaving out run(s) {', '.join(str(r) for r in found['runs'])} driven elsewhere "
                f"({found['edges']} records, {found['crossings']} finish crossing(s)); "
                f"layout accepted by the administrator at {accepted_at}")
        docs[index] = (upload, found["kept"])

    merged = copy.deepcopy(existing) if existing else None
    for _, doc in docs:
        merged = merge_into(merged, doc) if merged is not None else copy.deepcopy(doc)
    assert merged is not None
    merged_text = canonical.dumps(merged)
    merged_ids = [u["id"] for u, _ in docs]

    if existing is not None and merged_text == existing_text:
        # Everything these uploads contribute is already on main: a pull
        # request that landed, or a survey somebody merged by hand.
        pr_url = ctx.forge.merged_pr_url(branch) if ctx.forge and not ctx.dry_run else ""
        ctx.log(f"  already in main → merged" + (f" ({pr_url})" if pr_url else ""))
        outcome.action = "merged"
        outcome.pr_url = pr_url
        _report(ctx, merged_ids, "merged", "already published in the track data", pr_url)
        if ctx.report and not ctx.dry_run:
            kinds = policy_kinds(existing, accounts, quorum,
                                 _decisions_by_cell(ctx.service.kind_decisions(official_id)))["kinds"]
            compiled = compile_geometry(compile_input(existing, kinds, corrected),
                                        smoothing_for(ctx.policy, corrected))
            stored = ctx.service.put_compiled(official_id, with_authored(compiled, existing))
            ctx.service.publish(official_id, publication_facts(
                config, existing, compiled, accounts, stored["r2_key"], pr_url, "auto_merged"))
        return outcome

    # The policy, applied to the geometry; the format's kinds stay in the file.
    decisions = _decisions_by_cell(ctx.service.kind_decisions(official_id))
    after = policy_kinds(merged, accounts, quorum, decisions)
    before = policy_kinds(existing, accounts, quorum, decisions) if existing else None
    smooth = smoothing_for(ctx.policy, corrected)
    compiled_after = compile_geometry(compile_input(merged, after["kinds"], corrected), smooth)
    compiled_before = (compile_geometry(compile_input(existing, before["kinds"], corrected), smooth)
                       if existing and before else None)

    # Which layout the geometry says this is, and whether a person already answered.
    layout = identify_layout(merged, compiled_after, ctx.signatures)
    if layout["agrees"] is False and not accepted_at:
        first_upload = docs[0][0]
        summary = (f"the contributor confirmed {layout['contributor_official_id']}; "
                   f"signatures.json identifies {layout['signature_official_id'] or 'no configuration'}")
        _raise(ctx, outcome, type="layout_mismatch", official_id=official_id,
               upload_id=first_upload["id"], user_id=first_upload["user_id"], summary=summary,
               detail={
                   "contributor_official_id": layout["contributor_official_id"],
                   "signature_official_id": layout["signature_official_id"],
                   "candidates": layout["candidates"],
                   "heading_agree": layout["heading_agree"],
                   "heading_disagree": layout["heading_disagree"],
                   "centreline_length_m": layout["length_m"],
                   "uploads": merged_ids,
                   "contributor_line": contributor_line(compiled_after),
                   "signature_line": thinned(layout["signature_line"]),
               },
               trigger={"contributor": layout["contributor_official_id"],
                        "signature": layout["signature_official_id"]})
        outcome.action = "held"
        outcome.reason = summary
        _report(ctx, merged_ids, "held", f"held for a layout check: {summary}")
        return outcome

    for conflict in after["conflicts"]:
        _raise(ctx, outcome, type="quorum_conflict", official_id=official_id,
               upload_id=docs[0][0]["id"],
               summary=f"two manual kinds each reach quorum at ({conflict['x']:.1f}, {conflict['z']:.1f}) "
                       f"side {conflict['side']}: {' and '.join(conflict['kinds'])}",
               detail={"side": conflict["side"], "x": conflict["x"], "z": conflict["z"],
                       "kinds": conflict["kinds"],
                       "votes": {e["kind"]: {"accounts": e["accounts"], "drawn": e["drawn"],
                                             "unmapped": e["unmapped"]} for e in conflict["evidence"]}},
               trigger={"side": conflict["side"], "x": round(conflict["x"]), "z": round(conflict["z"])})

    changes = kind_changes(existing, merged, accounts, quorum)
    new_m = new_metres(existing, merged)
    accounts_count = len({str(u["user_id"]) for u, _ in docs})
    coverage = gate_coverage(compiled_after)
    gate = evaluate_gate({
        "published": existing is not None,
        "crossings": merged.get("finish_crossings", []),
        "contributor_official_id": layout["contributor_official_id"],
        "signature_official_id": layout["signature_official_id"],
        "layout_accepted_at": accepted_at,
        "coverage": coverage,
        "previous_coverage": gate_coverage(compiled_before),
        "finish": (compiled_after or {}).get("finish"),
        "previous_finish": (compiled_before or {}).get("finish"),
        "coverage_accepted_at": coverage_acceptance(ctx.service.coverage_decisions(official_id), merged_ids,
                                                    gate_coverage(compiled_before), coverage),
        "kind_changes": changes,
    }, gate_settings)
    outcome.gate = gate
    ctx.log(f"  gate {'passed' if gate['pass'] else 'failed: ' + ', '.join(gate['failed'])}")

    if existing is not None and "coverage_held" in gate["failed"] and compiled_before:
        prev = gate_coverage(compiled_before) or {}
        worse = [side for side in ("left", "right") if coverage[side]["pct"] < prev[side]["pct"]]
        summary = "merging these uploads would lower the published coverage on the " + " and ".join(worse) + " side"
        _raise(ctx, outcome, type="coverage_regressed", official_id=official_id,
               upload_id=docs[0][0]["id"], summary=summary,
               detail={"sides": worse,
                       **{f"{side}_before_pct": prev[side]["pct"] for side in worse},
                       **{f"{side}_after_pct": coverage[side]["pct"] for side in worse},
                       **{f"{side}_gaps_after": coverage[side]["gaps"] for side in worse},
                       "uploads": merged_ids},
               trigger={"sides": worse, "uploads": merged_ids})
        outcome.action = "held"
        outcome.reason = summary
        _report(ctx, merged_ids, "held", f"held: {summary}")
        if ctx.report:
            # No pull request is opened for a held survey, but the person who
            # answers the issue has to see what the map would become: the
            # issue is "this would draw less border", and the answer is in
            # the before and the after. So it goes to the service as a
            # candidate with no pull request, as a waiting one does.
            send_candidate(ctx, official_id, compiled_after, merged, "")
        return outcome

    if ctx.dry_run or ctx.git is None:
        if ctx.git is None and not ctx.dry_run:
            ctx.repo.write_bundle(slug, merged)
            ctx.log(f"  wrote tracks/{slug}.json (no git)")
        outcome.action = "pull_request"
        return outcome

    # The branch: the bundle, the checks, the pull request. The bundle and
    # nothing else — index.json and signatures.json follow it on main, once
    # it is there (see `reindex_main`), and are neither rebuilt nor committed
    # here.
    ctx.repo.write_bundle(slug, merged)
    checks = ctx.repo.checks()
    clean = all(ok for _, ok, _ in checks)
    for name, ok, output in checks:
        if not ok:
            ctx.log(f"  {name}: FAIL\n{output}")
    message = (f"Merge {len(docs)} survey upload{'' if len(docs) == 1 else 's'} of "
               f"{config['official_name']} from the sync service\n\n"
               f"Opened by {WORKFLOW}. Which uploads, what changed and how the gate\n"
               f"judged it are in the pull request body.")
    ctx.git.commit([f"tracks/{slug}.json"], message)
    ctx.git.push_force(branch)

    title = f"Merge {len(docs)} survey upload{'' if len(docs) == 1 else 's'} of {config['official_name']} (sync)"
    body = pr_body(outcome, config, [u for u, _ in docs], after, checks, new_m, changes, accounts_count)
    assert ctx.forge is not None
    pr_url = ctx.forge.upsert(branch, title, body, draft=not clean)
    outcome.pr_url = pr_url
    outcome.action = "pull_request"
    ctx.log(f"  pull request: {pr_url}" + ("" if clean else " (a check failed; left as a draft)"))

    auto_merge = bool(gate_settings.get("auto_merge", False))
    # A person who compared the maps and pressed "Approve and merge" on the
    # gate_failed issue has decided for these uploads what the gate could
    # not. The approval holds for a merge made of the uploads it was given
    # (the same rule as an accepted coverage loss), and it is the person's
    # merge, so it does not wait on the auto-merge switch. The checks still
    # have to pass: an approval of the map is not an approval of a bundle the
    # validator refuses.
    approved_at = ""
    if ctx.report and not gate["pass"]:
        approved_at = coverage_acceptance(ctx.service.merge_approvals(official_id), merged_ids)
        if approved_at:
            ctx.log(f"  approved for merge by the administrator at {approved_at}")
    status = "awaiting_review"
    if clean and ((gate["pass"] and auto_merge) or approved_at):
        if ctx.forge.merge(branch):
            status = "auto_merged"
            outcome.auto_merged = True
            outcome.action = "merged"
            ctx.log("  merged")
            # The merge put the bundle on main and nothing else, so main's
            # derived files are now one circuit behind, and a merge made
            # with GITHUB_TOKEN starts no workflow that would mend them.
            # Mended here, and before the pack and the site are asked for, so
            # the main they check out already agrees with itself. Both build
            # their own copies of the two files and do not depend on that; a
            # person reading main's does.
            reindex_main(ctx, f"after merging {branch}", indent="  ")
            ctx.forge.workflow_run("pack.yml")
            ctx.forge.workflow_run("pages.yml")
        else:
            ctx.log("  could not merge; left open for a person")

    if ctx.report:
        _report_merge_request(
            ctx, official_id=official_id, pr_url=pr_url, branch=branch, accounts=accounts_count,
            new_metres=new_m, kind_changes=len(changes), gate=gate, status=status)
        if status != "auto_merged":
            # Somebody has to decide about this one, so let them see it.
            send_candidate(ctx, official_id, compiled_after, merged, pr_url)
        if status == "auto_merged":
            stored = ctx.service.put_compiled(official_id, with_authored(compiled_after, merged))
            ctx.service.publish(official_id, publication_facts(
                config, merged, compiled_after, accounts, stored["r2_key"], pr_url, "auto_merged"))
            _report(ctx, merged_ids, "merged", "merged and published", pr_url)
        elif not gate["pass"]:
            _raise(ctx, outcome, type="gate_failed", official_id=official_id, upload_id=docs[0][0]["id"],
                   summary=f"the gate declined to merge {config['official_name']}: " + ", ".join(gate["failed"]),
                   detail={"pr_url": pr_url, "failed": gate["failed"], "uploads": merged_ids,
                           **{c["id"]: c["value"] for c in gate["criteria"]}},
                   trigger={"failed": gate["failed"], "uploads": merged_ids})
    return outcome


# ── an administrator's edit ────────────────────────────────────────────────
#
# The sync service's track editor produces two things and nothing else: border
# records somebody DREW (a bridge across a gap, a kerb nobody drove), and
# corrections — areas the map should not draw, and the circuit's own answer
# about smoothing. Both go in corrections/<slug>.json, beside the bundle, and
# neither goes in it (see corrections.py).
#
# The drawn records went into the bundle at first, under their `drawn-` source,
# on the reasoning that they only ever add. It was wrong in a way nothing here
# could see: the bundle is what the datalogger imports, its validator takes a
# source id to be hex, and it refuses a bundle carrying `drawn-524eff6e` whole.
# The first two edits merged turned main red on "the app still accepts what we
# ship" and the pack shipped two circuits no app would load. So an edit never
# touches tracks/ now.
#
# For a while it did touch index.json, which names each circuit's corrections
# file (#101), and two edits met there as any two pull requests did; a waiting
# edit was rebuilt from main every night to settle it. It no longer does. An
# edit's pull request carries corrections/<slug>.json and nothing else, and
# index.json learns of a circuit's first corrections file — or of one taken
# away — when it is rebuilt on main after the merge (see `reindex_main`).
#
# Like a survey, an edit enters the shared map only as a merged pull request.
# Unlike one, it is never merged by a machine: an edit is one person's opinion
# about the evidence, and the gate's verdict goes in the body for whoever
# reviews it. What it would publish goes to the service as the candidate, so
# the person deciding can look at it against what is published now.

EDIT_FORMAT = "gt7-datalogger-track-edit"
EDIT_VERSION = 1
EDIT_BRANCH_PREFIX = "edit/"
MAX_EDIT_NOTE = 500


def text_digest(text: str) -> str:
    """What an edit says it started from: the corrections file as it stood,
    or nothing when there was none."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest() if text else ""


def validate_edit(raw: Any, official_id: str) -> dict[str, Any]:
    """An edit document, checked as hard as an upload — it comes from an
    administrator's browser, which is still somebody's browser."""
    if not isinstance(raw, dict) or raw.get("format") != EDIT_FORMAT:
        raise ValueError(f"format must be {EDIT_FORMAT}")
    if raw.get("version") != EDIT_VERSION:
        raise ValueError(f"version must be {EDIT_VERSION}")
    if str(raw.get("official_id", "")) != official_id:
        raise ValueError(f"the edit names layout {raw.get('official_id')!r}, but was filed under {official_id!r}")
    note = raw.get("note")
    if not isinstance(note, str) or not note.strip() or len(note) > MAX_EDIT_NOTE:
        raise ValueError(f"an edit needs a note of at most {MAX_EDIT_NOTE} characters saying what it is for")

    drawn = raw.get("drawn")
    if drawn is not None:
        drawn = validate_document(drawn)
        claimed = str(((drawn.get("meta") or {}).get("official") or {}).get("official_id", ""))
        if claimed != official_id:
            raise ValueError(f"the drawn records name layout {claimed!r}, not {official_id!r}")
        # The editor draws; it does not survey. An edit that carried votes
        # under anybody's installation id would be forging their laps.
        sources = set((drawn.get("meta") or {}).get("source_runs", {}))
        for edge in drawn["edges"]:
            for by_source in edge["votes"].values():
                sources.update(by_source)
        forged = sorted(source for source in sources if not source.startswith(DRAWN_PREFIX))
        if forged:
            raise ValueError(f"an edit may only add records under a {DRAWN_PREFIX} source, not {', '.join(forged)}")
        if (drawn.get("finish_crossings") or drawn.get("corners") or drawn.get("sections")
                or drawn.get("sectors")):
            raise ValueError("an edit's drawn records carry borders only: no crossings, "
                             "corners, sections or sectors")
        if not drawn["edges"]:
            drawn = None

    corrected = corrections_format.validate(raw.get("corrections"))
    if corrected["official_id"] != official_id:
        raise ValueError(f"the corrections name layout {corrected['official_id']!r}, not {official_id!r}")

    base = raw.get("base")
    base_digest = base.get("corrections_sha256") if isinstance(base, dict) else None
    if not isinstance(base_digest, str):
        raise ValueError("an edit must say which corrections it started from (base.corrections_sha256)")

    return {"note": note.strip(), "drawn": drawn, "corrections": corrected, "base": base_digest}


@dataclass
class EditOutcome:
    id: str
    official_id: str
    name: str = ""
    action: str = "nothing"  # pull_request | applied | waiting | stale | closed | failed
    pr_url: str = ""
    reason: str = ""


def edit_body(config: dict[str, Any], edit: dict[str, Any], doc: dict[str, Any], drawn_m: int,
              hidden_before: int, hidden_after: int, smooth_before: bool | None, smooth_after: bool | None,
              gate: dict[str, Any], checks: list[tuple[str, bool, str]]) -> str:
    def smoothing(value: bool | None) -> str:
        return "follows the service" if value is None else ("on" if value else "off")

    areas = doc["corrections"]["exclude"]
    lines = [
        f"An edit of **{config['official_name']}** (`{config['official_id']}`) made in the sync service's "
        f"track editor by {edit.get('created_by') or 'an administrator'}.",
        "",
        f"> {doc['note']}",
        "",
        f"- border drawn in: {drawn_m} m — kept in `corrections/`, under a `{DRAWN_PREFIX}` source, and never in the "
        f"bundle, which the datalogger imports and would refuse",
        f"- excluded areas: {len(areas)} — they keep {hidden_after} surveyed record"
        f"{'' if hidden_after == 1 else 's'} out of the compiled geometry (was {hidden_before})",
        f"- smoothing for this circuit: {smoothing(smooth_after)}"
        + ("" if smooth_after == smooth_before else f" (was: {smoothing(smooth_before)})"),
        "",
        "The bundle is not touched. It keeps every record anybody surveyed and nothing else; `corrections/` "
        "says which of them the map does not draw and what was drawn in, and removing either undoes it.",
        "",
    ]
    if areas:
        lines += ["| area | sides | why |", "| --- | --- | --- |"]
        lines += [f"| `{a['id']}` | {', '.join(a['sides'])}{' (drawn only)' if a['only_drawn'] else ''} "
                  f"| {a['reason']} |" for a in areas]
        lines.append("")
    lines += [
        f"## Gate — {'passed' if gate['pass'] else 'not passed'} (for the reviewer; an edit is never merged by a machine)",
        "",
        "| criterion | result | value | expected |",
        "| --- | --- | --- | --- |",
    ]
    lines += [f"| {c['label']} | {'pass' if c['pass'] else 'FAIL'} | {c['value']} | {c['expected']} |"
              for c in gate["criteria"]]
    lines += ["", "## Checks", ""]
    lines += [f"- {'✅' if ok else '❌'} {name}" for name, ok, _ in checks]
    lines += ["", DERIVED_NOTE]
    lines += ["", f"Edit `{edit['id']}`. What this would publish is on the service: Admin → Merge → **map**."]
    return "\n".join(lines) + "\n"


def process_edit(ctx: Context, edit: dict[str, Any]) -> EditOutcome:
    edit_id, official_id = str(edit["id"]), str(edit["official_id"])
    outcome = EditOutcome(edit_id, official_id)

    def finish(action: str, status: str, reason: str, pr_url: str = "") -> EditOutcome:
        outcome.action, outcome.reason, outcome.pr_url = action, reason, pr_url or outcome.pr_url
        ctx.log(f"  edit {edit_id}: {status}" + (f" — {reason}" if reason else ""))
        if ctx.report and not ctx.dry_run:
            ctx.service.report_edit(edit_id, status, reason, outcome.pr_url)
        return outcome

    config = ctx.configs.get(official_id)
    if config is None:
        return finish("failed", "failed", "this layout id is not in catalog/tracks.json")
    outcome.name = config["official_name"]
    slug = slugify(config["official_name"])
    branch = EDIT_BRANCH_PREFIX + slug
    outcome.pr_url = str(edit.get("pr_url") or "")
    ctx.log(f"{official_id}  {config['official_name']}: edit {edit_id} ({edit.get('status', 'pending')})")

    # From main, always: what the edit is measured against is what is published.
    if ctx.git is not None and not ctx.dry_run:
        ctx.git.prepare_branch(branch)
    existing, existing_text = ctx.repo.read_bundle(slug)
    if existing is None:
        return finish("failed", "failed", "no survey of this circuit is in the track data, so there is nothing to edit")
    current, current_text = ctx.repo.read_corrections(slug)

    try:
        doc = validate_edit(ctx.service.fetch_edit(edit_id), official_id)
    except (ValueError, KeyError, TypeError, ServiceError) as exc:
        return finish("failed", "failed", f"the edit could not be applied: {exc}")

    # The bundle is not the edit's to change. What was drawn joins what is
    # drawn already — this job's list to keep, whatever the editor sent in its
    # place: the editor may be from before the list existed, and an edit that
    # came without one must not be read as "take every bridge away".
    merged, merged_text = existing, existing_text
    drawn_now = (doc["drawn"] or {}).get("edges", [])
    held = (current or {}).get("draw", [])
    wanted = corrections_format.validate(
        {**doc["corrections"], "draw": corrections_format.with_drawn(held, drawn_now)})
    wanted_text = "" if corrections_format.is_empty(wanted) else corrections_format.dumps(wanted)

    quorum = int((ctx.policy.get("policy") or {}).get("manual_quorum", 2))
    decisions = _decisions_by_cell(ctx.service.kind_decisions(official_id)) if ctx.report else {}

    if merged_text == existing_text and wanted_text == current_text:
        # Main already holds all of it: its pull request was merged, or it
        # asked for nothing. Either way the map should now say so.
        pr_url = (ctx.forge.merged_pr_url(branch) if ctx.forge and not ctx.dry_run else "") or outcome.pr_url
        outcome.pr_url = pr_url
        if ctx.report and not ctx.dry_run:
            kinds = policy_kinds(existing, ctx.accounts, quorum, decisions)["kinds"]
            compiled = compile_geometry(compile_input(existing, kinds, current),
                                        smoothing_for(ctx.policy, current))
            stored = ctx.service.put_compiled(official_id, with_authored(compiled, existing))
            ctx.service.publish(official_id, publication_facts(
                config, existing, compiled, ctx.accounts, stored["r2_key"], pr_url, "auto_merged"))
        return finish("applied", "applied", "in the track data and published", pr_url)

    waiting = edit.get("status") == "pr_open"
    if waiting:
        # Not in main, and already a pull request. If somebody closed it, that
        # is their answer, and opening it again every night would be arguing.
        still_open = ctx.forge.open_pr_url(branch) if ctx.forge and not ctx.dry_run else outcome.pr_url
        if not still_open:
            return finish("closed", "closed", "its pull request was closed without being merged")
        # Still open, so it is rebuilt from main like any survey's pull request
        # is every night. It had to be, when every pull request here rewrote
        # index.json: the moment another one landed this one conflicted, and a
        # pull request nobody rebuilt stayed unmergeable for good. Two edits
        # were merged in production and the third was left exactly like that.
        # A pull request carries only its own circuit's file now, so nothing
        # landing for another circuit can conflict it. It is rebuilt all the
        # same: what it would publish is measured against main, and when main
        # has moved the person deciding should see it against the main that
        # is there.

    if doc["base"] != text_digest(current_text):
        return finish("stale", "stale", "the circuit's corrections changed after this edit was started; "
                                        "open the editor again and redo it on what is there now")

    kinds_before = policy_kinds(existing, ctx.accounts, quorum, decisions)["kinds"]
    kinds_after = policy_kinds(merged, ctx.accounts, quorum, decisions)["kinds"]
    compiled_before = compile_geometry(compile_input(existing, kinds_before, current),
                                       smoothing_for(ctx.policy, current))
    compiled_after = compile_geometry(compile_input(merged, kinds_after, wanted),
                                      smoothing_for(ctx.policy, wanted))
    layout = identify_layout(merged, compiled_after, ctx.signatures)
    accepted = ctx.service.layout_decisions(official_id) if ctx.report else []
    changes = kind_changes(existing, merged, ctx.accounts, quorum)
    gate = evaluate_gate({
        "published": True,
        "crossings": merged.get("finish_crossings", []),
        "contributor_official_id": layout["contributor_official_id"],
        "signature_official_id": layout["signature_official_id"],
        "layout_accepted_at": str(accepted[-1].get("decided_at", "")) if accepted else "",
        "coverage": gate_coverage(compiled_after),
        "previous_coverage": gate_coverage(compiled_before),
        "finish": (compiled_after or {}).get("finish"),
        "previous_finish": (compiled_before or {}).get("finish"),
        "kind_changes": changes,
    }, ctx.policy.get("gate") or {})
    ctx.log(f"  gate {'passed' if gate['pass'] else 'failed: ' + ', '.join(gate['failed'])} (for the reviewer)")

    drawn_m = len(wanted["draw"]) - len(held)
    hidden_before = len(corrections_format.excluded(existing["edges"], current))
    hidden_after = len(corrections_format.excluded(merged["edges"], wanted))

    if ctx.dry_run or ctx.git is None:
        if ctx.git is None and not ctx.dry_run:
            ctx.repo.write_corrections(slug, wanted)
            ctx.log(f"  wrote {corrections_format.DIRECTORY}/{slug}.json (no git)")
        outcome.action = "pull_request"
        return outcome

    # The corrections and nothing else: not the bundle, which an edit never
    # changes, and not index.json, which names the file and is rebuilt on
    # main once the edit is there. `commit_all` because the one file may be
    # one the edit takes away.
    ctx.repo.write_corrections(slug, wanted)
    checks = ctx.repo.checks()
    clean = all(ok for _, ok, _ in checks)
    for name, ok, output in checks:
        if not ok:
            ctx.log(f"  {name}: FAIL\n{output}")
    ctx.git.commit_all(
        [f"{corrections_format.DIRECTORY}/{slug}.json"],
        f"Edit {config['official_name']} from the sync service's track editor\n\n{doc['note']}\n\n"
        f"Opened by {WORKFLOW} for edit {edit_id}.")
    if waiting and ctx.git.remote_is_current(branch):
        # Rebuilt, and it came out as what is already there: nothing landed
        # since. No push, so a quiet night leaves a pull request quiet.
        outcome.action = "waiting"
        ctx.log(f"  edit {edit_id}: waiting on {outcome.pr_url or branch}, and up to date with main")
        return outcome
    ctx.git.push_force(branch)
    if waiting:
        ctx.log(f"  edit {edit_id}: rebuilt on today's main")

    assert ctx.forge is not None
    title = f"Edit {config['official_name']}: {doc['note'][:60]}{'…' if len(doc['note']) > 60 else ''} (editor)"
    pr_url = ctx.forge.upsert(branch, title, edit_body(
        config, edit, doc, drawn_m, hidden_before, hidden_after,
        corrections_format.smooth_override(current), corrections_format.smooth_override(wanted),
        gate, checks), draft=not clean)
    outcome.pr_url = pr_url
    ctx.log(f"  pull request: {pr_url}" + ("" if clean else " (a check failed; left as a draft)"))

    if ctx.report:
        _report_merge_request(
            ctx, official_id=official_id, pr_url=pr_url, branch=branch, accounts=0, new_metres=drawn_m,
            kind_changes=len(changes), gate=gate, status="awaiting_review" if clean else "ci_failed")
        send_candidate(ctx, official_id, compiled_after, merged, pr_url)
    return finish("pull_request", "pr_open", "" if clean else "a repository check failed; the pull request is a draft", pr_url)


# ── pull requests somebody settled on GitHub ───────────────────────────────
#
# The service learns what became of a pull request from this job and from
# nowhere else: it is told when one is opened or merged here, and publishing a
# circuit closes the row its pull request came from. A person pressing Merge or
# Close on GitHub tells nobody. The row goes on reading "awaiting review", and
# the admin panel offers a map for a pull request that no longer exists — how
# Barcelona came to have a button that could only answer 404: its pull request
# was closed by hand, its survey had reached main another way, and with nothing
# pending the job never went near the circuit again.
#
# So each run asks the service which pull requests it still believes are
# waiting, and asks GitHub about each. It is this job that asks because the
# split is this job's to keep: the service never talks to GitHub about pull
# requests, and one source of that truth is enough.

# What GitHub calls it, and the service's word for it. "auto_merged" is that
# table's spelling of "it landed"; who landed it goes in its audit row.
SETTLED_AS = {"MERGED": "auto_merged", "CLOSED": "closed"}


def reconcile_merge_requests(ctx: Context, official_id: str = "") -> list[dict[str, str]]:
    """Settle every waiting merge request whose pull request is no longer open."""
    if ctx.dry_run or not ctx.report or ctx.forge is None:
        return []
    settled: list[dict[str, str]] = []
    for row in ctx.service.waiting_merge_requests(official_id):
        merge_request_id, pr_url = str(row.get("id", "")), str(row.get("pr_url", ""))
        if not merge_request_id or not pr_url:
            continue
        try:
            state = ctx.forge.pr_state(pr_url)
            status = SETTLED_AS.get(state)
            if status is None:
                # Open, or GitHub could not be asked. Never settled on a
                # guess: a row wrongly closed hides a pull request somebody
                # still has to decide about, which is worse than a stale one.
                if state != "OPEN":
                    ctx.log(f"  {pr_url}: could not tell whether it is still open; left as it is")
                continue
            ctx.service.settle_merge_request(merge_request_id, status, state)
        except Exception as exc:  # noqa: BLE001 - one pull request must not take the night down
            ctx.log(f"  {pr_url}: could not be settled: {exc}")
            continue
        ctx.log(f"  {pr_url}: {state.lower()} on GitHub; the service was still waiting on it → {status}")
        settled.append({"id": merge_request_id, "official_id": str(row.get("official_id", "")),
                        "pr_url": pr_url, "status": status})
    return settled


# ── the run ────────────────────────────────────────────────────────────────


def group_by_track(uploads: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for upload in uploads:
        groups.setdefault(str(upload["official_id"]), []).append(upload)
    return groups


def run(ctx: Context, official_id: str = "") -> tuple[bool, list[Outcome]]:
    uploads = ctx.service.pending_uploads(official_id)
    groups = group_by_track(uploads)
    ctx.log(f"{len(uploads)} pending upload{'' if len(uploads) == 1 else 's'} across "
            f"{len(groups)} circuit{'' if len(groups) == 1 else 's'}"
            + (" (dry run: nothing is written or reported)" if ctx.dry_run else ""))

    run_id = ""
    if ctx.report and not ctx.dry_run:
        run_id = ctx.service.open_run(official_id)
    ctx.run_id = run_id

    # Before any circuit. A merge may have reached main without its derived
    # files — a person's, in the moment before `reindex.yml` answers it, or
    # this job's own, when the rebuild after it did not get through — and the
    # layout check below reads signatures.json: it should read the one that
    # matches main's bundles, not the one the checkout happened to hold.
    reindex_main(ctx, "at the start of a run")

    ok = True
    outcomes: list[Outcome] = []
    for track, pending in groups.items():
        try:
            outcomes.append(process_track(ctx, track, pending))
        except Exception as exc:  # noqa: BLE001 - one circuit must not take the night down
            ok = False
            ctx.log(f"{track}: failed: {exc}")
            outcomes.append(Outcome(track, track, "", "nothing", [u["id"] for u in pending], reason=str(exc)))

    # Edits after uploads: both start from main, on branches of their own, and
    # an edit is measured against whatever the night's merges left there.
    edits: list[EditOutcome] = []
    for edit in ctx.service.open_edits(official_id):
        try:
            edits.append(process_edit(ctx, edit))
        except Exception as exc:  # noqa: BLE001 - one edit must not take the night down
            ok = False
            ctx.log(f"  edit {edit.get('id')}: failed: {exc}")
            edits.append(EditOutcome(str(edit.get("id")), str(edit.get("official_id")), action="failed", reason=str(exc)))

    # Last, so that whatever this run merged, published or closed has already
    # settled its own row and only what nobody told the service about is left.
    settled: list[dict[str, str]] = []
    try:
        settled = reconcile_merge_requests(ctx, official_id)
    except Exception as exc:  # noqa: BLE001 - housekeeping must not fail a night that merged
        ctx.log(f"merge requests could not be reconciled: {exc}")

    counters = {
        "tracks_touched": len(groups),
        "prs_opened": sum(1 for o in outcomes if o.pr_url and o.action in ("pull_request", "merged")),
        "auto_merged": sum(1 for o in outcomes if o.auto_merged),
        "awaiting_review": sum(1 for o in outcomes if o.action == "pull_request" and o.pr_url),
        "issues_raised": sum(o.issues_raised for o in outcomes),
    }
    if run_id:
        ctx.service.close_run(run_id, ok, counters, {
            "scope": official_id or "all",
            "tracks": [{"official_id": o.official_id, "action": o.action, "pr_url": o.pr_url,
                        "uploads": o.uploads, "reason": o.reason} for o in outcomes],
            "edits": [{"id": e.id, "official_id": e.official_id, "action": e.action, "pr_url": e.pr_url,
                       "reason": e.reason} for e in edits],
            "settled": settled,
        })
    ctx.log(", ".join(f"{k.replace('_', ' ')} {v}" for k, v in counters.items())
            + (f", edits {len(edits)}" if edits else "")
            + (f", merge requests settled {len(settled)}" if settled else ""))
    return ok, outcomes


def publish_existing(ctx: Context) -> int:
    """Compile and publish every survey this repository already holds.

    The nightly run publishes a circuit's geometry only when it merges
    something for it, so a service that was deployed after the surveys were
    merged by hand shows their facts and not their outlines. This is the
    catch-up: the policy applied, the compiler run, the geometry stored and
    the facts published for each bundle in tracks/, exactly as a merge would
    have done. Idempotent, and it reports nothing about uploads.

    It does not rebuild main's derived files as a run does. It merges
    nothing, so it leaves main as it found it; it reads neither index.json
    nor signatures.json; and it publishes from this checkout as it stands,
    which a detached checkout of main would quietly change under a person
    running it from a branch.
    """
    quorum = int((ctx.policy.get("policy") or {}).get("manual_quorum", 2))
    published = 0
    for config in ctx.configs.values():
        slug = slugify(config["official_name"])
        existing, _ = ctx.repo.read_bundle(slug)
        if existing is None:
            continue
        official_id = config["official_id"]
        decisions = _decisions_by_cell(ctx.service.kind_decisions(official_id)) if ctx.report else {}
        kinds = policy_kinds(existing, ctx.accounts, quorum, decisions)["kinds"]
        corrected, _ = ctx.repo.read_corrections(slug)
        compiled = compile_geometry(compile_input(existing, kinds, corrected),
                                    smoothing_for(ctx.policy, corrected))
        cov = compiled.get("coverage") or {}
        summary = (f"left {float((cov.get('L') or {}).get('pct', 0)):.1f}%, "
                   f"right {float((cov.get('R') or {}).get('pct', 0)):.1f}%")
        if ctx.dry_run or not ctx.report:
            ctx.log(f"{official_id}  {config['official_name']}: would publish ({summary})")
            continue
        stored = ctx.service.put_compiled(official_id, with_authored(compiled, existing))
        ctx.service.publish(official_id, publication_facts(
            config, existing, compiled, ctx.accounts, stored["r2_key"], "", "auto_merged"))
        ctx.log(f"{official_id}  {config['official_name']}: published ({summary})")
        published += 1
    return published


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--official-id", default="", help="one configuration; blank means every circuit with pending uploads")
    parser.add_argument("--service", default=os.environ.get(URL_ENV) or DEFAULT_SERVICE, help="the sync service's base URL")
    parser.add_argument("--dry-run", action="store_true", help="fetch, merge and judge; write and report nothing")
    parser.add_argument("--no-git", action="store_true", help="write tracks/ but open no branch or pull request")
    parser.add_argument("--no-report", action="store_true", help="do not tell the service what happened")
    parser.add_argument("--publish-existing", action="store_true",
                        help="compile and publish every survey already in tracks/, and read no queue")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    key = os.environ.get(KEY_ENV, "")
    if not key:
        print(f"{KEY_ENV} is not set; the service will not answer without it", file=sys.stderr)
        return 2
    service = Service(args.service, key)
    repo = Repository(ROOT)
    ctx = Context(
        service=service,
        repo=repo,
        git=None if (args.no_git or args.dry_run) else Git(ROOT),
        forge=None if (args.no_git or args.dry_run) else Forge(root=ROOT),
        policy=service.policy(),
        accounts=service.sources(),
        configs={c["official_id"]: c for c in repo.catalog_configurations()},
        signatures=repo.signatures(),
        dry_run=args.dry_run,
        report=not args.no_report,
    )
    # Said once, up front: which way the borders are being drawn is the first
    # thing to know about a map that looks different from yesterday's.
    wanted = smooth_borders(ctx.policy)
    if wanted is None:
        ctx.log("borders: the service said nothing about smoothing; the compiler's default applies")
    elif not compiler_takes_smooth():
        ctx.log(f"borders: the administrator set smoothing {'on' if wanted else 'off'}, but the installed "
                "compiler is from before it could smooth and compiles the evidence as recorded")
    else:
        ctx.log(f"borders: smoothing {'on' if wanted else 'off'} (compile.smooth_borders)")
    if args.publish_existing:
        count = publish_existing(ctx)
        print(f"{count} circuit{'' if count == 1 else 's'} published")
        return 0
    ok, _ = run(ctx, args.official_id.strip())
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
