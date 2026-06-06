"""Shared fixtures: a temp config pointing at throwaway dirs, an initialized DB, and the
committed sample audio file the gate probes with real ffprobe.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from cadence.config import Config, load_config
from cadence.db import Database

FIXTURE_AUDIO = Path(__file__).parent / "fixtures" / "sample.opus"


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    """A real Config parsed from a temp config.toml, with all state under tmp_path."""
    toml = f"""
[paths]
library_dir = "{tmp_path / 'library'}"
db_path     = "{tmp_path / 'cadence.db'}"

[download]
transcode      = "native"
mp3_bitrate    = "256k"
yt_dlp_archive = "{tmp_path / 'archive.txt'}"

[server]
host = "127.0.0.1"
port = 8765

[worker]
max_attempts   = 3
backoff_base_s = 5

[llm]
base_url = "http://localhost:11434/v1"
model    = "qwen2.5:7b"

[lastfm]
api_key = ""          # off by default — keeps tests isolated from a real project-root .env
enabled = false

[bpm]
default_band = [165, 175]

[device]
mount       = "/media/test/CADENCE"
size_cap_gb = 60

[loudness]
target_lufs = -16
"""
    path = tmp_path / "config.toml"
    path.write_text(toml)
    return load_config(path)


@pytest.fixture
def db(cfg: Config) -> Database:
    database = Database(cfg.paths.db_path)
    database.init()
    return database


@pytest.fixture
def fixture_audio() -> Path:
    assert FIXTURE_AUDIO.exists(), "run the fixture-generation step; sample.opus missing"
    return FIXTURE_AUDIO
