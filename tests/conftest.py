import pytest

from app.prices import EDS_GATE


@pytest.fixture(autouse=True)
def no_eds_spacing(monkeypatch):
    """Tests use mock transports: don't wait between calls to Energi Data Service."""
    monkeypatch.setattr(EDS_GATE, "spacing", 0.0)
    monkeypatch.setattr(EDS_GATE, "_next", 0.0)
