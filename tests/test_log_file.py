"""The log also goes to a rotating file on /data so it survives a redeploy."""

from __future__ import annotations

import logging
import logging.handlers

from frigate_event_processor.__main__ import LOG_FORMAT, add_log_file
from frigate_event_processor.settings import Settings, settings_from_dict


def test_defaults_put_the_log_on_the_data_volume():
    s = Settings()
    assert s.log_file == "/data/logs/frigate-event-processor.log"
    assert s.log_file_max_bytes == 10 * 1024 * 1024 and s.log_file_backups == 5
    custom = settings_from_dict({"log_file": None, "log_file_backups": "3"})
    assert custom.log_file is None and custom.log_file_backups == 3


def test_log_file_is_written_rotated_and_formatted(tmp_path):
    path = tmp_path / "logs" / "fep.log"  # parent directory created
    settings = settings_from_dict({"log_file": str(path), "log_file_max_bytes": 2000,
                                   "log_file_backups": 2})
    root = logging.getLogger()
    old_level = root.level
    root.setLevel(logging.INFO)
    handler = add_log_file(settings)
    try:
        assert isinstance(handler, logging.handlers.RotatingFileHandler)
        assert handler.formatter._fmt == LOG_FORMAT
        log = logging.getLogger("frigate_event_processor.test")
        for i in range(100):
            log.warning("line %03d %s", i, "x" * 40)
        handler.flush()
    finally:
        root.removeHandler(handler)
        handler.close()
        root.setLevel(old_level)
    files = sorted(p.name for p in path.parent.iterdir())
    assert files == ["fep.log", "fep.log.1", "fep.log.2"]  # only 2 backups kept
    assert all(p.stat().st_size <= 2000 for p in path.parent.iterdir())
    last = path.read_text().splitlines()[-1]
    assert " WARNING frigate_event_processor.test: line 099 " in last


def test_off_or_unwritable_log_file_does_not_stop_the_processor(tmp_path, caplog):
    assert add_log_file(settings_from_dict({"log_file": None})) is None
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("")
    with caplog.at_level(logging.WARNING):
        assert add_log_file(settings_from_dict({"log_file": str(blocker / "x.log")})) is None
    assert "Not logging to" in caplog.text
