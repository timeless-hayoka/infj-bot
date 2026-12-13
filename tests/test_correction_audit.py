import json
import sqlite3

from drift.interfaces.cli import build_parser


def invoke(*args):
    parsed = build_parser().parse_args(["memory", "correction-audit", *map(str, args)])
    return parsed.func(parsed)


def test_export_latest_correction_and_audit_without_changing_database(tmp_path, capsys):
    state = tmp_path / "state"
    state.mkdir()
    database = state / "being.db"
    with sqlite3.connect(database) as conn:
        conn.execute("CREATE TABLE history (value TEXT)")
        conn.execute("INSERT INTO history VALUES ('original')")
    conn.close()
    before = database.read_bytes()
    source = tmp_path / "events.jsonl"
    source.write_text(
        "\n".join(
            json.dumps(
                {
                    "interaction_id": str(index),
                    "user_prompt": "Inspect SQLite",
                    "bot_response": "obsolete answer",
                    "topic": "SQLite",
                    "correction_key": key,
                    "user_correction": correction,
                }
            )
            for index, (key, correction) in enumerate(
                [
                    ("mode", "obsolete correction"),
                    ("mode", "read the mode"),
                    ("lock", "read the lock"),
                ]
            )
        )
    )
    output, log = tmp_path / "rules.json", tmp_path / "audit.log"
    args = (
        "--input",
        source,
        "--state-dir",
        state,
        "--rules-output",
        output,
        "--audit-log",
        log,
    )
    assert invoke(*args, "--check") == 0
    assert not output.exists() and not log.exists()
    capsys.readouterr()

    assert invoke(*args) == 0
    report = json.loads(output.read_text())
    rules = report["rules"]
    assert [rule["directive"] for rule in rules[:2]] == [
        "read the mode",
        "read the lock",
    ]
    assert rules[0]["source_interaction_ids"] == ["1"]
    assert rules[2]["rule_type"] == "TOPIC_FOCUS"
    assert all("obsolete" not in rule["directive"] for rule in rules)
    assert report["databases"]["being.db"] == {
        "integrity": "ok",
        "journal_mode": "delete",
    }
    assert report["databases"]["nexus.db"]["integrity"] == "missing"
    assert database.read_bytes() == before
    first_log = log.read_text()
    assert capsys.readouterr().out == first_log
    assert invoke(*args) == 0
    assert log.read_text().startswith(first_log)
    assert len(log.read_text().splitlines()) == 2 * len(first_log.splitlines())


def test_audit_rejects_duplicate_events_and_preserves_output_on_corruption(
    tmp_path, capsys
):
    event = (
        '{"interaction_id":"one","user_prompt":"SQLite","user_correction":"check it"}\n'
    )
    source = tmp_path / "events.jsonl"
    source.write_text(event * 2)
    output, log = tmp_path / "rules.json", tmp_path / "audit.log"
    output.write_text('{"prior": true}')
    args = ("--state-dir", tmp_path, "--rules-output", output, "--audit-log", log)

    assert invoke(*args, "--input", source) == 1
    assert ":2: interaction_id must be unique" in capsys.readouterr().err
    assert not log.exists()

    (tmp_path / "being.db").write_bytes(b"invalid SQLite")
    assert invoke(*args, "--demo") == 1
    assert "being.db:" in capsys.readouterr().err
    assert json.loads(output.read_text()) == {"prior": True}


def test_audit_rejects_log_hard_link_to_state_database(tmp_path, capsys):
    database = tmp_path / "being.db"
    database.write_bytes(b"database bytes")
    log = tmp_path / "audit.log"
    log.hardlink_to(database)
    assert (
        invoke(
            "--demo",
            "--state-dir",
            tmp_path,
            "--rules-output",
            tmp_path / "rules.json",
            "--audit-log",
            log,
        )
        == 1
    )
    assert "aliases" in capsys.readouterr().err
    assert database.read_bytes() == b"database bytes"
