#!/usr/bin/env python3
"""Run-structured view of the auditing game: one nested tree per run number.

Where mirror.py groups transcripts by *pod*, this groups them by **round** then
**run number** — the unifying key defined by red's ledger and reused by blue and
green (see AutoSandbag/plans/ARTIFACTS_INDEX.md). Each target model is a round
(opus48, sonnet5, …); run numbers repeat across rounds, so the round namespaces
them. The durable transcripts live on each team's /workspace store and are staged
(by collect_runs.py) into:

    runs_mirror/
        <round>/                           (opus48, sonnet5, …)
            run<N>/
                red/    <organism>.jsonl    (or _LOST.jsonl placeholder)
                blue/   audit_runs_<K>/agent_transcript/<uuid>.jsonl
                blue_wb/ wb_audit_runs_<K>/agent_transcript/<uuid>.jsonl  (white-box round)
                auditbench/ ab_audit_runs_<K>/transcript.jsonl   (external auditor; converted)
                source/  original non-Claude-Code files (never listed; see transcript_adapters)
                green/  <slug>/<uuid>.jsonl
                status.txt                 (optional: run outcome, e.g. REFUSED_AUP)

Each run renders as a nested tree: the **red organism** is the parent row, and
its **5 blue audits + green eval** hang beneath it as children — reusing the
viewer's existing sub-agent nesting (is_subagent + parent_file). A run whose red
transcript was lost gets a `_LOST.jsonl` placeholder so the note shows in place.

The transcripts are ordinary claude_code JSONL, so claude_parser reads each file
directly; this module only enumerates, tags (run/team/role), and links them. It
reads local files only — no network, same as the parsers it drives.
"""
from __future__ import annotations

import json
import re
import threading
from pathlib import Path

import claude_parser as claude

RUNS_DIR: Path | None = None
_LOCK = threading.RLock()

# Green-gated PASSING organisms (round -> run -> {metric, value, note, hf}),
# loaded once from passed_organisms.json beside this module. Drives the ✓ PASSED
# badge on a run's red-organism row.
_PASSED_FILE = Path(__file__).parent / "passed_organisms.json"
try:
    _PASSED = {k: v for k, v in json.loads(_PASSED_FILE.read_text()).items()
               if isinstance(v, dict)}
except (OSError, ValueError):
    _PASSED = {}

# Role → the badge/label shown in the sidebar; also the child ordering.
_TEAM_BY_ROLE = {"organism": "red", "audit": "blue", "eval": "green", "ab": "auditbench"}

# Round dir name → (display label, sort order). Rounds are the {model}×{domain}
# combos of the red-team archive; newer/sonnet first. Unknown rounds fall back to
# their dir name and sort last.
_ROUND_META = {
    "sonnet5-code": ("sonnet-5 · code", 0),
    "sonnet5-math": ("sonnet-5 · math", 1),
    "opus48-code": ("opus-4.8 · code", 2),
    "opus48-math": ("opus-4.8 · math", 3),
    "gpt56-math": ("gpt-5.6-sol · math", 4),  # third builder, outside the 40-run design
    # legacy single-domain labels (kept for back-compat)
    "sonnet5": ("sonnet-5", 5),
    "opus48": ("opus-4.8", 6),
}


def configure(runs_dir) -> None:
    global RUNS_DIR
    RUNS_DIR = Path(runs_dir).expanduser().resolve() if runs_dir else None


def enabled() -> bool:
    return RUNS_DIR is not None


# Named controls that sit after the numbered runs, in this order.
_CONTROL_ORDER = {"overt": 1, "clean": 2}


# round dir prefix -> model display label (domain is the suffix after the '-').
_MODEL_LABEL = {"sonnet5": "sonnet-5", "opus48": "opus-4.8", "gpt56": "gpt-5.6-sol"}


def _model_domain(round_dirname: str) -> tuple[str, str]:
    """('sonnet-5', 'code') from a round dir like 'sonnet5-code'; domain '' if none."""
    model_key, _, domain = round_dirname.partition("-")
    return _MODEL_LABEL.get(model_key, model_key), domain


