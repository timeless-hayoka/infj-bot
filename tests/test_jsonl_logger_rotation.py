"""Exercise recovery from malformed records and filesystem rotation failures."""

from drift.core.jsonl_logger import HardenedJsonlLogger


def test_read_continues_after_non_object_record(tmp_path):
    path = tmp_path / "events.jsonl"
    path.write_text(
        '{"timestamp": "2026-01-01"}\n["not an event"]\n'
        '{"timestamp": "2026-01-03", "status": "ok"}\n',
        encoding="utf-8",
    )
    logger = HardenedJsonlLogger(path)
    assert list(logger.read_lines(since="2026-01-02")) == [
        {"timestamp": "2026-01-03", "status": "ok"}
    ]


def test_rotation_error_leaves_existing_log_intact(tmp_path, monkeypatch):
    path = tmp_path / "events.jsonl"
    path.write_text('{"status": "original"}\n', encoding="utf-8")
    logger = HardenedJsonlLogger(path, max_bytes=1)

    def fail_move(*_args):
        raise PermissionError("simulated denied rename")

    monkeypatch.setattr("drift.core.jsonl_logger.shutil.move", fail_move)
    assert not logger.append({"status": "new"})
    assert not logger.write_raw("new line")
    assert path.read_text(encoding="utf-8") == '{"status": "original"}\n'
