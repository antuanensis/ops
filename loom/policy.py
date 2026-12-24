"""Eligibility gate: ALLOW, HOLD or DENY before any expensive work."""

from __future__ import annotations

import datetime as dt

DENY_VALUES = {"deny", "prohibited", "noncommercial", "non-commercial"}


def _terms_expired(expires, as_of: str) -> str | None:
    if expires is None:
        return None
    if not isinstance(expires, str) or not expires:
        return "expiry date must be an ISO date or null"
    try:
        expired = dt.date.fromisoformat(expires) < dt.date.fromisoformat(as_of)
    except ValueError:
        return f"invalid expiry date {expires!r}"
    return f"terms expired on {expires}" if expired else None


def evaluate(
    dependencies: list[dict],
    *,
    purpose: str = "local_evaluation",
    profile: str = "general",
    as_of: str | None = None,
) -> dict:
    as_of = as_of or dt.date.today().isoformat()
    required = ["run", "use_output"]
    if purpose == "commercial":
        required.append("commercial")

    deny: list[str] = []
    hold: list[str] = []

    for raw in dependencies if isinstance(dependencies, list) else []:
        dep = raw if isinstance(raw, dict) else {}
        dep_id = str(dep.get("id", "<missing>"))
        dep_profile = dep.get("profile")
        if not isinstance(dep_profile, str) or not dep_profile:
            hold.append(f"{dep_id}: profile is required")
            continue
        if dep_profile != profile:
            deny.append(f"{dep_id}: profile {dep_profile!r} is not allowed for {profile!r}")
            continue

        terms = dep.get("terms")
        if not isinstance(terms, dict):
            hold.append(f"{dep_id}: terms are required")
        elif not all(isinstance(terms.get(k), str) and terms[k] for k in ("name", "version", "digest")):
            hold.append(f"{dep_id}: terms name, version and digest are required")

        if "expires" not in dep:
            hold.append(f"{dep_id}: expires must be explicit (null means no expiry)")
        else:
            expiry_reason = _terms_expired(dep.get("expires"), as_of)
            if expiry_reason:
                hold.append(f"{dep_id}: {expiry_reason}")

        permissions = dep.get("permissions")
        if not isinstance(permissions, dict):
            hold.append(f"{dep_id}: permissions are required")
        else:
            for operation in required:
                value = permissions.get(operation)
                if value == "allow":
                    continue
                if isinstance(value, str) and value.lower() in DENY_VALUES:
                    deny.append(f"{dep_id}: operation {operation!r} is prohibited by its terms")
                else:
                    hold.append(f"{dep_id}: operation {operation!r} is unknown or undocumented")

    if deny:
        decision = "DENY"
    elif hold:
        decision = "HOLD"
    else:
        decision = "ALLOW"
    return {
        "decision": decision,
        "reasons": deny + hold,
        "purpose": purpose,
        "profile": profile,
        "as_of": as_of,
    }
