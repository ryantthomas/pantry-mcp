import pytest


@pytest.fixture(autouse=True)
def isolated_pantry(tmp_path, monkeypatch):
    """Every test gets its own pantry so nothing touches the real one."""
    monkeypatch.setenv("PANTRY_HOME", str(tmp_path / "pantry"))
    yield
