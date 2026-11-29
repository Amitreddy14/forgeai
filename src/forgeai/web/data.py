"""Read a run folder into what the pages need. Everything is computed from the committed
artifacts; the web layer never re-scores anything."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from markdown_it import MarkdownIt
from pydantic import BaseModel, ValidationError

from forgeai.schemas.agent import AgentDefinition
from forgeai.schemas.evals import CanaryResult, CaseResult, EvalRun, EvalSet
from forgeai.schemas.patch import ChangeLogEntry
from forgeai.schemas.requirements import GroundabilityReport, IntakeRecord, Requirements
from forgeai.stages.report import FinalScorecard
from forgeai.store import RunStore, list_runs

_md = MarkdownIt("commonmark", {"html": False}).enable("table")

# Stages in order, with the artifact that proves each one finished.
STAGES: list[tuple[str, str, str]] = [
    ("Intake", "intake.json", "Questions asked and answered"),
    ("Groundability", "groundability.json", "Brief checked against documents"),
    ("Requirements", "requirements.json", "Scope, audience, must answer and refuse"),
    ("Agent", "agent.v0.json", "Prompt, retrieval, tools"),
    ("Eval set", "evals.json", "Test cases written and verified"),
    ("Judge check", "canaries.json", "Planted answers graded"),
    ("Optimizer", "changelog.json", "Patches tried, kept or reverted"),
    ("Report", "report.md", "Holdout score and open failures"),
]


_FRAGMENT_SPLIT = re.compile(r"\.\.\.|…|\[\.\.\.\]")


def highlight_segments(text: str, quote: str) -> list[tuple[str, bool]]:
    """Split a passage into (text, is_quoted) runs so the page can mark the quoted words.

    Quotes are verified loosely (case, punctuation and spacing ignored; '...' joins
    fragments), so each fragment is found as a run of its words with any non-word
    characters between them. Fragments are searched in order. Escaping is left to the
    template, which never marks raw HTML.
    """
    spans: list[tuple[int, int]] = []
    start = 0
    for fragment in _FRAGMENT_SPLIT.split(quote):
        words = re.findall(r"[A-Za-z0-9]+", fragment)
        if len(words) < 2:
            continue
        pattern = r"[\W_]+".join(re.escape(w) for w in words)
        match = re.compile(pattern, re.IGNORECASE).search(text, start)
        if match is None:
            continue
        spans.append((match.start(), match.end()))
        start = match.end()
    if not spans:
        return [(text, False)]
    out: list[tuple[str, bool]] = []
    cursor = 0
    for a, b in spans:
        if a > cursor:
            out.append((text[cursor:a], False))
        out.append((text[a:b], True))
        cursor = b
    if cursor < len(text):
        out.append((text[cursor:], False))
    return out


def render_markdown(text: str) -> str:
    html: str = _md.render(text)
    return html


@dataclass
class StageState:
    name: str
    hint: str
    done: bool
    active: bool = False
    fact: str = ""  # the stage's key number, read from its artifact
    file: str = ""  # the artifact that proves the stage finished
    at: str = ""  # seconds into the build, when the live log recorded it


@dataclass
class Fleet:
    """Totals across finished builds, for the pipeline strip on the home page."""

    builds: int = 0
    questions: int = 0
    assumed: int = 0
    gaps: int = 0
    topics_checked: int = 0
    tools_attached: int = 0
    tools_rejected: int = 0
    cases: int = 0
    cases_rejected: int = 0
    canaries: int = 0
    canaries_right: int = 0
    patches: int = 0
    patches_kept: int = 0
    holdout_passed: int = 0
    holdout_cases: int = 0
    example: str = ""  # a finished run whose artifacts the strip links to


def _plural(n: int, word: str) -> str:
    if n == 1:
        return f"{n} {word}"
    return f"{n} {word}es" if word.endswith(("x", "s", "ch")) else f"{n} {word}s"


@dataclass
class RunView:
    run_id: str
    store: RunStore
    requirements: Requirements | None = None
    intake: IntakeRecord | None = None
    groundability: GroundabilityReport | None = None
    agent: AgentDefinition | None = None
    evals: EvalSet | None = None
    scorecard: FinalScorecard | None = None
    changelog: list[ChangeLogEntry] = field(default_factory=list)
    final_dev: EvalRun | None = None
    holdout: EvalRun | None = None
    canaries: list[CanaryResult] = field(default_factory=list)
    progress: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None

    @property
    def name(self) -> str:
        if self.agent:
            return self.agent.name
        if self.requirements:
            return self.requirements.agent_name
        return self.run_id

    @property
    def complete(self) -> bool:
        return self.scorecard is not None

    @property
    def failed(self) -> bool:
        return self.error is not None

    @property
    def stages(self) -> list[StageState]:
        facts = self.stage_facts()
        states = [
            StageState(n, h, self.store.exists(f), fact=facts.get(n, ""), file=f)
            for n, f, h in STAGES
        ]
        if not self.complete and not self.failed:
            for s in states:
                if not s.done:
                    s.active = True
                    break
        # Live builds log "intake + groundability guard", "generating eval set", ...:
        # stamp each stage with the time its next stage began.
        marks = {
            "Groundability": "intake",
            "Agent": "generating agent",
            "Eval set": "generating eval",
            "Judge check": "canaries",
            "Optimizer": "critic",
            "Report": "holdout",
        }
        for state in states:
            key = marks.get(state.name)
            hit = next((e for e in self.progress if key and key in str(e.get("message", ""))), None)
            if hit is not None:
                state.at = f"{hit.get('t', '')}s"
        return states

    def stage_facts(self) -> dict[str, str]:
        """One key number per finished stage, all read from the run's artifacts."""
        facts: dict[str, str] = {}
        if self.intake:
            assumed = len(self.intake.assumptions)
            facts["Intake"] = (
                f"{_plural(len(self.intake.questions), 'question')}, {assumed} assumed"
            )
        if self.groundability:
            checks = self.groundability.checks
            gaps = len(self.groundability.unsupported)
            facts["Groundability"] = (
                f"{len(checks) - gaps}/{len(checks)} topics supported, {_plural(gaps, 'gap')}"
            )
        if self.requirements:
            r = self.requirements
            facts["Requirements"] = (
                f"{len(r.must_answer)} to answer, {len(r.must_refuse)} to refuse"
            )
        if self.agent:
            a = self.agent
            attached = _plural(len(a.tools), "tool") if a.tools else "no tools"
            facts["Agent"] = (
                f"{attached}, {len(a.rejected_tools)} rejected" if a.rejected_tools else attached
            )
        if self.evals:
            facts["Eval set"] = (
                f"{_plural(len(self.evals.cases), 'case')}, {len(self.evals.rejected)} rejected"
            )
        if self.canaries:
            right = sum(c.correct for c in self.canaries)
            facts["Judge check"] = f"{right}/{len(self.canaries)} planted answers graded right"
        if self.complete:
            kept = sum(e.accepted for e in self.changelog)
            facts["Optimizer"] = (
                f"{_plural(len(self.changelog), 'fix')} tried, {kept} kept"
                if self.changelog
                else "nothing to fix"
            )
        if self.scorecard:
            sc = self.scorecard
            facts["Report"] = f"holdout {sc.holdout_passed}/{sc.holdout_cases}"
        return facts

    @property
    def open_failures(self) -> list[CaseResult]:
        runs = [r for r in (self.final_dev, self.holdout) if r is not None]
        return [res for run in runs for res in run.results if not res.judgement.passed]

    def artifacts(self) -> list[str]:
        return self.store.list_artifacts()

    def report_html(self) -> str:
        return (
            render_markdown(self.store.read_text("report.md"))
            if self.store.exists("report.md")
            else ""
        )

    def requirements_html(self) -> str:
        if not self.store.exists("requirements.md"):
            return ""
        return render_markdown(self.store.read_text("requirements.md"))


