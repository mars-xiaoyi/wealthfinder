import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_pycollect_makeitem(collector, name, obj):
    """Collect nothing from conftest.py files, and only test_* functions and Test* classes
    from test_*.py files.

    Files still named test_*.py follow the old naming and import functions under test by
    their bare names, which the "[!_]*" function pattern would collect as tests.
    """
    if not isinstance(collector, pytest.Module):
        return None
    file_name = collector.path.name
    if file_name == "conftest.py":
        return []
    if file_name.startswith("test_") and not name.startswith(("test_", "Test")):
        return []
    return None
