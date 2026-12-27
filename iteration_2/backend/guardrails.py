"""Static regex guardrails blocking catastrophic PowerShell commands pre-execution."""

import re
from typing import List, Pattern

from pydantic import BaseModel, Field

BANNED_PATTERNS: List[str] = [
    r"(?i)\bformat-volume\b",
    r"(?i)\bdiskpart\b",
    r"(?i)\b(rmdir|rd)\s+.*c:\\.*(/s|/q)\b",
    r"(?i)\b(rmdir|rd)\s+.*(/s|/q).*c:\\",
    r"(?i)\b(remove-item|rm|ri)\b.*c:\\.*-recurse\b",
    r"(?i)\b(remove-item|rm|ri)\b.*-recurse.*c:\\",
    r"(?i)\bclear-disk\b",
    r"(?i)(?:-e(?:nc(?:odedcommand)?)?)\s+[A-Za-z0-9+/=]{8,}",
    r"(?i)\b(invoke-expression|iex)\b",
    r"(?i)\breg\s+delete\s+hklm\\(system|software|sam|security)\b",
    r"(?i)\bbcdedit\b.*(/delete|/set)\b",
    r"(?i)\bvssadmin\s+delete\s+shadows\b",
]

COMPILED_BANNED_PATTERNS: List[Pattern[str]] = [
    re.compile(pattern) for pattern in BANNED_PATTERNS
]


class GuardrailViolationError(ValueError):
    """Raised when a PowerShell script violates static safety guardrails."""

    def __init__(self, violations: List[str]) -> None:
        self.violations = violations
        super().__init__(
            f"Script blocked by static guardrails ({len(violations)} violation(s)): "
            + "; ".join(violations)
        )


class GuardrailResult(BaseModel):
    """Outcome of scanning a PowerShell script against static guardrails."""

    allowed: bool
    violations: List[str] = Field(default_factory=list)
    matched_patterns: List[str] = Field(default_factory=list)


def check_script_guardrails(script: Optional[str]) -> GuardrailResult:
    """Scan a PowerShell script against `BANNED_PATTERNS` and return a structured result."""
    if not script or not script.strip():
        return GuardrailResult(allowed=True)

    violations: List[str] = []
    matched_patterns: List[str] = []

    for pattern_str, compiled in zip(BANNED_PATTERNS, COMPILED_BANNED_PATTERNS):
        match = compiled.search(script)
        if match:
            matched_patterns.append(pattern_str)
            violations.append(f"Matched banned pattern `{pattern_str}` on `{match.group(0).strip()}`")

    return GuardrailResult(
        allowed=len(violations) == 0,
        violations=violations,
        matched_patterns=matched_patterns,
    )


def scan_script(script: Optional[str]) -> List[str]:
    """Return a list of guardrail violation descriptions (empty if safe)."""
    return check_script_guardrails(script).violations


def is_script_allowed(script: Optional[str]) -> bool:
    """Return True if the script passes all static regex guardrails."""
    return check_script_guardrails(script).allowed


def assert_script_safe(script: Optional[str]) -> None:
    """Raise `GuardrailViolationError` if the script matches any banned pattern."""
    result = check_script_guardrails(script)
    if not result.allowed:
        raise GuardrailViolationError(result.violations)