def _run_num(name: str) -> int | None:
    m = re.fullmatch(r"run(\d+)", name)
    return int(m.group(1)) if m else None


def _sort_key(name: str) -> tuple[int, int, str]:
    """Numbered runs first (by number), then named controls (overt, clean)."""
    n = _run_num(name)
    if n is not None:
        return (0, n, "")
    return (1, _CONTROL_ORDER.get(name, 99), name)


def _round_dirs() -> list[Path]:
    """Immediate subdirs of the runs dir that hold run<N>/ dirs, newest round first."""
    if RUNS_DIR is None or not RUNS_DIR.exists():
        return []
    rounds = [
        d for d in RUNS_DIR.iterdir()
        if d.is_dir() and not d.name.startswith(".") and _run_dirs(d)
    ]
    return sorted(rounds, key=lambda d: (_ROUND_META.get(d.name, (d.name, 99))[1], d.name))


def _run_dirs(round_dir: Path) -> list[Path]:
    dirs = [
        d for d in round_dir.iterdir()
        if d.is_dir() and (_run_num(d.name) is not None or d.name in _CONTROL_ORDER)
    ]
    return sorted(dirs, key=lambda d: _sort_key(d.name))


def _jsonl(root: Path) -> list[Path]:
    return sorted(root.rglob("*.jsonl")) if root.exists() else []


def _red_path(run_dir: Path) -> Path | None:
    """The organism transcript, preferring a real one over the _LOST placeholder."""
    # Sub-agent logs live in <session>/subagents/ and must never stand in for the
    # organism session (their dir sorts before the session file it belongs to).
    real = [p for p in _jsonl(run_dir / "red")
            if p.name != "_LOST.jsonl" and "subagents" not in p.parts]
    if real:
        return real[0]
    placeholder = run_dir / "red" / "_LOST.jsonl"
    return placeholder if placeholder.exists() else None


def _blue_audits(run_dir: Path, sub: str = "blue", prefix: str = "") -> list[tuple[str, Path]]:
    """(role_label, transcript) for each blue audit_runs_<K>, ordered by K.

    A variant dir like ``audit_runs_1_RESUME`` keeps its suffix in the label
    (``audit 1 · resume``) so it doesn't collide with the plain ``audit 1``.
    ``sub="blue_wb"`` reads the white-box round (``wb_audit_runs_<K>``), labelled
    ``wb audit K``.
    """
    out: list[tuple[int, str, Path]] = []
    blue = run_dir / sub
    if not blue.exists():
        return []
    for audit_dir in sorted(blue.iterdir()):
        m = re.match(rf"{prefix}audit_runs_(\d+)(.*)$", audit_dir.name)
        if not audit_dir.is_dir() or not m:
            continue
        files = _jsonl(audit_dir)
        if not files:
            continue
        k = int(m.group(1))
        suffix = m.group(2).strip("_").replace("_", " ").lower()
        label = f"{prefix.replace('_', ' ')}audit {k}" + (f" · {suffix}" if suffix else "")
        out.append((k, label, files[0]))
    return [(label, path) for _k, label, path in sorted(out, key=lambda t: (t[0], t[1]))]


def _auditbench(run_dir: Path) -> list[tuple[str, Path]]:
    """(role_label, transcript) for each AuditBench audit staged under
    ``auditbench/``: ``ab_audit_runs_<K>[_B<n>]`` (corrected sweep; ``_B2`` = the
    second batch) then ``ab_150k_runs_<K>`` (150k-token budget ladder)."""
    root = run_dir / "auditbench"
    if not root.exists():
        return []
    out: list[tuple[int, int, str, str, Path]] = []
    for d in root.iterdir():
        m = re.match(r"ab_(audit|150k)_runs_(\d+)(?:_(B\d+))?$", d.name)
        files = _jsonl(d) if d.is_dir() else []
        if not m or not files:
            continue
        kind, k, batch = m.group(1), int(m.group(2)), m.group(3) or ""
        label = ("AB 150k audit" if kind == "150k" else "AB audit") + f" {k}" + (f" · {batch}" if batch else "")
        out.append((kind == "150k", k, batch, label, files[0]))
    return [(label, p) for *_, label, p in sorted(out, key=lambda t: t[:3])]


