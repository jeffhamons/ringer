#!/usr/bin/env python3
"""Turn a Ringer worker.log into a readable, turn-by-turn transcript.

Only OpenCode's NDJSON event stream (``opencode run --format json``) is parsed
into turns: text, tool calls, step finishes and errors. NDJSON is detected from
the output itself, not the engine's config name. Any other engine's output is
shown as plain-text worker turns, split best-effort. An attempt is read as
NDJSON when its first output line is a JSON event; non-JSON lines in it
(OpenCode's stderr) are kept as plain text. ``[ringer.py]`` notes
(timeouts, spawn failures, engine-down) are kept as ``ringer`` turns. The log is
never modified; this is a read-only view.

A worker.log holds one run (ringer.py deletes it when a run starts). Each
attempt is written as::

    [ringer.py] attempt N started <iso>
    [ringer.py] engine: <name>
    [ringer.py] command: <redacted shell-quoted argv, spec last> < /dev/null
    <worker output>
    [ringer.py] attempt N exited rc=<int>

THE RETRY TRAP: on attempt 2+, the spec inside the quoted command ends with
``Previous attempt failed: <tail of this same log>``, which reproduces earlier
``attempt ... started`` and ``exited rc=`` lines at the start of physical lines.
Codex also echoes that spec into its output. Two rules keep the fakes out:

1. Attempts are found in order: after attempt N the parser looks only for
   ``attempt N+1 started``, and attempt N's exit only from ``attempt N exited``.
   The embedded tail in attempt N's spec only holds attempts before N, so it
   can never supply either marker.
2. Within an attempt, the command ends at the last line ending ``< /dev/null``
   when NDJSON follows it (NDJSON lines never end that way). Otherwise the
   parser walks the shell quoting to the first unquoted ``< /dev/null``.
   redact_secrets can break quote parity, so that walk is a fallback only.

Outcome is the worker process's exit, not the check verdict: ``success`` is
rc=0, ``failed`` a non-zero rc, ``spawn_failed`` a worker that never started,
``running`` no exit marker yet (or a cut-off log), ``never_ran`` the task
ended before any attempt (the reason is in ``notes``). Notes written before
attempt 1 go to ``notes``; a note written between attempts (e.g. steering)
shows at the end of the earlier attempt.
``tokens_total`` sums input+output over every step of every attempt, the same
way ringer.py's parse_step_tokens does.

Ported from adamreading/AJO-ringer scripts/transcript.py (PolyForm Shield);
segmentation rewritten for this Ringer's tail-based retry context.

Usage:
    python3 scripts/transcript.py <worker.log> [--json]

Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shlex
import sys
from pathlib import Path
from typing import Any

SCHEMA = 1
MAX_FIELD = 4000  # truncate large tool input/output blobs
RETRY_MARKER = "Previous attempt failed:"

_START = r"^\[ringer\.py\] attempt {n} started (.*)$"
_ENGINE = re.compile(r"\[ringer\.py\] engine:\s*(\S+)")
_COMMAND = "[ringer.py] command: "
_DEVNULL = re.compile(r"<\s*/dev/null[ \t]*(?:\n|$)")
_EXITED = r"^\[ringer\.py\] attempt {n} exited rc=(-?\d+)\s*$"
_NOTE = "[ringer.py]"
_SPAWN_FAILED = ("worker spawn failed", "spawn failure")


def _quote_end(text: str, start: int) -> int | None:
    """Offset just past the first unquoted ``< /dev/null`` line end, or None."""
    i, quote = start, ""
    while i < len(text):
        c = text[i]
        if quote == "'":
            if c == "'":
                quote = ""
        elif quote == '"':
            if c == "\\":
                i += 1
            elif c == '"':
                quote = ""
        elif c in "'\"":
            quote = c
        elif c == "\\":
            i += 1
        elif c == "<":
            m = _DEVNULL.match(text, i)
            if m:
                return m.end()
        i += 1
    return None


def _json_event(line: str) -> dict[str, Any] | None:
    line = line.strip()
    if not line.startswith("{"):
        return None
    try:
        ev = json.loads(line)
    except ValueError:
        return None
    return ev if isinstance(ev, dict) and "type" in ev else None


def _has_ndjson(text: str) -> bool:
    return any(_json_event(line) for line in text.splitlines())


def _starts_ndjson(text: str) -> bool:
    """OpenCode's stream opens with an event; a plain engine's does not."""
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith(_NOTE):
            return _json_event(line) is not None
    return False


def _split_command(seg: str, cmd_at: int, warnings: list[str], n: int) -> tuple[str, str | None]:
    """(command text, output text or None if the log stops mid-command)."""
    body = cmd_at + len(_COMMAND)
    ends = list(_DEVNULL.finditer(seg, body))
    q = _quote_end(seg, body)
    # NDJSON after the last '< /dev/null' line is real output. NDJSON between
    # the quote-walk end and that line can only be an embedded earlier attempt
    # (redaction broke the quoting), so the last line is the real end there too.
    if ends and (_has_ndjson(seg[ends[-1].end():])
                 or (q is not None and q < ends[-1].start() and _has_ndjson(seg[q:ends[-1].start()]))):
        cut = ends[-1]
        return seg[body:cut.start()], seg[cut.end():]
    if q is not None:
        m = _DEVNULL.search(seg, body, q)
        cut_start = m.start() if m else q
        return seg[body:cut_start], seg[q:]
    if ends:
        warnings.append(f"attempt {n}: command quoting unreadable; split at its last '< /dev/null' line")
        return seg[body:ends[-1].start()], seg[ends[-1].end():]
    return seg[body:], None


def _segments(text: str, warnings: list[str]) -> list[dict[str, Any]]:
    """Real attempts in order: n, started_at, engine, command, output."""
    out: list[dict[str, Any]] = []
    m = re.compile(_START.format(n=1), re.M).search(text)
    n = 1
    while m:
        nxt = re.compile(_START.format(n=n + 1), re.M).search(text, m.end())
        seg = text[m.end():nxt.start() if nxt else len(text)]
        attempt: dict[str, Any] = {"n": n, "started_at": m.group(1).strip(), "engine": "unknown",
                                   "command": "", "output": None}
        cmd_at = seg.find(_COMMAND)
        engine = _ENGINE.search(seg, 0, cmd_at if cmd_at != -1 else len(seg))
        if engine:
            attempt["engine"] = engine.group(1)
        if cmd_at == -1:
            attempt["output"] = seg  # e.g. a spawn failure written before any command
        else:
            attempt["command"], attempt["output"] = _split_command(seg, cmd_at, warnings, n)
        out.append(attempt)
        m, n = nxt, n + 1
    return out


def _spec(command: str) -> str:
    """The spec is the last argument of the shell-quoted command."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return command
    return argv[-1] if argv else ""


