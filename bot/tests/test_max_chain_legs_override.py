"""Тесты приоритета и семантики max_chain_legs (per-bot / global / env)."""
import json

import config


class _Cfg:
    max_chain_legs = 4


def _write(tmp_path, payload):
    p = tmp_path / "max_chain_legs.json"
    p.write_text(json.dumps(payload), encoding="utf-8")
    return str(p)


def test_per_bot_when_no_global_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", str(tmp_path / "missing.json"))
    assert config.max_chain_legs(_Cfg()) == 4
    assert config.chain_max_steps(_Cfg()) == 3

    cfg0 = _Cfg()
    cfg0.max_chain_legs = 0
    assert config.max_chain_legs(cfg0) == 0
    assert config.chain_max_steps(cfg0) == -1


def test_global_override_values(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", _write(tmp_path, {"max_chain_legs": 3}))
    assert config.max_chain_legs(_Cfg()) == 3
    assert config.chain_max_steps(_Cfg()) == 2


def test_global_zero_means_unlimited_not_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", _write(tmp_path, {"max_chain_legs": 0}))
    assert config.max_chain_legs(_Cfg()) == 0
    assert config.chain_max_steps(_Cfg()) == -1


def test_global_one_means_no_reverse(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", _write(tmp_path, {"max_chain_legs": 1}))
    assert config.max_chain_legs(_Cfg()) == 1
    assert config.chain_max_steps(_Cfg()) == 0


def test_env_max_chain_legs_beats_global_file(monkeypatch, tmp_path):
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", _write(tmp_path, {"max_chain_legs": 1}))
    monkeypatch.setenv("MAX_CHAIN_LEGS", "5")
    assert config.max_chain_legs(_Cfg()) == 5


def test_invalid_global_json_falls_back_to_per_bot(monkeypatch, tmp_path):
    p = tmp_path / "broken.json"
    p.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", str(p))
    assert config.max_chain_legs(_Cfg()) == 4


def test_testnet_uses_separate_default_file(monkeypatch):
    monkeypatch.delenv("MAX_CHAIN_LEGS_FILE", raising=False)
    monkeypatch.setenv("BOT_ENV", "live")
    assert config._global_chain_legs_file() == "/app/data/max_chain_legs.json"
    monkeypatch.setenv("BOT_ENV", "testnet")
    assert config._global_chain_legs_file() == "/app/data/max_chain_legs_testnet.json"
