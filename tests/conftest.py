import pytest


@pytest.fixture(autouse=True)
def _no_real_telegram_config(tmp_path, monkeypatch):
    """Cap test ha de llegir (ni trepitjar) la configuracio real de l'equip."""
    monkeypatch.setattr("rs485_labtest.notify.CONFIG_PATH", tmp_path / "telegram.env")
