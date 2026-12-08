import pytest

from app.worker import ALL_MODULES, UnknownWorkerModuleError, parse_modules


def test_parse_all_and_subset():
    assert parse_modules("all") == list(ALL_MODULES)
    assert parse_modules(" outbox , outbox") == ["outbox"]


def test_unknown_module_is_refused():
    with pytest.raises(UnknownWorkerModuleError):
        parse_modules("payments")
