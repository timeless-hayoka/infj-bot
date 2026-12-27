"""CLI command handlers and subparser wiring for `drift osint`.

Exposes DRIFT's scope-gated OSINT collectors, evidence-backed intel memory,
repeatable playbooks, entity correlation, and sealed dossier reporting under
the `drift osint` command group.

Exit codes follow DRIFT's explicit reporting contract:
  - 0: operation succeeded / target authorized
  - 1: collector or runtime error
  - 2: blocked by ScopeGate (out-of-scope / fail-closed) or invalid usage
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


def _make_plugin(args: argparse.Namespace):
    from drift.core.plugins.osint import OSINTPlugin

    db_path = Path(args.db_path) if getattr(args, "db_path", None) else None
    return OSINTPlugin(db_path=db_path)


def _emit_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=True, default=str))


def _collector_exit_code(result: Any) -> int:
    if result.ok:
        return 0
    if result.status == "blocked_scope":
        return 2
    return 1


def _print_collector_result(result: Any, as_json: bool) -> int:
    if as_json:
        _emit_json(result.to_dict())
        return _collector_exit_code(result)

    badge = "OK" if result.ok else result.status.upper()
    print(f"[{badge}] collector={result.collector} target={result.target}")
    if result.scope_id:
        print(f"  scope_id  : {result.scope_id}")
    if result.artifact_id:
        print(f"  artifact  : {result.artifact_id}")
    print(
        f"  recorded  : facts={result.facts_recorded}, relations={result.relations_recorded}"
    )
    if result.error:
        print(f"  error     : {result.error}", file=sys.stderr)
    return _collector_exit_code(result)


# ── Scope Commands ──────────────────────────────────────────────────


def cmd_osint_scope_add(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    scope = "out" if args.out else "in"
    try:
        row = plugin.memory.add_scope_rule(
            pattern=args.pattern,
            scope=scope,
            scope_id=args.scope_id,
            rule_type=args.rule_type,
            notes=args.notes or "",
        )
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1

    if args.json:
        _emit_json(row)
    else:
        print(
            f"[ADDED] id={row['id']} scope={row['scope']} "
            f"scope_id={row['scope_id']} pattern={row['pattern']} ({row['rule_type']})"
        )
    return 0


def cmd_osint_scope_list(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    rows = plugin.memory.list_scope_rules(scope_id=args.scope_id)
    if args.json:
        _emit_json(rows)
        return 0
    if not rows:
        print("No persisted OSINT scope rules configured (fail-closed).")
        return 0
    print(f"{'ID':>4}  {'SCOPE':5}  {'SCOPE_ID':14}  {'TYPE':8}  PATTERN")
    for row in rows:
        print(
            f"{row['id']:>4}  {row['scope']:5}  {row['scope_id']:14}  "
            f"{row['rule_type']:8}  {row['pattern']}"
        )
    return 0


def cmd_osint_scope_remove(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    removed = plugin.memory.remove_scope_rule(args.rule_id)
    if args.json:
        _emit_json({"removed": removed, "rule_id": args.rule_id})
    elif removed:
        print(f"[REMOVED] scope rule id={args.rule_id}")
    else:
        print(f"[NOT FOUND] scope rule id={args.rule_id}", file=sys.stderr)
    return 0 if removed else 1


def cmd_osint_scope_check(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    decision = plugin.check_scope(args.target, kind=args.kind, scope_id=args.scope_id)
    if args.json:
        _emit_json(decision.to_dict())
    else:
        badge = "ALLOW" if decision.allowed else "DENY"
        print(
            f"[{badge}] ({decision.target_kind}) {decision.target} — {decision.reason}"
        )
    return 0 if decision.allowed else 2


def cmd_osint_scope_sync_targets(args: argparse.Namespace) -> int:
    from drift.core.plugins.target_manager import TargetManager

    plugin = _make_plugin(args)
    tm_path = Path(args.targets_db) if args.targets_db else None
    manager = TargetManager(db_path=tm_path)
    synced = 0
    for target in manager.list_targets():
        if target.scope in {"in", "out"} and target.asset:
            plugin.memory.add_scope_rule(
                pattern=target.asset,
                scope=target.scope,
                scope_id=target.program_id or target.program_name or "bugbounty",
                notes=target.notes,
            )
            synced += 1
    if args.json:
        _emit_json({"synced": synced})
    else:
        print(f"[SYNCED] Imported {synced} target scope rule(s) from TargetManager.")
    return 0


# ── Passive Collector Commands ──────────────────────────────────────


def cmd_osint_dns(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    return _print_collector_result(plugin.collect_dns(args.domain), args.json)


def cmd_osint_rdap(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    return _print_collector_result(plugin.collect_whois_rdap(args.target), args.json)


def cmd_osint_ct(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    return _print_collector_result(
        plugin.collect_cert_transparency(args.domain), args.json
    )


def cmd_osint_headers(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    return _print_collector_result(plugin.collect_http_headers(args.target), args.json)


def cmd_osint_cve(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    res = plugin.collect_cve_advisories(args.query, scope_id=args.scope_id)
    return _print_collector_result(res, args.json)


def cmd_osint_github(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    return _print_collector_result(plugin.collect_github_recon(args.target), args.json)


# ── Intel Memory & Epistemic Commands ───────────────────────────────


def cmd_osint_status(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    counts = plugin.memory.get_summary_counts(scope_id=args.scope_id)
    scopes = sorted(plugin.scope_gate.list_scope_ids())
    payload = {"scopes": scopes, "counts": counts}
    if args.json:
        _emit_json(payload)
    else:
        print(f"OSINT Scopes : {', '.join(scopes) if scopes else 'none (fail-closed)'}")
        print(
            f"Intel Counts : observed={counts['observed']} conflicting={counts['conflicting']} "
            f"retired={counts['retired']} unknown={counts['unknown']} "
            f"artifacts={counts['artifacts']} relations={counts['relations']}"
        )
    return 0


def cmd_osint_query(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    if args.json:
        bundle = plugin.memory.query_entity(args.entity, scope_id=args.scope_id)
        _emit_json(bundle)
        return 0
    block = plugin.memory.format_evidence_block(
        args.entity,
        scope_id=args.scope_id,
        include_retired=args.include_retired,
    )
    print(block)
    return 0


def cmd_osint_resolve(args: argparse.Namespace) -> int:
    plugin = _make_plugin(args)
    try:
        resolved = plugin.memory.resolve_conflict(args.record_id, reason=args.reason)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 1
    if args.json:
        _emit_json(resolved.to_dict())
    else:
        print(
            f"[RESOLVED] record #{resolved.id} promoted to 'observed': "
            f"{resolved.entity_value}.{resolved.attribute} = {resolved.value}"
        )
    return 0


# ── Playbook, Correlation & Dossier Commands ────────────────────────


def cmd_osint_playbook_list(args: argparse.Namespace) -> int:
    from drift.core.plugins.osint_playbooks import list_playbooks

    playbooks = list_playbooks()
    if args.json:
        _emit_json(playbooks)
        return 0
    for pb in playbooks:
        print(f"- {pb['name']} ({pb['target_kind']}, {pb['step_count']} steps)")
        print(f"    {pb['description']}")
    return 0


def cmd_osint_playbook_run(args: argparse.Namespace) -> int:
    from drift.core.plugins.osint_playbooks import PlaybookRunner

    plugin = _make_plugin(args)
    runner = PlaybookRunner(plugin)
    try:
        result = runner.run(args.playbook_name, args.target, scope_id=args.scope_id)
    except ValueError as exc:
        print(f"[ERROR] {exc}", file=sys.stderr)
        return 2

    if args.json:
        _emit_json(result.to_dict())
    else:
        print(
            f"[{result.status.upper()}] playbook={result.playbook_name} "
            f"target={result.target} run_id={result.run_id}"
        )
        for step in result.steps:
            mark = "x" if step.ok else " "
            print(
                f"  [{mark}] {step.step_id:12s} | {step.status:13s} | "
                f"{step.duration_ms:6.1f} ms | {step.summary}"
            )

    if result.ok:
        return 0
    if result.status == "blocked_scope":
        return 2
    return 1


def cmd_osint_correlate(args: argparse.Namespace) -> int:
    from drift.core.plugins.osint_playbooks import PlaybookRunner

    plugin = _make_plugin(args)
    runner = PlaybookRunner(plugin)
    graph = runner.correlator.correlate(
        args.target, scope_id=args.scope_id, max_depth=args.depth
    )
    if args.json:
        _emit_json(graph)
        return 0
    print(
        f"Correlated {graph['node_count']} entities and {graph['edge_count']} relations "
        f"around `{graph['seed']}` (depth={graph['max_depth']}):"
    )
    for etype, values in sorted(graph["entities_by_type"].items()):
        print(f"  - {etype:10s}: {', '.join(values)}")
    if graph["active_conflicts"]:
        print(f"  ! Active conflicts: {len(graph['active_conflicts'])}")
    return 0


def cmd_osint_dossier(args: argparse.Namespace) -> int:
    from drift.core.plugins.osint_playbooks import DossierBuilder

    plugin = _make_plugin(args)
    builder = DossierBuilder(plugin)
    if args.export:
        paths = builder.export_dossier(
            args.target,
            Path(args.export),
            scope_id=args.scope_id,
            target_kind=args.kind,
            max_depth=args.depth,
        )
        payload = {k: str(v) for k, v in paths.items()}
        if args.format == "json":
            _emit_json(payload)
        else:
            print(f"[EXPORTED] Sealed target dossier for `{args.target}`:")
            for label, path in payload.items():
                print(f"  {label:10s}: {path}")
        return 0

    if args.format == "json":
        _emit_json(
            builder.build_json(
                args.target,
                scope_id=args.scope_id,
                target_kind=args.kind,
                max_depth=args.depth,
            )
        )
    else:
        print(
            builder.build_markdown(
                args.target,
                scope_id=args.scope_id,
                target_kind=args.kind,
                max_depth=args.depth,
            )
        )
    return 0


def cmd_osint_demo(args: argparse.Namespace) -> int:
    from drift.config_adapter import PROJECT_ROOT

    out_dir = (
        Path(args.out_dir)
        if args.out_dir
        else Path(tempfile.mkdtemp(prefix="drift_osint_demo_"))
    )
    script = PROJECT_ROOT / "scripts" / "demo_osint.py"
    proc = subprocess.run(
        [sys.executable, str(script), "--out-dir", str(out_dir)],
        cwd=str(PROJECT_ROOT),
        check=False,
    )
    return int(proc.returncode)


# ── Subparser Registration ──────────────────────────────────────────


def register_osint_subparser(
    subparsers: argparse._SubParsersAction,
) -> argparse.ArgumentParser:
    """Attach the `drift osint` command group to DRIFT's top-level CLI parser."""
    osint = subparsers.add_parser(
        "osint",
        help="Scope-gated passive OSINT collectors, intel memory, playbooks, and dossiers.",
    )
    osint.add_argument(
        "--db-path",
        default=None,
        help="Optional override path for osint_intel.db (defaults to DATA_DIR/osint_intel.db).",
    )
    osint.set_defaults(func=lambda _args, _parser=osint: _parser.print_help() or 2)
    osint_sub = osint.add_subparsers(dest="osint_command")

    # ── scope ──
    scope = osint_sub.add_parser(
        "scope", help="Manage and verify fail-closed OSINT authorization scope rules."
    )
    scope.set_defaults(func=lambda _args, _parser=scope: _parser.print_help() or 2)
    scope_sub = scope.add_subparsers(dest="scope_command")

    sc_add = scope_sub.add_parser(
        "add", help="Add a persisted in-scope or out-of-scope rule."
    )
    sc_add.add_argument(
        "pattern", help="Domain, *.wildcard, IP, CIDR, github:org[/repo], or CVE."
    )
    sc_add.add_argument(
        "--out",
        action="store_true",
        help="Mark rule as out-of-scope (overrides in-scope).",
    )
    sc_add.add_argument(
        "--scope-id", default="default", help="Engagement/program scope identifier."
    )
    sc_add.add_argument(
        "--type",
        dest="rule_type",
        default="auto",
        choices=["auto", "domain", "wildcard", "ip", "cidr", "github", "cve"],
        help="Rule match type.",
    )
    sc_add.add_argument("--notes", default="", help="Optional authorization note.")
    sc_add.add_argument("--json", action="store_true", help="Emit JSON output.")
    sc_add.set_defaults(func=cmd_osint_scope_add)

    sc_list = scope_sub.add_parser("list", help="List persisted OSINT scope rules.")
    sc_list.add_argument("--scope-id", default=None, help="Filter by scope_id.")
    sc_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    sc_list.set_defaults(func=cmd_osint_scope_list)

    sc_rm = scope_sub.add_parser("remove", help="Remove a persisted scope rule by ID.")
    sc_rm.add_argument(
        "rule_id", type=int, help="Numeric rule ID from `drift osint scope list`."
    )
    sc_rm.add_argument("--json", action="store_true", help="Emit JSON output.")
    sc_rm.set_defaults(func=cmd_osint_scope_remove)

    sc_check = scope_sub.add_parser(
        "check", help="Check whether a target is authorized."
    )
    sc_check.add_argument("target", help="Domain, URL, IP, GitHub org/repo, or CVE.")
    sc_check.add_argument(
        "--kind", default="host", choices=["host", "github", "cve"], help="Target kind."
    )
    sc_check.add_argument(
        "--scope-id", default=None, help="Optional scope_id for CVE checks."
    )
    sc_check.add_argument("--json", action="store_true", help="Emit JSON output.")
    sc_check.set_defaults(func=cmd_osint_scope_check)

    sc_sync = scope_sub.add_parser(
        "sync-targets", help="Import in/out rules from TargetManager SQLite store."
    )
    sc_sync.add_argument(
        "--targets-db", default=None, help="Optional path to bugbot_targets.db."
    )
    sc_sync.add_argument("--json", action="store_true", help="Emit JSON output.")
    sc_sync.set_defaults(func=cmd_osint_scope_sync_targets)

    # ── collectors ──
    p_dns = osint_sub.add_parser(
        "dns", help="Run passive DNS collector on an authorized domain."
    )
    p_dns.add_argument("domain", help="Authorized domain name.")
    p_dns.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_dns.set_defaults(func=cmd_osint_dns)

    p_rdap = osint_sub.add_parser(
        "rdap", help="Run passive WHOIS/RDAP lookup on an authorized domain or IP."
    )
    p_rdap.add_argument("target", help="Authorized domain or IP.")
    p_rdap.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_rdap.set_defaults(func=cmd_osint_rdap)

    p_ct = osint_sub.add_parser(
        "ct", help="Query passive Certificate Transparency logs (crt.sh)."
    )
    p_ct.add_argument("domain", help="Authorized domain name.")
    p_ct.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_ct.set_defaults(func=cmd_osint_ct)

    p_hdr = osint_sub.add_parser(
        "headers", help="Passively inspect HTTP headers and tech stack."
    )
    p_hdr.add_argument("target", help="Authorized domain or URL.")
    p_hdr.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_hdr.set_defaults(func=cmd_osint_headers)

    p_cve = osint_sub.add_parser(
        "cve", help="Query public OSV/CVE advisories within an authorized scope."
    )
    p_cve.add_argument(
        "query", help="CVE ID (e.g. CVE-2024-12345) or software package name."
    )
    p_cve.add_argument(
        "--scope-id", default=None, help="Authorized engagement scope_id."
    )
    p_cve.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_cve.set_defaults(func=cmd_osint_cve)

    p_gh = osint_sub.add_parser(
        "github", help="Collect public GitHub org/repo metadata."
    )
    p_gh.add_argument("target", help="Authorized GitHub org, org/repo, or URL.")
    p_gh.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_gh.set_defaults(func=cmd_osint_github)

    # ── memory & epistemic ops ──
    p_status = osint_sub.add_parser(
        "status", help="Show active scopes and epistemic intel counts."
    )
    p_status.add_argument("--scope-id", default=None, help="Filter counts by scope_id.")
    p_status.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_status.set_defaults(func=cmd_osint_status)

    p_query = osint_sub.add_parser(
        "query", help="Query evidence-backed intel for an entity."
    )
    p_query.add_argument(
        "entity", help="Entity value (domain, IP, cert, repo, CVE, tech)."
    )
    p_query.add_argument("--scope-id", default=None, help="Filter by scope_id.")
    p_query.add_argument(
        "--include-retired",
        action="store_true",
        help="Include retired/superseded facts.",
    )
    p_query.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_query.set_defaults(func=cmd_osint_query)

    p_resolve = osint_sub.add_parser(
        "resolve", help="Resolve an active epistemic conflict by winning record ID."
    )
    p_resolve.add_argument(
        "record_id", type=int, help="Winning conflicting intel record ID."
    )
    p_resolve.add_argument(
        "--reason", default="manual verification", help="Resolution rationale."
    )
    p_resolve.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_resolve.set_defaults(func=cmd_osint_resolve)

    # ── playbooks ──
    pb = osint_sub.add_parser(
        "playbook", help="List or execute repeatable OSINT research playbooks."
    )
    pb.set_defaults(func=lambda _args, _parser=pb: _parser.print_help() or 2)
    pb_sub = pb.add_subparsers(dest="playbook_command")

    pb_list = pb_sub.add_parser(
        "list", help="List built-in repeatable OSINT playbooks."
    )
    pb_list.add_argument("--json", action="store_true", help="Emit JSON output.")
    pb_list.set_defaults(func=cmd_osint_playbook_list)

    pb_run = pb_sub.add_parser(
        "run", help="Run a repeatable OSINT playbook on a target."
    )
    pb_run.add_argument(
        "playbook_name", help="Playbook name (from `drift osint playbook list`)."
    )
    pb_run.add_argument("target", help="Authorized target for the playbook.")
    pb_run.add_argument(
        "--scope-id", default=None, help="Optional engagement scope_id."
    )
    pb_run.add_argument("--json", action="store_true", help="Emit JSON output.")
    pb_run.set_defaults(func=cmd_osint_playbook_run)

    # ── correlate ──
    p_corr = osint_sub.add_parser(
        "correlate", help="Inspect the multi-hop entity correlation graph."
    )
    p_corr.add_argument("target", help="Seed entity value.")
    p_corr.add_argument("--scope-id", default=None, help="Filter by scope_id.")
    p_corr.add_argument(
        "--depth", type=int, default=3, help="Max traversal hops (default: 3)."
    )
    p_corr.add_argument("--json", action="store_true", help="Emit JSON output.")
    p_corr.set_defaults(func=cmd_osint_correlate)

    # ── dossier ──
    p_dos = osint_sub.add_parser(
        "dossier", help="Render or export a sealed target intelligence dossier."
    )
    p_dos.add_argument("target", help="Target entity value.")
    p_dos.add_argument("--scope-id", default=None, help="Filter by scope_id.")
    p_dos.add_argument(
        "--kind", default="host", choices=["host", "github", "cve"], help="Target kind."
    )
    p_dos.add_argument(
        "--format",
        default="markdown",
        choices=["markdown", "json"],
        help="Output format.",
    )
    p_dos.add_argument("--depth", type=int, default=3, help="Correlation graph depth.")
    p_dos.add_argument(
        "--export",
        default=None,
        help="Optional directory to write .json, .md, and sealed SHA256SUMS.",
    )
    p_dos.set_defaults(func=cmd_osint_dossier)

    # ── demo ──
    p_demo = osint_sub.add_parser(
        "demo", help="Run the offline 6-stage OSINT plugin demo."
    )
    p_demo.add_argument(
        "--out-dir", default=None, help="Optional directory for demo artifacts."
    )
    p_demo.set_defaults(func=cmd_osint_demo)

    return osint
