"""Stage 3 — Translator: SAS → runnable pandas Python, LLM-assisted (CLAUDE.md §3.3).

Translates each ``.sas`` file into a runnable pandas ``.py`` that reads its inputs
from and writes its outputs to the parquet WORK/libname store (§4), mirroring the
source tree 1:1. The original SAS is preserved as a header comment block in each
output file (audit/traceability — CLAUDE.md §9).

This phase's success criterion is **execution, not correctness**: a translated file
is ``translated_ok`` when it RUNS without raising. Output-value correctness is
checked later by the Validator against inputs + expected outputs — this stage does
**not** inspect, compare, or validate any produced data.

Flow
----
1. **Mirror** the codebase into ``<built-dir>/<basename>/`` (non-``.sas`` files
   copied verbatim; each ``.sas`` becomes a ``.py``).
2. **Translate** programs in ``graph.json``'s ``program_execution_order``: assemble
   the program's context slice + original SAS, call the LLM, write the module.
3. **Run-and-debug** each translated file in dependency order via the subprocess
   harness (:mod:`sas2py.runner`), up to ``--max-attempts``. On the first
   unrecoverable failure, verification halts but translation of the remaining
   programs continues so the mirror stays complete.

Consumes ``inventory.json``, ``graph.json``, and ``context/<program>.md`` from the
output dir (it does **not** re-parse SAS); produces the built mirror and
``translation_report.{json,md}``.

OPEN QUESTION: this namespaces the mirror under ``<built-dir>/<basename>/`` so
``built/`` can later hold sibling subfolders — a refinement of CLAUDE.md §8, which
shows ``built/`` as the mirror root directly.

OPEN QUESTION: v1 halt is coarse — the first unrecoverable failure stops ALL
further verification. A finer policy would skip only the failed program's
downstream dependents (via ``graph.json`` depends_on) and keep verifying
independent branches.

OPEN QUESTION: the Stage 4 orchestrator (``sas2py.stages.orchestrator``) is now the
**canonical pipeline executor** and persists outputs; it supersedes this stage's
in-order run-driver. This stage's per-file run/debug loop is retained only as
*translation verification* (does the module run in isolation) + LLM repair — it
runs each file in the shared run harness in FLAT (non-isolated) datastore mode and
does NOT model per-program WORK isolation or cross-program lineage. A cleaner split
would make the translator translate + statically validate only, moving all
execution to the orchestrator and runtime repair to the Debugger (§3.6); kept as-is
here so LLM repair has a home until the Debugger lands.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import logging
import shutil
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sas2py.config import Config, load_config, load_secrets
from sas2py.llm.client import CompletionClient, LLMClient, LLMError
from sas2py.llm.prompts import (
    build_debug_prompt,
    build_system_guide,
    build_translation_prompt,
)
from sas2py.runner import repo_root, run_script
from sas2py.telemetry import PURPOSE_DEBUG, PURPOSE_TRANSLATE

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sas2py.telemetry import Telemetry

logger = logging.getLogger(__name__)

# Per-file status vocabulary.
STATUS_OK = "translated_ok"        # ran to completion (exit 0)
STATUS_FLOW_FAILED = "flow_failed"  # still errored after max attempts
STATUS_UNVERIFIED = "unverified"    # translated to disk but not run
STATUS_TRANSLATE_ERROR = "translate_error"  # could not produce a module


@dataclass
class FileOutcome:
    """Per-file translation/verification record (one row of the report)."""

    program_id: str
    relative_path: str
    py_relpath: str
    status: str
    attempts: int = 0
    ran: bool = False
    last_error: str | None = None
    note: str | None = None


@dataclass
class TranslationResult:
    """The whole-run result (folded into the report)."""

    codebase: str
    built_dir: str
    generated_at: str
    outcomes: list[FileOutcome] = field(default_factory=list)
    halted_at: str | None = None
    ran_loop: bool = True


# ---------------------------------------------------------------------------
# Inventory / graph loading (consumes Stage 1/2 artifacts; no SAS re-parsing)
# ---------------------------------------------------------------------------


def _load_artifacts(output_dir: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    inv_path = output_dir / "inventory.json"
    graph_path = output_dir / "graph.json"
    if not inv_path.is_file():
        raise FileNotFoundError(f"{inv_path} not found — run `sas2py inventory` first.")
    if not graph_path.is_file():
        raise FileNotFoundError(f"{graph_path} not found — run `sas2py graph` first.")
    return (
        json.loads(inv_path.read_text(encoding="utf-8")),
        json.loads(graph_path.read_text(encoding="utf-8")),
    )


def _program_index(inv: dict[str, Any]) -> tuple[dict[str, str], dict[str, list[str]]]:
    """Return ``program_id -> relative_path`` and ``program_id -> [proc ids]``."""
    rel: dict[str, str] = {}
    procs: dict[str, list[str]] = {}
    for node in inv.get("nodes", []):
        if node.get("kind") == "program":
            rel[node["id"]] = node["source"]["relative_path"]
        elif node.get("kind") == "proc":
            procs.setdefault(node["program"], []).append(node["id"])
    return rel, procs


def _safe_program(program_id: str) -> str:
    """Filesystem-safe slug for a program id (matches the graph stage's slices)."""
    out = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in program_id)
    return out.strip("_") or "program"


