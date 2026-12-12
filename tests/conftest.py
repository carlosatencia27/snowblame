from pathlib import Path

import pytest

from snowblame.config import Config
from snowblame.models import QueryRow

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """Cada prueba corre en una carpeta vacía: un snowblame.toml ajeno no puede colarse."""
    monkeypatch.chdir(tmp_path)
    for name in (
        "CONFIG",
        "WAREHOUSES",
        "FORMAT",
        "FAIL_ON",
        "CREDIT_PRICE",
        "LOG_LEVEL",
        "AUDIT_LOG",
    ):
        monkeypatch.delenv(f"SNOWBLAME_{name}", raising=False)


@pytest.fixture
def config():
    return Config(warehouses=["*"])


@pytest.fixture
def row():
    def make(sql="select 1", **kwargs):
        values = {"user_name": "U", "warehouse_name": "WH", "credits": 10, **kwargs}
        return QueryRow(query_text=sql, **values)

    return make
