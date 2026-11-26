import pytest

from winbench import tools
from winbench.lease import Lease


@pytest.fixture(autouse=True)
def no_lease(monkeypatch):
    """Tool tests run without the multi-session lease unless a test installs its own."""
    monkeypatch.setattr(tools, "_lease", Lease(lambda: None, enabled=False))
