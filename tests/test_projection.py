"""Tests for the MVP monthly pro forma projection."""

import math

import pytest
from pydantic import ValidationError

from app import ProFormaInput, create_projection


def test_projection_has_twelve_months_and_expected_columns():
    df = create_projection(ProFormaInput(monthly_revenue=10_000, growth_rate=0.0))
    assert list(df.columns) == [
        "month",
        "revenue",
        "gross_profit",
        "cac",
        "net_cash_flow",
    ]
    assert list(df["month"]) == list(range(1, 13))
    assert df["revenue"].tolist() == [10_000.0] * 12


def test_growth_compounds_monthly_revenue():
    df = create_projection(
        ProFormaInput(monthly_revenue=100.0, growth_rate=0.10, cac=0.0, gross_margin=1.0)
    )
    assert df["revenue"].iloc[0] == pytest.approx(100.0)
    assert df["revenue"].iloc[1] == pytest.approx(110.0)
    assert df["revenue"].iloc[11] == pytest.approx(100.0 * (1.10**11))


def test_net_cash_flow_is_gross_profit_minus_cac():
    df = create_projection(
        ProFormaInput(
            monthly_revenue=1_000.0, growth_rate=0.0, cac=50.0, gross_margin=0.4
        )
    )
    assert df["gross_profit"].iloc[0] == pytest.approx(400.0)
    assert df["net_cash_flow"].iloc[0] == pytest.approx(350.0)


def test_zero_revenue_is_allowed():
    df = create_projection(ProFormaInput(monthly_revenue=0.0, cac=25.0, gross_margin=0.5))
    assert df["revenue"].sum() == 0.0
    assert df["net_cash_flow"].iloc[0] == pytest.approx(-25.0)


@pytest.mark.parametrize("value", [math.inf, -math.inf, math.nan])
def test_non_finite_monthly_revenue_is_rejected(value):
    with pytest.raises(ValidationError):
        ProFormaInput(monthly_revenue=value)


def test_negative_growth_reduces_later_revenue():
    df = create_projection(ProFormaInput(monthly_revenue=100.0, growth_rate=-0.5))
    assert df["revenue"].iloc[1] == pytest.approx(50.0)
    assert df["revenue"].iloc[2] == pytest.approx(25.0)
