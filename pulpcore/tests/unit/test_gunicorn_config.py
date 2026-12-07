import sys

import pytest

from pulpcore.app.entrypoint import PulpcoreApiApplication


@pytest.fixture(autouse=True)
def isolate_gunicorn_config(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["pulpcore-api"])
    monkeypatch.delenv("GUNICORN_CMD_ARGS", raising=False)


def test_limit_request_field_size_default():
    application = PulpcoreApiApplication({})

    assert application.cfg.limit_request_field_size == 32768


def test_limit_request_field_size_cli_override():
    application = PulpcoreApiApplication({"limit_request_field_size": 16384})

    assert application.cfg.limit_request_field_size == 16384


def test_limit_request_field_size_from_config_file(tmp_path, monkeypatch):
    config_file = tmp_path / "gunicorn.conf.py"
    config_file.write_text("limit_request_field_size = 16384\n")
    monkeypatch.setattr(sys, "argv", ["pulpcore-api", "--config", str(config_file)])

    application = PulpcoreApiApplication({})

    assert application.cfg.limit_request_field_size == 16384