def _load_context_slice(output_dir: Path, program_id: str) -> str:
    path = output_dir / "context" / f"{_safe_program(program_id)}.md"
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return ""


def _load_lessons(output_dir: Path) -> tuple[str, dict[str, str]]:
    """Load feedback lessons from a previous run (CLAUDE.md §2 feedback loop).

    Returns ``(global_text, {program_id: per_program_text})`` from
    ``output/lessons.json`` (written by :mod:`sas2py.stages.feedback`). Empty on a
    first run — the translator then behaves exactly as before.
    """
    path = output_dir / "lessons.json"
    if not path.is_file():
        return "", {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:  # pragma: no cover - defensive
        logger.warning("could not read lessons.json: %s", exc)
        return "", {}
    return str(doc.get("global", "")), dict(doc.get("programs", {}))


def _maybe_step(telemetry: "Telemetry | None", name: str):
    """Telemetry step context for a program, or a no-op when telemetry is absent."""
    return telemetry.step(name) if telemetry is not None else nullcontext()


def _augment_context(context: str, program_lessons: str) -> str:
    """Append a program's prior-run lessons to its context slice (if any)."""
    if not program_lessons or not program_lessons.strip():
        return context
    block = (
        "## Lessons learned from the previous run (apply to match the reference)\n"
        f"{program_lessons.strip()}\n"
    )
    return f"{context}\n\n{block}" if context.strip() else block


def _read_source(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc).replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


# ---------------------------------------------------------------------------
# Step A — mirror the codebase
# ---------------------------------------------------------------------------


def _clean_work(work: Path) -> None:
    """Empty the WORK store for a clean run, preserving dotfiles (e.g. ``.gitkeep``)."""
    work.mkdir(parents=True, exist_ok=True)
    for child in work.iterdir():
        if child.name.startswith("."):
            continue
        if child.is_dir():
            shutil.rmtree(child)
        else:
            child.unlink()


def mirror_codebase(codebase_folder: Path, built_basename: Path) -> None:
    """Copy non-``.sas`` files verbatim into the mirror (``.sas`` become ``.py``).

    Creates the directory structure of ``codebase_folder`` under
    ``built_basename``. ``.sas`` files are intentionally skipped here — the
    translation step writes a ``.py`` of the same stem.
    """
    built_basename.mkdir(parents=True, exist_ok=True)
    for src in sorted(codebase_folder.rglob("*")):
        rel = src.relative_to(codebase_folder)
        dest = built_basename / rel
        if src.is_dir():
            dest.mkdir(parents=True, exist_ok=True)
        elif src.suffix.lower() != ".sas":
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)


# ---------------------------------------------------------------------------
# Module assembly
# ---------------------------------------------------------------------------