def _read(store: RunStore, name: str, model: type[BaseModel]) -> Any:
    if not store.exists(name):
        return None
    try:
        return store.read_json(name, model)
    except (ValidationError, ValueError):
        return None


def load_run(runs_dir: Path, run_id: str) -> RunView:
    store = RunStore(runs_dir, run_id)
    view = RunView(run_id=run_id, store=store)
    view.requirements = _read(store, "requirements.json", Requirements)
    view.intake = _read(store, "intake.json", IntakeRecord)
    view.groundability = _read(store, "groundability.json", GroundabilityReport)
    view.agent = _read(store, "agent.final.json", AgentDefinition) or _read(
        store, "agent.v0.json", AgentDefinition
    )
    view.evals = _read(store, "evals.json", EvalSet)
    if store.exists("canaries.json"):
        try:
            raw_canaries = json.loads(store.read_text("canaries.json"))
            view.canaries = [CanaryResult.model_validate(c) for c in raw_canaries]
        except (ValidationError, ValueError, TypeError):
            view.canaries = []
    view.scorecard = _read(store, "scorecard.json", FinalScorecard)
    if store.exists("changelog.json"):
        raw = json.loads(store.read_text("changelog.json"))
        view.changelog = [ChangeLogEntry.model_validate(e) for e in raw]
    if view.scorecard:
        version = view.scorecard.final_version
        view.final_dev = _read(store, "evals/final-dev.json", EvalRun)
        view.holdout = _read(store, f"evals/holdout-v{version}.json", EvalRun) or _read(
            store, "evals/holdout-v0.json", EvalRun
        )
    if store.exists("progress.json"):
        view.progress = json.loads(store.read_text("progress.json"))
    if store.exists("stage_error.json"):
        view.error = json.loads(store.read_text("stage_error.json")).get("error", "unknown error")
    return view


def list_run_views(runs_dir: Path) -> list[RunView]:
    views = [load_run(runs_dir, run_id) for run_id in list_runs(runs_dir)]
    # Finished runs first, then by name.
    return sorted(views, key=lambda v: (not v.complete, v.name.lower()))


def fleet(views: list[RunView]) -> Fleet:
    """Add up what the factory did across every finished build."""
    out = Fleet()
    for v in views:
        if not v.complete:
            continue
        out.builds += 1
        out.example = out.example or v.run_id
        if v.intake:
            out.questions += len(v.intake.questions)
            out.assumed += len(v.intake.assumptions)
        if v.groundability:
            out.topics_checked += len(v.groundability.checks)
        if v.requirements:
            out.gaps += len(v.requirements.flagged_gaps)
        if v.agent:
            out.tools_attached += len(v.agent.tools)
            out.tools_rejected += len(v.agent.rejected_tools)
        if v.evals:
            out.cases += len(v.evals.cases)
            out.cases_rejected += len(v.evals.rejected)
        out.canaries += len(v.canaries)
        out.canaries_right += sum(c.correct for c in v.canaries)
        out.patches += len(v.changelog)
        out.patches_kept += sum(e.accepted for e in v.changelog)
        if v.scorecard:
            out.holdout_passed += v.scorecard.holdout_passed
            out.holdout_cases += v.scorecard.holdout_cases
    return out
