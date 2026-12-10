"""The CRM is shared: deal journeys default to deals converted from Sales Academy leads."""

import pytest

from app.modules.sales.settings import SalesSettings


def test_default_tracks_only_our_deals(monkeypatch) -> None:
    monkeypatch.delenv("CRM_DEAL_CATEGORY_ID", raising=False)
    assert SalesSettings(_env_file=None).crm_deal_category_id is None


@pytest.mark.parametrize(("raw", "expected"), [("", None), ("none", None), ("NULL", None), ("0", 0), ("4", 4)])
def test_env_values(monkeypatch, raw, expected) -> None:
    monkeypatch.setenv("CRM_DEAL_CATEGORY_ID", raw)
    assert SalesSettings(_env_file=None).crm_deal_category_id == expected
