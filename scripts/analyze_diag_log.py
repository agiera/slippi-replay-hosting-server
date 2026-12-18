#!/usr/bin/env python3
"""Scan FTP logs or .diag.json files for [FTP][DIAG] telemetry and flag SI
controller-probe anomalies as well as FTP/backlog/stall/lag anomalies.

Usage:
    python3 scripts/analyze_diag_log.py ftp.log
    docker logs slippi-replay-hosting-server-ftp-1 | python3 scripts/analyze_diag_log.py -
    python3 scripts/analyze_diag_log.py ftp.log --date 2026-12-15 --si-only
    python3 scripts/analyze_diag_log.py /path/to/diags/ --all --json
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

LINE_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[.,]\d+)?)")
REPLAY_DATE_RE = re.compile(r"(\d{4})(\d{2})(\d{2})T\d{6}")
DIAG_RE = re.compile(
    r"\[FTP\]\[DIAG\]\s+source=(?P<source>'[^']*'|\"[^\"]*\")\s+"
    r"replay=(?P<replay>'[^']*'|\"[^\"]*\")\s+summary=(?P<summary>\{.*\})\s*$"
)
REJECTED_RE = re.compile(
    r"\[FTP\]\[DIAG\]\s+Rejected diagnostic\s+source=(?P<source>'[^']*'|\"[^\"]*\")\s+"
    r"replay=(?P<replay>'[^']*'|\"[^\"]*\"):\s*(?P<msg>.*)$"
)

KNOWN_PORT_TAGS = {
    "00000000": "EMPTY",
    "ca110000": "OK",
    "ca110001": "NODATA",
    "ca110002": "IN_PROGRESS",
    "ca110003": "STALE",
    "dead0001": "POLL_TIMEOUT",
    "dead0003": "MIDCHUNK_COMERR",
    "dead0004": "DRAIN_TIMEOUT",
}

CANCEL_REASONS = {
    0: "none",
    1: "stall_timeout",
    2: "peer_close",
    3: "ring_overflow",
}


@dataclass
class PortDelta:
    port: int
    d_calls: int | None
    d_rearms: int | None
    d_runs: int | None


@dataclass
class DiagFinding:
    origin: str
    timestamp: str | None
    source: str
    replay: str
    summary: dict[str, Any]
    si_flags: list[str] = field(default_factory=list)
    ftp_flags: list[str] = field(default_factory=list)
    port_deltas: dict[int, PortDelta] = field(default_factory=dict)

    @property
    def flags(self) -> list[str]:
        return self.si_flags + self.ftp_flags

    @property
    def severity(self) -> int:
        score = len(self.si_flags) * 10 + len(self.ftp_flags) * 5
        for f in self.si_flags:
            if "dead" in f or "TSTART" in f:
                score += 25
            elif "rearms" in f or "runs" in f or "d_calls" in f:
                score += 10
        for f in self.ftp_flags:
            if "cancel=" in f or "over_20ms" in f or "max_loop_us" in f:
                score += 15
        return score


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def _extract_date(timestamp: str | None, replay: str) -> str | None:
    if timestamp:
        return timestamp[:10]
    m = REPLAY_DATE_RE.search(replay)
    if m:
        return f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def _iter_entries_from_lines(
    lines: Iterable[str],
    origin: str,
) -> tuple[list[tuple[str, str | None, str, str, dict[str, Any]]], list[dict[str, str]]]:
    entries: list[tuple[str, str | None, str, str, dict[str, Any]]] = []
    rejected: list[dict[str, str]] = []
    for lineno, raw_line in enumerate(lines, 1):
        line = raw_line.rstrip("\r\n")
        if "[FTP][DIAG]" not in line:
            continue
        ts_match = LINE_TS_RE.match(line)
        ts = ts_match.group(1) if ts_match else None

        m_diag = DIAG_RE.search(line)
        if m_diag:
            try:
                summary = json.loads(m_diag.group("summary"))
            except json.JSONDecodeError as exc:
                rejected.append({
                    "origin": f"{origin}:{lineno}",
                    "timestamp": ts or "",
                    "source": _unquote(m_diag.group("source")),
                    "replay": _unquote(m_diag.group("replay")),
                    "reason": f"invalid summary JSON: {exc}",
                })
                continue
            entries.append((
                f"{origin}:{lineno}",
                ts,
                _unquote(m_diag.group("source")),
                _unquote(m_diag.group("replay")),
                summary,
            ))
            continue

        m_rej = REJECTED_RE.search(line)
        if m_rej:
            rejected.append({
                "origin": f"{origin}:{lineno}",
                "timestamp": ts or "",
                "source": _unquote(m_rej.group("source")),
                "replay": _unquote(m_rej.group("replay")),
                "reason": m_rej.group("msg").strip(),
            })
    return entries, rejected


def _load_inputs(paths: list[Path]) -> tuple[
    list[tuple[str, str | None, str, str, dict[str, Any]]],
    list[dict[str, str]],
]:
    all_entries: list[tuple[str, str | None, str, str, dict[str, Any]]] = []
    all_rejected: list[dict[str, str]] = []

    if not paths:
        if sys.stdin.isatty():
            raise SystemExit("Provide log/JSON path(s), directory, or '-' for stdin.")
        entries, rej = _iter_entries_from_lines(sys.stdin, "stdin")
        return entries, rej

    expanded: list[Path] = []
    for p in paths:
        if str(p) == "-":
            entries, rej = _iter_entries_from_lines(sys.stdin, "stdin")
            all_entries.extend(entries)
            all_rejected.extend(rej)
        elif p.is_dir():
            files = sorted(
                child for child in p.rglob("*")
                if child.is_file() and (
                    child.name.endswith(".diag.json")
                    or child.suffix in {".log", ".txt"}
                )
            )
            expanded.extend(files)
        elif p.is_file():
            expanded.append(p)
        else:
            print(f"Warning: skipping missing path {p}", file=sys.stderr)

    for file_path in expanded:
        if file_path.name.endswith(".diag.json") or file_path.suffix == ".json":
            try:
                summary = json.loads(file_path.read_text(encoding="utf-8"))
                if not isinstance(summary, dict) or "bytes_sent" not in summary:
                    continue
                replay = file_path.name[:-10] if file_path.name.endswith(".diag.json") else file_path.name
                all_entries.append((str(file_path), None, file_path.parent.name or "file", replay, summary))
            except (OSError, json.JSONDecodeError) as exc:
                all_rejected.append({
                    "origin": str(file_path),
                    "timestamp": "",
                    "source": file_path.parent.name or "file",
                    "replay": file_path.name,
                    "reason": str(exc),
                })
        else:
            with file_path.open("r", encoding="utf-8", errors="replace") as fh:
                entries, rej = _iter_entries_from_lines(fh, str(file_path))
                all_entries.extend(entries)
                all_rejected.extend(rej)

    return all_entries, all_rejected


def analyze_entries(
    raw_entries: list[tuple[str, str | None, str, str, dict[str, Any]]],
    args: argparse.Namespace,
) -> tuple[list[DiagFinding], Counter[str]]:
    findings: list[DiagFinding] = []
    tag_counts: Counter[str] = Counter()
    # Baseline per (source, port): (calls, rearms, runs)
    prev_port_state: dict[tuple[str, int], tuple[int, int, int]] = {}

    for origin, ts, source, replay, summary in raw_entries:
        if args.date:
            entry_date = _extract_date(ts, replay)
            if entry_date != args.date:
                continue
        if args.source and args.source.lower() not in source.lower():
            continue

        finding = DiagFinding(
            origin=origin,
            timestamp=ts,
            source=source,
            replay=replay,
            summary=summary,
        )

        # --- SI controller_ports checks ---
        ports = summary.get("controller_ports")
        if isinstance(ports, list):
            for ch, p in enumerate(ports):
                if not isinstance(p, dict):
                    continue
                tag = str(p.get("tag", "00000000")).lower()
                calls = int(p.get("calls", 0))
                attempts = int(p.get("attempts", 0))
                rearms = int(p.get("rearms", 0))
                runs = int(p.get("runs", 0))
                n_chunks = int(p.get("n_chunks", 0))
                comcsr_str = str(p.get("comcsr", "00000000")).lower()
                cmd_idx = int(p.get("cmd_idx", 0))
                valid_len = int(p.get("valid_len", 0))

                if tag != "00000000" or calls > 0:
                    tag_counts[tag] += 1

                key = (source, ch)
                d_calls: int | None = None
                d_rearms: int | None = None
                d_runs: int | None = None
                if key in prev_port_state:
                    prev_calls, prev_rearms, prev_runs = prev_port_state[key]
                    if calls >= prev_calls and rearms >= prev_rearms and runs >= prev_runs:
                        d_calls = calls - prev_calls
                        d_rearms = rearms - prev_rearms
                        d_runs = runs - prev_runs
                prev_port_state[key] = (calls, rearms, runs)
                finding.port_deltas[ch] = PortDelta(ch, d_calls, d_rearms, d_runs)

                try:
                    comcsr = int(comcsr_str, 16)
                except ValueError:
                    comcsr = 0

                port_reasons: list[str] = []
                if tag.startswith("dead"):
                    port_reasons.append(f"tag={tag}({KNOWN_PORT_TAGS.get(tag, 'DEAD')})")
                elif tag not in KNOWN_PORT_TAGS:
                    port_reasons.append(f"tag={tag}(UNKNOWN)")
                elif tag in ("ca110002", "ca110003"):
                    port_reasons.append(f"tag={tag}({KNOWN_PORT_TAGS[tag]})")
                elif tag == "ca110000" and valid_len == 0:
                    port_reasons.append("tag=ca110000(OK)_but_valid_len=0")

                if cmd_idx != 0:
                    port_reasons.append(f"cmd_idx={cmd_idx}")
                if comcsr & 0x00000001:
                    port_reasons.append(f"comcsr=0x{comcsr_str}(TSTART=1)")
                if (comcsr & 0x20000000) and (cmd_idx > 0 or n_chunks > 0 or tag == "ca110000"):
                    port_reasons.append(f"comcsr=0x{comcsr_str}(COMERR_mid)")
                if attempts >= 2 and tag != "ca110000":
                    port_reasons.append(f"attempts={attempts}")
                if rearms >= args.min_rearms:
                    port_reasons.append(f"rearms={rearms}")
                if runs >= args.min_runs:
                    port_reasons.append(f"runs={runs}")
                if calls >= args.min_calls:
                    port_reasons.append(f"calls={calls}")

                if d_rearms is not None and d_rearms >= 1:
                    port_reasons.append(f"d_rearms=+{d_rearms}")
                if d_runs is not None and d_runs >= args.min_delta_runs:
                    port_reasons.append(f"d_runs=+{d_runs}")
                if d_calls is not None and d_calls >= args.min_delta_calls:
                    port_reasons.append(f"d_calls=+{d_calls}")

                if port_reasons:
                    finding.si_flags.append(f"P{ch + 1}: " + ", ".join(port_reasons))

        # --- FTP / backlog / stall / lag checks ---
        cancel_reason = int(summary.get("cancel_reason", 0))
        start_result = int(summary.get("start_result", 0))
        footer_result = int(summary.get("footer_result", 0))
        finish_result = int(summary.get("finish_result", 0))
        max_backlog = int(summary.get("max_backlog", 0))
        max_stall_ms = int(summary.get("max_stall_ms", 0))
        stalls = int(summary.get("stalls", 0))

        if cancel_reason != 0:
            finding.ftp_flags.append(
                f"cancel={cancel_reason}({CANCEL_REASONS.get(cancel_reason, 'unknown')})"
            )
        if start_result != 0:
            finding.ftp_flags.append(f"start_result={start_result}")
        if footer_result != 0:
            finding.ftp_flags.append(f"footer_result={footer_result}")
        if finish_result != 0:
            finding.ftp_flags.append(f"finish_result={finish_result}")
        if max_backlog >= args.min_backlog:
            finding.ftp_flags.append(f"max_backlog={max_backlog}")
        if max_stall_ms >= args.min_stall_ms:
            finding.ftp_flags.append(f"max_stall_ms={max_stall_ms}")
        if stalls >= args.min_stalls:
            finding.ftp_flags.append(f"stalls={stalls}")

        lag = summary.get("lag")
        if isinstance(lag, dict):
            over_20ms = int(lag.get("over_20ms", 0))
            max_dt_us = int(lag.get("max_dt_us", 0))
            max_loop_us = int(lag.get("max_loop_us", 0))
            loop_over_5ms = int(lag.get("loop_over_5ms", 0))
            if over_20ms > 0 or max_dt_us >= 20000:
                finding.ftp_flags.append(f"lag:over_20ms={over_20ms},max_dt_us={max_dt_us}")
            if loop_over_5ms > 0 or max_loop_us >= 5000:
                finding.ftp_flags.append(f"lag:max_loop_us={max_loop_us},loop>5ms={loop_over_5ms}")

        findings.append(finding)

    return findings, tag_counts


def _format_port_brief(ch: int, p: dict[str, Any], delta: PortDelta | None) -> str:
    d_suffix = ""
    if delta and delta.d_calls is not None:
        d_suffix = f" (+{delta.d_calls}/+{delta.d_rearms}/+{delta.d_runs})"
    return (
        f"P{ch + 1} tag={p.get('tag')}({KNOWN_PORT_TAGS.get(str(p.get('tag', '')).lower(), '?')}) "
        f"calls={p.get('calls')} att={p.get('attempts')} rearms={p.get('rearms')} runs={p.get('runs')}{d_suffix} "
        f"chunks={p.get('n_chunks')} valid={p.get('valid_len')} "
        f"comcsr={p.get('comcsr')} iobuf0={p.get('iobuf0')} cmd_idx={p.get('cmd_idx')}"
    )


def print_report(
    findings: list[DiagFinding],
    rejected: list[dict[str, str]],
    tag_counts: Counter[str],
    args: argparse.Namespace,
) -> None:
    def is_visible(f: DiagFinding) -> bool:
        if args.all:
            return True
        if args.si_only:
            return bool(f.si_flags)
        if args.ftp_only:
            return bool(f.ftp_flags)
        return bool(f.flags)

    visible = [f for f in findings if is_visible(f)]
    if not args.all:
        visible.sort(key=lambda f: f.severity, reverse=True)
    if args.top > 0:
        visible = visible[: args.top]

    si_flagged = sum(1 for f in findings if f.si_flags)
    ftp_flagged = sum(1 for f in findings if f.ftp_flags)
    with_si = sum(1 for f in findings if isinstance(f.summary.get("controller_ports"), list))

    if args.json:
        payload = {
            "total_diags": len(findings),
            "diags_with_controller_ports": with_si,
            "si_flagged": si_flagged,
            "ftp_flagged": ftp_flagged,
            "rejected_diags": len(rejected),
            "tag_counts": dict(tag_counts),
            "rejected": rejected,
            "entries": [
                {
                    "origin": f.origin,
                    "timestamp": f.timestamp,
                    "source": f.source,
                    "replay": f.replay,
                    "si_flags": f.si_flags,
                    "ftp_flags": f.ftp_flags,
                    "summary": f.summary,
                }
                for f in visible
            ],
        }
        print(json.dumps(payload, indent=2))
        return

    print(
        f"Parsed {len(findings)} diag(s) ({with_si} with controller_ports), "
        f"rejected={len(rejected)}, SI-flagged={si_flagged}, FTP/lag-flagged={ftp_flagged}"
    )
    if tag_counts:
        tags_str = ", ".join(
            f"{tag}({KNOWN_PORT_TAGS.get(tag, '?')})={cnt}"
            for tag, cnt in tag_counts.most_common()
        )
        print(f"Port tags seen (non-empty): {tags_str}")

    if rejected:
        print(f"\nRejected diagnostics ({len(rejected)}):")
        for r in rejected[:10]:
            print(f"  {r['timestamp'] or r['origin']} source={r['source']} replay={r['replay']} -> {r['reason']}")

    # Per-source rollup
    by_source: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "games": 0,
        "si_flagged": 0,
        "ftp_flagged": 0,
        "max_calls": 0,
        "max_rearms": 0,
        "max_runs": 0,
        "max_backlog": 0,
        "max_stall_ms": 0,
        "cancels": 0,
        "bad_tags": set(),
    })
    for f in findings:
        s = by_source[f.source]
        s["games"] += 1
        if f.si_flags:
            s["si_flagged"] += 1
        if f.ftp_flags:
            s["ftp_flagged"] += 1
        s["max_backlog"] = max(s["max_backlog"], int(f.summary.get("max_backlog", 0)))
        s["max_stall_ms"] = max(s["max_stall_ms"], int(f.summary.get("max_stall_ms", 0)))
        if int(f.summary.get("cancel_reason", 0)) != 0:
            s["cancels"] += 1
        ports = f.summary.get("controller_ports")
        if isinstance(ports, list):
            for p in ports:
                if not isinstance(p, dict):
                    continue
                s["max_calls"] = max(s["max_calls"], int(p.get("calls", 0)))
                s["max_rearms"] = max(s["max_rearms"], int(p.get("rearms", 0)))
                s["max_runs"] = max(s["max_runs"], int(p.get("runs", 0)))
                tag = str(p.get("tag", "00000000")).lower()
                if tag not in ("00000000", "ca110000", "ca110001"):
                    s["bad_tags"].add(tag)

    if by_source:
        print("\nPer-source summary:")
        print(
            f"  {'SOURCE':<20} {'GAMES':>5} {'SI_FLAG':>7} {'FTP_FLG':>7} "
            f"{'MAX_CALL':>8} {'MAX_REARM':>9} {'MAX_RUN':>7} {'MAX_BKLG':>9} {'MAX_STALL':>9} {'CXL':>3}  BAD_TAGS"
        )
        for src, s in sorted(by_source.items()):
            bad = ",".join(sorted(s["bad_tags"])) or "-"
            print(
                f"  {src:<20} {s['games']:>5} {s['si_flagged']:>7} {s['ftp_flagged']:>7} "
                f"{s['max_calls']:>8} {s['max_rearms']:>9} {s['max_runs']:>7} "
                f"{s['max_backlog']:>9} {s['max_stall_ms']:>8}ms {s['cancels']:>3}  {bad}"
            )

    label = "All diagnostics" if args.all else "Flagged diagnostics"
    print(f"\n{label} (showing {len(visible)}):")
    if not visible:
        print("  (none matching thresholds)")
        return

    for f in visible:
        ts_part = f.timestamp or f.origin
        flags_str = "; ".join(f.flags) if f.flags else "OK"
        print(f"- [{ts_part}] source={f.source} replay={f.replay}")
        print(f"    flags: {flags_str}")
        print(
            f"    ftp: bytes={f.summary.get('bytes_sent')} stalls={f.summary.get('stalls')} "
            f"max_stall_ms={f.summary.get('max_stall_ms')} max_backlog={f.summary.get('max_backlog')} "
            f"err={f.summary.get('last_socket_error')} cancel={f.summary.get('cancel_reason')} "
            f"start={f.summary.get('start_result')} finish={f.summary.get('finish_result')}"
        )
        lag = f.summary.get("lag")
        if isinstance(lag, dict):
            print(
                f"    lag: mode={lag.get('mode')} frames={lag.get('frames')} "
                f"over_20ms={lag.get('over_20ms')} max_dt_us={lag.get('max_dt_us')} "
                f"max_loop_us={lag.get('max_loop_us')} max_comp_us={lag.get('max_comp_us')}"
            )
        ports = f.summary.get("controller_ports")
        if isinstance(ports, list):
            for ch, p in enumerate(ports):
                if not isinstance(p, dict):
                    continue
                if p.get("tag") == "00000000" and int(p.get("calls", 0)) == 0 and int(p.get("runs", 0)) == 0:
                    continue
                print(f"    {_format_port_brief(ch, p, f.port_deltas.get(ch))}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Search FTP logs or .diag.json files for [FTP][DIAG] SI and FTP anomalies."
    )
    parser.add_argument(
        "paths",
        nargs="*",
        type=Path,
        help="Log file(s), directory of logs/.diag.json, or '-' for stdin.",
    )
    parser.add_argument("--date", help="Filter to YYYY-MM-DD (log timestamp or replay filename date).")
    parser.add_argument("--source", help="Case-insensitive substring filter on source name.")
    parser.add_argument("--si-only", action="store_true", help="Only list SI/controller_ports anomalies.")
    parser.add_argument("--ftp-only", action="store_true", help="Only list FTP/backlog/stall/lag anomalies.")
    parser.add_argument("--all", action="store_true", help="Print all parsed diagnostics, not just flagged ones.")
    parser.add_argument("--min-calls", type=int, default=5, help="Flag port if calls >= N (default: 5).")
    parser.add_argument("--min-rearms", type=int, default=2, help="Flag port if rearms >= N (default: 2).")
    parser.add_argument("--min-runs", type=int, default=3, help="Flag port if runs >= N (default: 3).")
    parser.add_argument("--min-delta-calls", type=int, default=3, help="Flag port if calls jumped >= N since prior game (default: 3).")
    parser.add_argument("--min-delta-runs", type=int, default=2, help="Flag port if runs jumped >= N since prior game (default: 2).")
    parser.add_argument("--min-backlog", type=int, default=100000, help="Flag FTP if max_backlog >= N bytes (default: 100000).")
    parser.add_argument("--min-stall-ms", type=int, default=5000, help="Flag FTP if max_stall_ms >= N (default: 5000).")
    parser.add_argument("--min-stalls", type=int, default=500, help="Flag FTP if stalls >= N (default: 500).")
    parser.add_argument("--top", type=int, default=30, help="Show at most N entries (0 = unlimited, default: 30).")
    parser.add_argument("--json", action="store_true", help="Output JSON summary.")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.si_only and args.ftp_only:
        raise SystemExit("--si-only and --ftp-only cannot be used together.")
    entries, rejected = _load_inputs(args.paths)
    findings, tag_counts = analyze_entries(entries, args)
    print_report(findings, rejected, tag_counts, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