def render_module(
    relative_path: str,
    program_id: str,
    proc_ids: list[str],
    original_sas: str,
    body: str,
    generated_at: str,
) -> str:
    """Assemble the final ``.py``: a slim provenance header + the generated body.

    The header links the module to its source for audit (CLAUDE.md §9) via the
    relative path, node ids, and a sha256 of the original SAS — but does NOT embed
    the verbatim SAS (the ``.sas`` source remains the system of record).
    """
    sha = hashlib.sha256(original_sas.encode("utf-8")).hexdigest()
    head = [
        "# ============================================================================",
        "# AUTO-GENERATED by sas2py translator (Stage 3) — do not edit by hand.",
        f"# Source        : {relative_path}",
        f"# Program node  : {program_id}",
        f"# Step nodes    : {', '.join(proc_ids) if proc_ids else '(none)'}",
        f"# Source sha256 : {sha}",
        f"# Generated     : {generated_at}",
        "# ============================================================================",
        "",
    ]
    return "\n".join(head) + "\n" + body.rstrip() + "\n"


def _extract_code(text: str) -> str:
    """Pull Python out of an LLM reply, stripping Markdown fences if present."""
    s = text.strip()
    if "```" in s:
        start = s.find("```")
        # skip the opening fence + optional language tag to end of that line
        nl = s.find("\n", start)
        if nl != -1:
            end = s.find("```", nl)
            if end != -1:
                return s[nl + 1 : end].strip()
    return s


# Generated modules must rely on consistent, classic libraries only (pandas + the
# Python standard library); exotic/unstable deps are rejected to minimize runtime
# risk. `sas2py` is allowed for the datastore I/O contract (CLAUDE.md §4).
_ALLOWED_IMPORTS: frozenset[str] = frozenset(
    {
        "sas2py", "pandas", "numpy",
        "math", "statistics", "decimal", "fractions", "random",
        "datetime", "calendar", "time",
        "re", "json", "csv", "string",
        "collections", "itertools", "functools", "operator", "typing", "dataclasses",
    }
)


def _validate_module(code: str) -> list[str]:
    """Statically vet generated code before running it (CLAUDE.md §9 minimize-risk).

    Returns a list of human-readable problems (empty if clean): a syntax error, or
    an import outside the :data:`_ALLOWED_IMPORTS` allowlist. Problems are fed back
    into the repair loop so the LLM fixes them rather than failing at runtime.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"SyntaxError: {exc.msg} (line {exc.lineno})"]

    problems: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""]
        else:
            continue
        for name in names:
            top = name.split(".", 1)[0]
            if top and top not in _ALLOWED_IMPORTS:
                problems.append(
                    f"Disallowed import '{name}': only pandas, numpy and the Python "
                    "standard library are permitted — rewrite using pandas."
                )
    return _dedup_str(problems)


def _dedup_str(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _failed_stub(reason: str) -> str:
    """Body for a file that could not be translated (keeps the mirror complete)."""
    safe = reason.replace('"""', "'''")
    return (
        '"""sas2py: translation failed for this file (see translation_report).\n\n'
        f"{safe}\n"
        '"""\n\n\n'
        "def run():\n"
        f"    raise RuntimeError({reason!r})\n\n\n"
        'if __name__ == "__main__":\n'
        "    run()\n"
    )


# ---------------------------------------------------------------------------
# Translation + run/debug for a single program
# ---------------------------------------------------------------------------


def _translate_body(
    llm: CompletionClient,
    sas_text: str,
    context: str,
    config: Config,
    system: str,
    telemetry: "Telemetry | None" = None,
) -> str:
    """Call the LLM once to translate SAS → a pandas module body."""
    if telemetry is not None:
        telemetry.set_purpose(PURPOSE_TRANSLATE)
    prompt = build_translation_prompt(sas_text, context=context)
    resp = llm.complete(
        prompt,
        system=system,
        max_tokens=config.llm.max_tokens,
        temperature=config.llm.temperature,
    )
    code = _extract_code(resp.text)
    if not code.strip():
        raise LLMError("empty translation returned")
    return code


