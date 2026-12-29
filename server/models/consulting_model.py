"""
Consulting firm financial model.

This module provides functions to compute revenues, costs and cash flows for a
consulting or professional services firm based on the assumptions defined in
`schemas/v1/consulting.json`. It is meant to illustrate how different
staffing mixes, utilization rates and overheads translate into profit and cash
flow. The calculations are simplified and assume constant staffing levels
throughout the model horizon.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass
class StaffLevel:
    headcount: int
    billing_rate: float  # $/hour
    salary: float  # $/year
    utilization: float  # fraction of available hours that are billable
    realization: float  # fraction of billed hours collected as revenue


@dataclass
class ConsultingInputs:
    partners: StaffLevel
    managers: StaffLevel
    analysts: StaffLevel
    retainer_fraction: float  # fraction of revenue from retainers
    project_fraction: float  # fraction of revenue from projects
    overhead: dict[str, float]
    working_capital: dict[str, float]
    financing: dict[str, float]
    tax_rate: float


def _finite_irr(cashflows: list[float]) -> float | None:
    """Return a finite IRR or None when the series cannot support one."""
    try:
        import numpy_financial as npf

        irr_val = float(npf.irr(cashflows))
    except (ArithmeticError, TypeError, ValueError, ImportError):
        return None
    return irr_val if math.isfinite(irr_val) else None


def _validate_staff_level(name: str, level: StaffLevel) -> None:
    if level.headcount < 0:
        raise ValueError(f"{name}.headcount must be non-negative")
    for field_name in ("billing_rate", "salary"):
        value = getattr(level, field_name)
        if not math.isfinite(value) or value < 0:
            raise ValueError(f"{name}.{field_name} must be a finite non-negative number")
    for field_name in ("utilization", "realization"):
        value = getattr(level, field_name)
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f"{name}.{field_name} must be between 0 and 1")


def calculate_income_statement(
    inputs: ConsultingInputs, years: int = 5
) -> dict[str, Any]:
    """Calculate a simplified income statement for a consulting firm.

    Args:
        inputs: ConsultingInputs object.
        years: Number of years to forecast.

    Returns:
        Dictionary with annual revenues, expenses, EBITDA, net income and IRR.
    """
    if years < 1:
        raise ValueError("years must be positive")
    _validate_staff_level("partners", inputs.partners)
    _validate_staff_level("managers", inputs.managers)
    _validate_staff_level("analysts", inputs.analysts)
    if not math.isfinite(inputs.tax_rate) or not 0 <= inputs.tax_rate <= 1:
        raise ValueError("tax_rate must be between 0 and 1")
    for name in ("retainer_fraction", "project_fraction"):
        value = getattr(inputs, name)
        if not math.isfinite(value) or not 0 <= value <= 1:
            raise ValueError(f"{name} must be between 0 and 1")
    if abs((inputs.retainer_fraction + inputs.project_fraction) - 1.0) > 1e-9:
        raise ValueError("retainer_fraction and project_fraction must sum to 1")
    for mapping_name in ("overhead", "working_capital", "financing"):
        mapping = getattr(inputs, mapping_name)
        for key, value in mapping.items():
            if not math.isfinite(value):
                raise ValueError(f"{mapping_name}.{key} must be a finite number")

    available_hours = 52 * 40  # 40h/week for 52 weeks

    # Revenue per year for each staff level
    def revenue_for_level(level: StaffLevel) -> float:
        billable_hours = level.headcount * available_hours * level.utilization
        billed_revenue = billable_hours * level.billing_rate
        collected = billed_revenue * level.realization
        return collected

    annual_revenue = (
        revenue_for_level(inputs.partners)
        + revenue_for_level(inputs.managers)
        + revenue_for_level(inputs.analysts)
    )

    # Allocate between retainer and project revenue if needed
    retainer_rev = annual_revenue * inputs.retainer_fraction
    project_rev = annual_revenue * inputs.project_fraction

    # Expenses: salaries and overhead
    total_salaries = (
        inputs.partners.headcount * inputs.partners.salary
        + inputs.managers.headcount * inputs.managers.salary
        + inputs.analysts.headcount * inputs.analysts.salary
    )
    overhead_total = sum(inputs.overhead.values())
    operating_expenses = total_salaries + overhead_total

    debt_amount = float(inputs.financing.get("debt_amount", 0.0) or 0.0)
    debt_interest_rate = float(inputs.financing.get("debt_interest_rate", 0.0) or 0.0)
    if debt_amount < 0 or debt_interest_rate < 0:
        raise ValueError("debt_amount and debt_interest_rate must be non-negative")
    interest_expense = debt_amount * debt_interest_rate

    # Simple tax on earnings before tax after interest
    ebitda = annual_revenue - operating_expenses
    taxable_income = max(0.0, ebitda - interest_expense)
    tax = taxable_income * inputs.tax_rate
    net_income = ebitda - interest_expense - tax

    equity_investment = float(inputs.financing.get("equity_investment", 0.0) or 0.0)
    if equity_investment < 0:
        raise ValueError("equity_investment must be non-negative")

    # Build cashflows for IRR: equity investment at year 0 and subsequent
    # cashflows equal after-tax income. Remaining debt is repaid in the final year.
    cashflows = [-equity_investment]
    for year in range(years):
        cashflow = net_income
        if year == years - 1:
            cashflow -= debt_amount
        cashflows.append(cashflow)

    return {
        "annual_revenue": annual_revenue,
        "retainer_revenue": retainer_rev,
        "project_revenue": project_rev,
        "operating_expenses": operating_expenses,
        "ebitda": ebitda,
        "net_income": net_income,
        "irr": _finite_irr(cashflows),
        "cashflows": cashflows,
    }


def example_inputs() -> ConsultingInputs:
    """Provide a sample consulting firm input set for demonstration purposes."""
    partners = StaffLevel(
        headcount=3,
        billing_rate=350.0,
        salary=250_000.0,
        utilization=0.6,
        realization=0.9,
    )
    managers = StaffLevel(
        headcount=6,
        billing_rate=250.0,
        salary=150_000.0,
        utilization=0.7,
        realization=0.9,
    )
    analysts = StaffLevel(
        headcount=12,
        billing_rate=150.0,
        salary=90_000.0,
        utilization=0.8,
        realization=0.85,
    )
    overhead = {
        "rent": 300_000.0,
        "software": 100_000.0,
        "marketing": 200_000.0,
        "travel": 150_000.0,
        "admin_salaries": 400_000.0,
    }
    working_capital = {"wip_days": 30, "ar_days": 45, "ap_days": 15}
    financing = {
        "equity_investment": 1_000_000.0,
        "debt_amount": 0.0,
        "debt_interest_rate": 0.0,
        "debt_term": 0,
    }
    return ConsultingInputs(
        partners=partners,
        managers=managers,
        analysts=analysts,
        retainer_fraction=0.6,
        project_fraction=0.4,
        overhead=overhead,
        working_capital=working_capital,
        financing=financing,
        tax_rate=0.26,
    )
