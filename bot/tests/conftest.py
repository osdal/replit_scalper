"""Общие фикстуры тестов бота.

Важно: некоторые тестовые модули при импорте подхватывают .env (dotenv) и
выставляют BINANCE_TESTNET=true. Источник веса gate читается в момент создания
объекта, поэтому без явного значения тесты header-режима зависели бы от порядка
импорта. По умолчанию фиксируем header (историческое поведение); тесты
локального счётчика выставляют BINANCE_WEIGHT_SOURCE явно.
"""
import pytest


@pytest.fixture(autouse=True)
def _default_weight_source(monkeypatch):
    monkeypatch.setenv("BINANCE_WEIGHT_SOURCE", "header")
    # .env репозитория может выставлять BINANCE_TESTNET=true. На testnet gate
    # принудительно считает вес локально (заголовок там общий), и тесты с
    # shed по заголовку ломались бы от порядка импорта. Тесты, которым нужен
    # testnet-режим, выставляют переменную сами.
    monkeypatch.setenv("BINANCE_TESTNET", "false")


@pytest.fixture(autouse=True)
def _isolate_max_chain_legs(monkeypatch, tmp_path):
    """Тесты не должны зависеть от боевого global override файла в data/."""
    monkeypatch.delenv("MAX_CHAIN_LEGS", raising=False)
    monkeypatch.setenv("MAX_CHAIN_LEGS_FILE", str(tmp_path / "no_global_max_chain_legs.json"))