def _run_and_debug(
    llm: CompletionClient,
    py_path: Path,
    relative_path: str,
    program_id: str,
    proc_ids: list[str],
    sas_text: str,
    context: str,
    body: str,
    *,
    codebase_folder: Path,
    work_dir: Path,
    max_attempts: int,
    generated_at: str,
    config: Config,
    system: str,
    telemetry: "Telemetry | None" = None,
) -> tuple[str, int, str | None]:
    """Validate then run the module; on failure, ask the LLM to fix and retry.

    Each attempt first vets the code statically (syntax + import allowlist,
    CLAUDE.md §9) — cheaper than a subprocess and it keeps exotic libraries out —
    and only runs it when clean. Both static and runtime failures route into the
    same repair loop. Returns ``(status, attempts_used, last_error)``; does NOT
    inspect outputs.
    """
    current_body = body
    last_error: str | None = None
    for attempt in range(1, max_attempts + 1):
        problems = _validate_module(current_body)
        if problems:
            last_error = "Static validation failed:\n- " + "\n- ".join(problems)
        else:
            result = run_script(
                py_path, work_dir=work_dir, input_root=codebase_folder, timeout=300.0
            )
            if result.ok:
                return STATUS_OK, attempt, None
            last_error = result.error_text
        if attempt == max_attempts:
            break
        logger.info(
            "  attempt %d/%d failed for %s; asking LLM to fix the error",
            attempt, max_attempts, relative_path,
        )
        fix_prompt = build_debug_prompt(
            current_body, last_error or "", original_sas=sas_text, context=context
        )
        if telemetry is not None:
            telemetry.set_purpose(PURPOSE_DEBUG)
        try:
            resp = llm.complete(
                fix_prompt,
                system=system,
                max_tokens=config.llm.max_tokens,
                temperature=config.llm.temperature,
            )
            fixed = _extract_code(resp.text)
        except LLMError as exc:
            logger.warning("  LLM fix call failed: %s", exc)
            break
        if fixed.strip():
            current_body = fixed
            py_path.write_text(
                render_module(
                    relative_path, program_id, proc_ids, sas_text, current_body, generated_at
                ),
                encoding="utf-8",
            )
    return STATUS_FLOW_FAILED, max_attempts, (last_error or "no run result")


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def run_translation(
    codebase_folder: Path,
    output_dir: Path,
    built_dir: Path,
    llm: CompletionClient,
    config: Config,
    *,
    max_attempts: int = 5,
    run_loop: bool = True,
    work_dir: Path | None = None,
    telemetry: "Telemetry | None" = None,
) -> TranslationResult:
    """Translate a codebase in dependency order, run/debug each file, write reports.

    Parameters
    ----------
    codebase_folder
        The SAS source root (for original text + ``file:`` input resolution).
    output_dir
        Holds Stage 1/2 artifacts; receives ``translation_report.{json,md}``.
    built_dir
        Mirror container; the mirror lands in ``built_dir/<basename>/``.
    llm
        Any object satisfying :class:`~sas2py.llm.client.CompletionClient` (a real
        client or a test fake).
    config
        Resolved configuration (model/token settings).
    max_attempts
        Per-file run/debug budget.
    run_loop
        If ``False``, only produce the mirror (no run/debug).
    work_dir
        WORK store for the run harness; defaults to ``<repo>/workspace/work``.
    telemetry
        Optional :class:`~sas2py.telemetry.Telemetry` recorder. When given, each
        program is timed as a step and LLM calls are tagged ``translate``/``debug``
        (the ``llm`` is expected to be a
        :class:`~sas2py.telemetry.RecordingClient`). ``None`` leaves behavior
        unchanged.

    Returns
    -------
    TranslationResult
        Per-file outcomes + halt info; also written to disk as the report.
    """
    inv, graph = _load_artifacts(output_dir)
    rel_by_program, procs_by_program = _program_index(inv)
    order: list[str] = graph.get("program_execution_order", [])

    # Feedback loop: a previous validation run may have left lessons. The global
    # lessons augment the system guide; per-program lessons augment each context
    # slice. Both are empty on a first run (no-op).
    global_lessons, program_lessons = _load_lessons(output_dir)
    system_guide = build_system_guide(global_lessons)
    if global_lessons.strip():
        logger.info("applying lessons_learned from a previous run")

    basename = codebase_folder.name
    built_basename = built_dir / basename
    mirror_codebase(codebase_folder, built_basename)

    work = work_dir or (repo_root() / "workspace" / "work")
    if run_loop:
        _clean_work(work)

    generated_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    result = TranslationResult(
        codebase=basename,
        built_dir=str(built_basename),
        generated_at=generated_at,
        ran_loop=run_loop,
    )
    halted = False

    for program_id in order:
        relative_path = rel_by_program.get(program_id)
        if relative_path is None:
            logger.warning("program %s has no source path; skipping", program_id)
            continue
        proc_ids = procs_by_program.get(program_id, [])
        py_relpath = str(Path(relative_path).with_suffix(".py"))
        py_path = built_basename / py_relpath
        py_path.parent.mkdir(parents=True, exist_ok=True)
        sas_text = _read_source(codebase_folder / relative_path)
        context = _augment_context(
            _load_context_slice(output_dir, program_id),
            program_lessons.get(program_id, ""),
        )
        logger.info("translating %s (%s)", relative_path, program_id)

        with _maybe_step(telemetry, program_id):
            # --- translate (always, so the mirror stays complete) ---
            try:
                body = _translate_body(llm, sas_text, context, config, system_guide, telemetry)
            except Exception as exc:  # noqa: BLE001 - record any translate failure
                py_path.write_text(
                    render_module(
                        relative_path, program_id, proc_ids, sas_text,
                        _failed_stub(f"translation error: {exc}"), generated_at,
                    ),
                    encoding="utf-8",
                )
                result.outcomes.append(
                    FileOutcome(program_id, relative_path, py_relpath,
                                STATUS_TRANSLATE_ERROR, last_error=str(exc))
                )
                if not halted:
                    halted = True
                    result.halted_at = program_id
                continue

            py_path.write_text(
                render_module(relative_path, program_id, proc_ids, sas_text, body, generated_at),
                encoding="utf-8",
            )

            # --- verify (run/debug) unless skipped or halted ---
            if not run_loop:
                result.outcomes.append(
                    FileOutcome(program_id, relative_path, py_relpath, STATUS_UNVERIFIED,
                                note="run loop skipped (--no-run)")
                )
                continue
            if halted:
                result.outcomes.append(
                    FileOutcome(program_id, relative_path, py_relpath, STATUS_UNVERIFIED,
                                note=f"verification halted at {result.halted_at}")
                )
                continue

            status, attempts, last_error = _run_and_debug(
                llm, py_path, relative_path, program_id, proc_ids, sas_text, context, body,
                codebase_folder=codebase_folder, work_dir=work, max_attempts=max_attempts,
                generated_at=generated_at, config=config, system=system_guide,
                telemetry=telemetry,
            )
            result.outcomes.append(
                FileOutcome(program_id, relative_path, py_relpath, status,
                            attempts=attempts, ran=True, last_error=last_error)
            )
            if status == STATUS_FLOW_FAILED:
                halted = True
                result.halted_at = program_id
                logger.warning("flow_failed at %s; halting verification", program_id)

    write_reports(result, output_dir)
    return result


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def _status_counts(result: TranslationResult) -> dict[str, int]:
    counts: dict[str, int] = {}
    for o in result.outcomes:
        counts[o.status] = counts.get(o.status, 0) + 1
    return counts