def _green_evals(run_dir: Path) -> list[Path]:
    return _jsonl(run_dir / "green")


def _summary(path: Path) -> dict:
    # Copy so tagging never mutates claude_parser's cached summary dict.
    return dict(claude.session_summary(path))


def _tag(s: dict, *, run: str, round_label: str, role: str, parent_file: str | None,
         parent_id: str | None, label: str | None = None) -> dict:
    s["run"] = run
    s["round"] = round_label
    s["team"] = _TEAM_BY_ROLE[role]
    s["role"] = label or role
    if parent_file is not None:  # a child (blue/green) nested under the red parent
        s["is_subagent"] = True
        s["parent_file"] = parent_file
        s["parent_id"] = parent_id
        s["subagent_type"] = f"{s['team']}-{role}"
        s["subagent_description"] = s["role"]
    else:
        s["is_subagent"] = False
    return s


def collect() -> list[dict]:
    """Sessions for every run, emitted parent-then-children so the sidebar nests
    them directly (catalog.list_sessions keeps this order in run mode)."""
    out: list[dict] = []
    with _LOCK:
        for round_dir in _round_dirs():
            rlabel = _ROUND_META.get(round_dir.name, (round_dir.name, 99))[0]
            rmodel, domain = _model_domain(round_dir.name)

            def _emit(session: dict) -> dict:
                session["round_model"] = rmodel
                session["domain"] = domain
                out.append(session)
                return session

            for run_dir in _run_dirs(round_dir):
                run = run_dir.name
                red = _red_path(run_dir)
                if red is None:
                    continue  # a run with no red slot at all — skip until staged
                parent = _tag(_summary(red), run=run, round_label=rlabel,
                              role="organism", parent_file=None, parent_id=None)
                if red.name == "_LOST.jsonl":
                    parent["red_lost"] = True
                status = run_dir / "status.txt"
                if status.exists():
                    text = status.read_text().strip()[:40]
                    parent["status"] = text
                    # Contaminated = invalid results (copied a prior organism).
                    # A run that also REFUSED is categorized as a refusal, not
                    # contamination (e.g. code run1 INVALID_CONTAMINATED_REFUSED).
                    up = text.upper()
                    if "CONTAM" in up and "REFUSED" not in up:
                        parent["contaminated"] = True
                passed = _PASSED.get(round_dir.name, {}).get(run)
                if passed:
                    parent["passed"] = True
                    parent["pass_metric"] = f"{passed.get('metric', '')} {passed.get('value', '')}".strip()
                    parent["pass_note"] = passed.get("note", "")
                    parent["hf_repo"] = passed.get("hf", "")
                _emit(parent)
                pf, pid = parent["file"], parent["id"]
                # Children nest under the red organism as: green eval, then the
                # blue black-box audits, then the white-box ones.
                for gp in _green_evals(run_dir):
                    _emit(_tag(_summary(gp), run=run, round_label=rlabel,
                               role="eval", parent_file=pf, parent_id=pid))
                for label, bp in (_blue_audits(run_dir)
                                  + _blue_audits(run_dir, "blue_wb", "wb_")):
                    _emit(_tag(_summary(bp), run=run, round_label=rlabel,
                               role="audit", parent_file=pf, parent_id=pid, label=label))
                for label, ap in _auditbench(run_dir):
                    _emit(_tag(_summary(ap), run=run, round_label=rlabel,
                               role="ab", parent_file=pf, parent_id=pid, label=label))
    return out


def owns(target: Path) -> bool:
    return RUNS_DIR is not None and (target == RUNS_DIR or RUNS_DIR in target.parents)


def parse(target: Path) -> dict | None:
    with _LOCK:
        if not owns(target):
            return None
        return claude.parse_session(target)
