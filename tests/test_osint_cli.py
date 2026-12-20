"""CLI integration & regression tests for `drift osint` subcommands."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from drift.core.plugins.osint_memory import OSINTIntelMemory
from drift.core.plugins.target_manager import Target, TargetManager

from interfaces.cli import build_parser

ROOT = Path(__file__).resolve().parents[1]


def _run_cli(args: list[str], *, drift_root: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["DRIFT_OS_ROOT"] = str(drift_root)
    env["PYTHONPATH"] = str(ROOT)
    return subprocess.run(
        [sys.executable, "-m", "drift.interfaces.cli", *args],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_parser_exposes_osint_subcommands():
    parser = build_parser()
    subs = parser._subparsers._group_actions[0].choices
    assert "osint" in subs

    osint_parser = subs["osint"]
    osint_subs = osint_parser._subparsers._group_actions[0].choices
    for expected in (
        "scope",
        "dns",
        "rdap",
        "ct",
        "headers",
        "cve",
        "github",
        "status",
        "query",
        "resolve",
        "playbook",
        "correlate",
        "dossier",
        "demo",
    ):
        assert expected in osint_subs, f"Missing `drift osint {expected}`"


def test_cli_osint_help_clean_no_runtime_warning(tmp_path):
    env = os.environ.copy()
    env["DRIFT_OS_ROOT"] = str(tmp_path)
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::RuntimeWarning",
            "-m",
            "drift.interfaces.cli",
            "osint",
            "--help",
        ],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "playbook" in proc.stdout
    assert "dossier" in proc.stdout


def test_cli_scope_persists_across_invocations_and_enforces_fail_closed(tmp_path):
    db = str(tmp_path / "intel.db")

    # 1. Fail-closed before any rules exist (exit code 2 = blocked/denied)
    denied = _run_cli(
        ["osint", "--db-path", db, "scope", "check", "api.example.com", "--json"],
        drift_root=tmp_path,
    )
    assert denied.returncode == 2
    assert json.loads(denied.stdout)["allowed"] is False

    # 2. Add in-scope wildcard + out-of-scope override in separate CLI processes
    r_in = _run_cli(
        [
            "osint",
            "--db-path",
            db,
            "scope",
            "add",
            "*.example.com",
            "--scope-id",
            "prog1",
            "--json",
        ],
        drift_root=tmp_path,
    )
    assert r_in.returncode == 0, r_in.stderr
    rule_in = json.loads(r_in.stdout)

    r_out = _run_cli(
        [
            "osint",
            "--db-path",
            db,
            "scope",
            "add",
            "admin.example.com",
            "--out",
            "--scope-id",
            "prog1",
            "--json",
        ],
        drift_root=tmp_path,
    )
    assert r_out.returncode == 0, r_out.stderr

    # 3. Verify persisted rules in a fresh CLI process
    listed = _run_cli(
        ["osint", "--db-path", db, "scope", "list", "--json"],
        drift_root=tmp_path,
    )
    assert listed.returncode == 0
    assert len(json.loads(listed.stdout)) == 2

    allow = _run_cli(
        ["osint", "--db-path", db, "scope", "check", "api.example.com", "--json"],
        drift_root=tmp_path,
    )
    assert allow.returncode == 0
    assert json.loads(allow.stdout)["allowed"] is True

    block = _run_cli(
        ["osint", "--db-path", db, "scope", "check", "admin.example.com", "--json"],
        drift_root=tmp_path,
    )
    assert block.returncode == 2
    assert json.loads(block.stdout)["allowed"] is False

    # 4. Playbook run on out-of-scope target returns exit code 2 (blocked_scope)
    pb_blocked = _run_cli(
        [
            "osint",
            "--db-path",
            db,
            "playbook",
            "run",
            "domain_passive_baseline",
            "admin.example.com",
            "--json",
        ],
        drift_root=tmp_path,
    )
    assert pb_blocked.returncode == 2
    assert json.loads(pb_blocked.stdout)["status"] == "blocked_scope"

    # 5. Remove rule cleanly
    rm = _run_cli(
        ["osint", "--db-path", db, "scope", "remove", str(rule_in["id"]), "--json"],
        drift_root=tmp_path,
    )
    assert rm.returncode == 0
    assert json.loads(rm.stdout)["removed"] is True


def test_cli_sync_targets_query_resolve_correlate_and_dossier_export(tmp_path):
    db_path = tmp_path / "intel.db"
    tm_path = tmp_path / "targets.db"

    tm = TargetManager(db_path=tm_path)
    tm.add(Target(program_id="bc-demo", asset="*.acme.test", scope="in"))
    tm.add(Target(program_id="bc-demo", asset="secret.acme.test", scope="out"))

    synced = _run_cli(
        [
            "osint",
            "--db-path",
            str(db_path),
            "scope",
            "sync-targets",
            "--targets-db",
            str(tm_path),
            "--json",
        ],
        drift_root=tmp_path,
    )
    assert synced.returncode == 0
    assert json.loads(synced.stdout)["synced"] == 2

    # Seed intel memory with an artifact, conflicting facts, and a relation
    mem = OSINTIntelMemory(db_path=db_path)
    art1 = mem.record_artifact(
        scope_id="bc-demo",
        collector="http_headers",
        target="api.acme.test",
        source="https://api.acme.test",
        payload={"server": "nginx/1.25"},
    )
    art2 = mem.record_artifact(
        scope_id="bc-demo",
        collector="edge_probe",
        target="api.acme.test",
        source="secondary_edge",
        payload={"server": "envoy/1.30"},
    )
    mem.record_fact(
        scope_id="bc-demo",
        entity_type="domain",
        entity_value="api.acme.test",
        attribute="http_server",
        value="nginx/1.25",
        source="http_headers",
        artifact_id=art1.artifact_id,
    )
    winner = mem.record_fact(
        scope_id="bc-demo",
        entity_type="domain",
        entity_value="api.acme.test",
        attribute="http_server",
        value="envoy/1.30",
        source="secondary_edge",
        artifact_id=art2.artifact_id,
        supersede=False,
    )
    mem.link_entities(
        scope_id="bc-demo",
        src_type="domain",
        src_value="api.acme.test",
        relation="resolves_to",
        dst_type="ip",
        dst_value="203.0.113.55",
        source="passive_dns",
        artifact_id=art1.artifact_id,
    )

    # Status shows 2 conflicts
    st = _run_cli(
        [
            "osint",
            "--db-path",
            str(db_path),
            "status",
            "--scope-id",
            "bc-demo",
            "--json",
        ],
        drift_root=tmp_path,
    )
    assert st.returncode == 0
    assert json.loads(st.stdout)["counts"]["conflicting"] == 2

    # Resolve conflict via CLI
    res = _run_cli(
        [
            "osint",
            "--db-path",
            str(db_path),
            "resolve",
            str(winner.id),
            "--reason",
            "direct TLS verification",
            "--json",
        ],
        drift_root=tmp_path,
    )
    assert res.returncode == 0
    assert json.loads(res.stdout)["epistemic_status"] == "observed"

    # Query entity via CLI
    qry = _run_cli(
        [
            "osint",
            "--db-path",
            str(db_path),
            "query",
            "api.acme.test",
            "--include-retired",
        ],
        drift_root=tmp_path,
    )
    assert qry.returncode == 0
    assert "[OBSERVED] http_server = envoy/1.30" in qry.stdout
    assert "[RETIRED] http_server = nginx/1.25" in qry.stdout

    # Correlate via CLI
    corr = _run_cli(
        ["osint", "--db-path", str(db_path), "correlate", "api.acme.test", "--json"],
        drift_root=tmp_path,
    )
    assert corr.returncode == 0
    corr_data = json.loads(corr.stdout)
    assert "203.0.113.55" in corr_data["entities_by_type"]["ip"]

    # Export sealed dossier via CLI
    export_dir = tmp_path / "exported_dossier"
    dos = _run_cli(
        [
            "osint",
            "--db-path",
            str(db_path),
            "dossier",
            "api.acme.test",
            "--scope-id",
            "bc-demo",
            "--format",
            "json",
            "--export",
            str(export_dir),
        ],
        drift_root=tmp_path,
    )
    assert dos.returncode == 0
    paths = json.loads(dos.stdout)
    assert Path(paths["json"]).is_file()
    assert Path(paths["markdown"]).is_file()
    assert Path(paths["sha256sums"]).is_file()


def test_cli_playbook_list_and_demo(tmp_path):
    pb_list = _run_cli(["osint", "playbook", "list", "--json"], drift_root=tmp_path)
    assert pb_list.returncode == 0
    names = {item["name"] for item in json.loads(pb_list.stdout)}
    assert {
        "domain_passive_baseline",
        "web_surface_triage",
        "org_github_footprint",
        "cve_exposure_check",
    } <= names

    demo_out = tmp_path / "cli_demo"
    demo = _run_cli(["osint", "demo", "--out-dir", str(demo_out)], drift_root=tmp_path)
    assert demo.returncode == 0, demo.stderr
    assert "SHA256SUMS verified OK" in demo.stdout
    assert "[RESTART OK] plugin=osint" in demo.stdout