def write_reports(result: TranslationResult, output_dir: Path) -> tuple[Path, Path]:
    """Write ``translation_report.json`` and ``translation_report.md``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "translation_report.json"
    md_path = output_dir / "translation_report.md"

    doc = {
        "codebase": result.codebase,
        "built_dir": result.built_dir,
        "generated_at": result.generated_at,
        "ran_loop": result.ran_loop,
        "halted_at": result.halted_at,
        "status_counts": _status_counts(result),
        "files": [
            {
                "program_id": o.program_id,
                "relative_path": o.relative_path,
                "py_relpath": o.py_relpath,
                "status": o.status,
                "attempts": o.attempts,
                "ran": o.ran,
                "last_error": o.last_error,
                "note": o.note,
            }
            for o in result.outcomes
        ],
    }
    json_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(_render_report_md(result), encoding="utf-8")
    return json_path, md_path


def _render_report_md(result: TranslationResult) -> str:
    counts = _status_counts(result)
    lines: list[str] = [f"# Translation report — `{result.codebase}`", ""]
    summary = " · ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "no files"
    lines.append(f"_Generated {result.generated_at} · {summary}_")
    lines.append("")
    lines.append(
        "Verification was NOT run (mirror only)."
        if not result.ran_loop
        else f"Verification halted at **{result.halted_at}**."
        if result.halted_at
        else "All translated files ran without error."
    )
    lines.append("")
    lines.append("| status | program | source | py | attempts | ran |")
    lines.append("|---|---|---|---|---|---|")
    for o in result.outcomes:
        lines.append(
            f"| {o.status} | `{o.program_id}` | `{o.relative_path}` | "
            f"`{o.py_relpath}` | {o.attempts} | {'yes' if o.ran else 'no'} |"
        )
    lines.append("")

    failed = [o for o in result.outcomes if o.status in (STATUS_FLOW_FAILED, STATUS_TRANSLATE_ERROR)]
    if failed:
        lines.append("## Failures")
        lines.append("")
        for o in failed:
            lines.append(f"### `{o.relative_path}` — {o.status} (attempts: {o.attempts})")
            lines.append("")
            lines.append("```")
            lines.append((o.last_error or "").strip()[:2000] or "(no error captured)")
            lines.append("```")
            lines.append("")
    lines.append(
        "_Note: this stage checks execution only. Output-value correctness is "
        "validated later (CLAUDE.md §2); produced datasets are transient run state._"
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _config_path() -> Path:
    return repo_root() / "config" / "config.yaml"


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the translator stage's argument parser (shared with the dispatcher)."""
    parser = argparse.ArgumentParser(
        prog="sas2py translate",
        description="Stage 3 — translate a SAS codebase to runnable pandas Python.",
    )
    parser.add_argument("--codebase-folder", type=Path, default=None)
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--built-dir", type=Path, default=Path("built"))
    parser.add_argument("--max-attempts", type=int, default=5)
    parser.add_argument("--no-run", action="store_true", help="Mirror only; skip run/debug.")
    parser.add_argument(
        "--smoke-test", action="store_true", help="Only check the Azure LLM client; exit."
    )
    return parser


