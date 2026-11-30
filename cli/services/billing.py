"""Read-only Cloud Billing details for the active GCP project."""

from __future__ import annotations

import json
import subprocess

from cli.services.vm import run_gcloud


def _gcloud_json(args: list[str]) -> dict | list | None:
    try:
        result = run_gcloud(args, check=False, timeout=30)
        if result.returncode != 0 or not result.stdout.strip():
            return None
        value = json.loads(result.stdout)
        return value if isinstance(value, (dict, list)) else None
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def get_billing_overview(project: str) -> dict:
    """Return billing account, configured budgets, and optional exported costs."""
    overview = {
        "project": project,
        "billing_enabled": None,
        "billing_account": None,
        "billing_account_name": None,
        "budgets": [],
        "credits_url": None,
    }
    if not project:
        return overview

    project_info = _gcloud_json([
        "billing", "projects", "describe", project, "--format=json"
    ])
    if isinstance(project_info, dict):
        overview["billing_enabled"] = project_info.get("billingEnabled")
        account_path = project_info.get("billingAccountName")
        if account_path:
            overview["billing_account"] = account_path.rsplit("/", 1)[-1]

    account = overview["billing_account"]
    if account:
        overview["credits_url"] = f"https://console.cloud.google.com/billing/{account}/credits"
        account_info = _gcloud_json([
            "billing", "accounts", "describe", account, "--format=json"
        ])
        if isinstance(account_info, dict):
            overview["billing_account_name"] = account_info.get("displayName")
        budgets = _gcloud_json([
            "billing", "budgets", "list", f"--billing-account={account}",
            "--format=json",
        ])
        if isinstance(budgets, list):
            overview["budgets"] = budgets

    return overview


def budget_amount(budget: dict) -> str:
    """Format a fixed or last-period budget amount without assuming currency."""
    amount = budget.get("amount", {})
    if "specifiedAmount" in amount:
        value = amount["specifiedAmount"]
        units = float(value.get("units", 0) or 0)
        nanos = float(value.get("nanos", 0) or 0) / 1_000_000_000
        return f"{value.get('currencyCode', '')} {units + nanos:,.2f}".strip()
    if "lastPeriodAmount" in amount:
        return "last period's spend"
    return "amount unavailable"