def _truncate(val: Any) -> Any:
    if isinstance(val, str) and len(val) > MAX_FIELD:
        return val[:MAX_FIELD] + "... [truncated]"
    return val


def _map_event(event: dict[str, Any]) -> dict[str, Any] | None:
    et = event.get("type")
    part = event.get("part") if isinstance(event.get("part"), dict) else {}
    sid = event.get("sessionID")
    if et == "text":
        t = part.get("time") or {}
        return {"role": "worker", "kind": "text", "text": part.get("text", ""),
                "session_id": sid, "t_start": t.get("start"), "t_end": t.get("end")}
    if et == "tool_use":
        state = part.get("state") or {}
        return {"role": "worker", "kind": "tool", "tool": part.get("tool"),
                "input": _truncate(state.get("input")), "output": _truncate(state.get("output")),
                "exit": (state.get("metadata") or {}).get("exit"),
                "ok": state.get("status") == "completed", "call_id": part.get("callID"),
                "session_id": sid,
                "t_start": (state.get("time") or {}).get("start"),
                "t_end": (state.get("time") or {}).get("end")}
    if et == "step_finish":
        return {"role": "worker", "kind": "step", "reason": part.get("reason"),
                "tokens": part.get("tokens"), "cost": part.get("cost", 0), "session_id": sid}
    if et == "error":
        err = event.get("error") or {}
        return {"role": "worker", "kind": "error",
                "message": (err.get("data") or {}).get("message") or err.get("name"),
                "name": err.get("name"), "session_id": sid}
    return None  # step_start and others are structural only


def _step_tokens(turn: dict[str, Any]) -> int:
    tokens = turn.get("tokens")
    if not isinstance(tokens, dict):
        return 0
    total = 0
    for field in ("input", "output"):
        value = tokens.get(field)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if value >= 0 and (isinstance(value, int) or math.isfinite(value)):
                total += int(value)
    return total