def _build_real_client(config: Config) -> LLMClient:
    secrets = load_secrets(repo_root() / ".env")
    return LLMClient(config, secrets)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``python -m sas2py.stages.translator``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    config = load_config(_config_path())

    if args.smoke_test:
        try:
            client = _build_real_client(config)
            info = client.smoke_test()
        except LLMError as exc:
            print(f"smoke-test: FAILED to build client — {exc}")
            return 2
        if info["ok"]:
            print(
                f"smoke-test: OK · auth_header={info['auth_header']} · "
                f"model={info['model']} · reply={info['text']!r}"
            )
            return 0
        print(f"smoke-test: FAILED — {info['error']}")
        return 1

    if args.codebase_folder is None or not args.codebase_folder.is_dir():
        logger.error("--codebase-folder is required and must be a directory: %s", args.codebase_folder)
        return 2
    try:
        client = _build_real_client(config)
    except LLMError as exc:
        logger.error("%s", exc)
        return 2
    try:
        result = run_translation(
            args.codebase_folder, args.output_dir, args.built_dir, client, config,
            max_attempts=args.max_attempts, run_loop=not args.no_run,
        )
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2

    counts = _status_counts(result)
    print(
        f"translate: {dict(sorted(counts.items()))} → {result.built_dir} "
        f"(report: {args.output_dir}/translation_report.md)"
    )
    return 1 if result.halted_at else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
