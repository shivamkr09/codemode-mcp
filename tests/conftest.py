import pytest


@pytest.fixture(autouse=True, scope="session")
def _isolated_home(tmp_path_factory):
    """Keep usage databases and OAuth tokens out of the real home directory."""
    mp = pytest.MonkeyPatch()
    mp.setenv("CODEMODE_HOME", str(tmp_path_factory.mktemp("codemode-home")))
    yield
    mp.undo()