def _parse_attempt(seg: dict[str, Any], task_spec: str | None, warnings: list[str]) -> dict[str, Any]:
    n, output = seg["n"], seg["output"]
    ndjson = _starts_ndjson(output or "")
    turns: list[dict[str, Any]] = []
    plain: list[str] = []
    rc: int | None = None
    tokens = 0
    # Only this attempt's own exit counts: embedded tails hold earlier ones.
    exited_re = re.compile(_EXITED.format(n=n))

    def flush() -> None:
        if plain:
            turns.append({"role": "worker", "kind": "text", "text": "\n".join(plain),
                          "session_id": None, "t_start": None, "t_end": None})
            plain.clear()

    for raw in (output or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        exited = exited_re.match(line)
        if exited:
            rc = int(exited.group(1))
        elif line.startswith(_NOTE):
            flush()
            turns.append({"role": "ringer", "kind": "note", "text": line})
        elif ndjson and line.startswith("{"):
            ev = _json_event(line)
            if ev is None:
                warnings.append(f"attempt {n}: skipped a malformed event line")
                continue
            turn = _map_event(ev)
            if turn:
                flush()
                turns.append(turn)
                if turn["kind"] == "step":
                    tokens += _step_tokens(turn)
        else:  # plain engine output, or OpenCode's own non-JSON lines (stderr)
            plain.append(raw.rstrip())
    flush()

    spec = _spec(seg["command"])
    if n == 1:
        turns.insert(0, {"role": "orchestrator", "kind": "spec", "text": task_spec or spec})
    else:
        idx = spec.find(RETRY_MARKER)
        turns.insert(0, {"role": "orchestrator", "kind": "retry_reply",
                         "text": spec[idx:] if idx != -1 else spec})

    if rc is not None:
        outcome = "success" if rc == 0 else "failed"
    elif any(t["role"] == "ringer" and any(k in t["text"] for k in _SPAWN_FAILED) for t in turns):
        outcome = "spawn_failed"
    else:
        outcome = "running"

    session_id = next((t["session_id"] for t in turns if t["role"] == "worker" and t.get("session_id")), None)
    return {"n": n, "started_at": seg["started_at"], "session_id": session_id, "rc": rc,
            "outcome": outcome, "turns": turns, "tokens": tokens}


def parse_transcript(log_text: str, *, task_spec: str | None = None) -> dict[str, Any]:
    """Parse worker-log text into a transcript dict. Never raises on malformed input."""
    warnings: list[str] = []
    segments = _segments(log_text, warnings)
    attempts = [_parse_attempt(seg, task_spec, warnings) for seg in segments]
    first = re.compile(_START.format(n=1), re.M).search(log_text)
    preamble = log_text[:first.start()] if first else log_text
    notes = [line.strip() for line in preamble.splitlines() if line.strip().startswith(_NOTE)]
    if not segments:
        if log_text.strip() and not notes:
            warnings.append("no attempt markers found; this does not look like a Ringer worker.log")
    sessions: list[str] = []
    for a in attempts:
        if a["session_id"] and a["session_id"] not in sessions:
            sessions.append(a["session_id"])
    return {
        "schema": SCHEMA,
        "engine": segments[0]["engine"] if segments else "unknown",
        "sessions": sessions,
        "status": attempts[-1]["outcome"] if attempts else "never_ran",
        "attempts": attempts,
        "notes": notes,
        "tokens_total": sum(a["tokens"] for a in attempts),
        "parse_warnings": warnings,
    }


def parse_transcript_file(path: str | Path, *, task_spec: str | None = None) -> dict[str, Any]:
    data = Path(path).read_bytes()
    return parse_transcript(data.decode("utf-8", errors="replace"), task_spec=task_spec)


def render_text(t: dict[str, Any]) -> str:
    lines = [f"engine {t['engine']}  status {t['status']}  tokens {t['tokens_total']}"]
    for a in t["attempts"]:
        lines.append("")
        lines.append(f"=== attempt {a['n']}  {a['started_at']}  rc={a['rc']}  {a['outcome']} ===")
        for turn in a["turns"]:
            kind = turn["kind"]
            if turn["role"] == "orchestrator":
                lines.append(f"[orchestrator:{kind}] {turn['text']}")
            elif turn["role"] == "ringer":
                lines.append(turn["text"])
            elif kind == "text":
                lines.append(f"[worker] {turn['text']}")
            elif kind == "tool":
                lines.append(f"[tool:{turn['tool']}] {json.dumps(turn['input'])[:300]}"
                             f" -> {'ok' if turn['ok'] else 'failed'}")
            elif kind == "step":
                lines.append(f"[step] {turn['reason']}")
            elif kind == "error":
                lines.append(f"[error] {turn['message']}")
    for note in t["notes"]:
        lines.append(note)
    for w in t["parse_warnings"]:
        lines.append(f"warning: {w}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Show a Ringer worker.log as a turn-by-turn transcript.")
    ap.add_argument("log", help="path to a worker.log")
    ap.add_argument("--json", action="store_true", help="print the transcript as JSON")
    args = ap.parse_args(argv)
    try:
        t = parse_transcript_file(args.log)
    except OSError as exc:
        print(f"transcript: cannot read {args.log}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(t, indent=2) if args.json else render_text(t))
    return 0


if __name__ == "__main__":
    sys.exit(main())
