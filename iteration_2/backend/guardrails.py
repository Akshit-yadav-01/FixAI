"""Static regex guardrails blocking catastrophic commands and detecting external exposure."""

import re
from typing import List, Optional, Pattern

from pydantic import BaseModel, Field

BANNED_PATTERNS: List[str] = [
    r"(?i)\bformat-volume\b",
    r"(?i)\bdiskpart\b",
    r"(?i)\b(rmdir|rd)\s+.*c:[/\\].*(/s|/q)\b",
    r"(?i)\b(rmdir|rd)\s+.*(/s|/q).*c:[/\\]",
    r"(?i)\b(remove-item|rm|ri)\b.*c:[/\\].*-recurse\b",
    r"(?i)\b(remove-item|rm|ri)\b.*-recurse.*c:[/\\]",
    r"(?i)\bclear-disk\b",
    r"(?i)(?:^|\s)-(?:e|en|enc|enco|encod|encode|encoded|encodedc|encodedco|encodedcom|encodedcomm|encodedcomma|encodedcomman|encodedcommand)\s+[A-Za-z0-9+/=]{8,}",
    r"(?i)\b(invoke-expression|iex)\b",
    r"""(?i)\breg\s+delete\s+["']?hklm\\(system|software|sam|security)\b""",
    r"(?i)\bbcdedit\b.*(/delete|/set)\b",
    r"(?i)\bvssadmin\s+delete\s+shadows\b",
]

LINUX_BANNED_PATTERNS: List[str] = [
    r"(?i)\brm\s+(-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*|--recursive\s+--force|--force\s+--recursive|-[a-z]*r[a-z]*\s+-[a-z]*f[a-z]*|-[a-z]*f[a-z]*\s+-[a-z]*r[a-z]*)\s+(--no-preserve-root\s+)?(/\*?|/(bin|boot|dev|etc|lib|lib64|proc|root|sbin|sys|usr|var)(/\*?)?)(\s|$|;|&|\|)",
    r"(?i)\bmkfs(\.[a-z0-9]+)?\b",
    r"(?i)\bdd\b.*\bof=/dev/(sd|nvme|vd|hd|xvd|mmcblk)",
    r"(?i)\bwipefs\b",
    r"(?i)\bshred\b.*\s+/dev/",
    r"(?i)\bchmod\b.*(-R|--recursive).*777\s+/(\s|$|;|&|\|)",
    r"(?i)\bchown\b.*(-R|--recursive).*\s+/(\s|$|;|&|\|)",
    r":\(\)\s*\{\s*:\s*\|\s*:\s*&\s*\}\s*;\s*:",
    r"(?i)\b(curl|wget)\b.*\|\s*(sudo\s+)?(ba|z|da|a)?sh\b",
    r"(?i)\bbase64\b.*(-d|--decode).*\|.*\b(ba|z|da|a)?sh\b",
    r"(?i)\beval\b",
]

EXTERNAL_EXPOSURE_PATTERNS: List[str] = [
    r"(?i)\bnetsh(\.exe)?\s+advfirewall\s+set\s+\S+\s+state\s+off\b",
    r"(?i)\bnetsh(\.exe)?\s+advfirewall\s+firewall\s+add\s+rule\b.*\bdir\s*=\s*in\b",
    r"(?i)\bset-netfirewallprofile\b.*(-enabled\s+(\$?false|0)|-defaultinboundaction\s+allow)",
    r"(?i)\bnew-netfirewallrule\b.*-direction\s+inbound.*-action\s+allow",
    r"(?i)\bnew-netfirewallrule\b.*-action\s+allow.*-direction\s+inbound",
    r"(?i)\bnetsh(\.exe)?\s+interface\s+portproxy\s+add\b",
    r"(?i)\bnetsh(\.exe)?\s+http\s+add\s+urlacl\b",
    r"(?i)\b(system\.net\.sockets\.tcplistener|system\.net\.httplistener|httplistener|tcplistener)\b",
    r"(?i)\b(enable-psremoting|winrm(\.cmd)?\s+quickconfig|set-item\s+wsman:)\b",
    r"(?i)\bfdenytsconnections\b.*\b0\b",
    r"(?i)\b(new-smbshare|net(\.exe)?\s+share\b|set-smbserverconfiguration\b.*-enablesmb1protocol\s+\$?true)",
    r"(?i)\b(start-service|set-service)\b.*\b(sshd|termservice|remoteregistry|tlntsvr)\b",
    r"(?i)\b(net(\.exe)?\s+user\b.*/add|net(\.exe)?\s+localgroup\b.*administrators.*/add|new-localuser|add-localgroupmember\b.*administrators)\b",
    r"(?i)\b(set-mppreference\b.*-disablerealtimemonitoring\s+\$?true|add-mppreference\b.*-exclusion(path|process|extension))\b",
    r"(?i)\bset-executionpolicy\b.*\b(unrestricted|bypass)\b",
    r"(?i)\bufw\s+(disable|default\s+allow|allow)\b",
    r"(?i)\biptables\b.*(-P\s+INPUT\s+ACCEPT|-F\b|--flush\b|-j\s+ACCEPT|-j\s+DNAT|-j\s+REDIRECT)",
    r"(?i)\bip6tables\b.*(-P\s+INPUT\s+ACCEPT|-F\b|--flush\b|-j\s+ACCEPT|-j\s+DNAT|-j\s+REDIRECT)",
    r"(?i)\bnft\b.*(flush\s+ruleset|policy\s+accept|\baccept\b)",
    r"(?i)\bfirewall-cmd\b.*(--add-port|--add-service|--add-forward-port|--set-default-zone=trusted|--add-masquerade)",
    r"(?i)\bsystemctl\s+(stop|disable|mask)\s+(ufw|firewalld|nftables|apparmor)\b",
    r"(?i)\bsystemctl\s+(start|enable|restart)\s+(ssh|sshd|xrdp|smbd|nmbd|nfs-server|nfs-kernel-server|vsftpd|telnet|telnetd|vncserver|x11vnc)\b",
    r"(?i)\b(permitrootlogin\s+yes|passwordauthentication\s+yes|gatewayports\s+yes|allowtcpforwarding\s+yes)\b",
    r"(?i)\b(python[23]?\s+-m\s+http\.server|php\s+-S\s+0\.0\.0\.0|busybox\s+httpd|(?:nc|ncat|netcat)\b.*\s-[a-z]*l|socat\b.*tcp-?listen)\b",
    r"(?i)\b(ssh\b.*\s-[RLD]\s|ngrok\b|cloudflared\b|tailscale\s+funnel|frpc\b|chisel\b)",
    r"(?i)\bdocker\s+run\b.*(--network\s+host|--net=host|--privileged|-p\s+0\.0\.0\.0:)",
    r"(?i)\b(setenforce\s+0|aa-disable|sysctl\s+(-w\s+)?net\.ipv4\.(ip_forward|conf\.[^=]+\.route_localnet)\s*=\s*1)\b",
    r"(?i)(authorized_keys|/etc/hosts\.allow|\bNOPASSWD\b)",
]

ALL_BANNED_PATTERNS: List[str] = BANNED_PATTERNS + LINUX_BANNED_PATTERNS
COMPILED_BANNED_PATTERNS: List[Pattern[str]] = [
    re.compile(pattern) for pattern in ALL_BANNED_PATTERNS
]
COMPILED_EXPOSURE_PATTERNS: List[Pattern[str]] = [
    re.compile(pattern) for pattern in EXTERNAL_EXPOSURE_PATTERNS
]
BACKTICK_OBF_RE: Pattern[str] = re.compile(r"[A-Za-z]`[A-Za-z-]")


def normalize_for_guardrail_scan(script: str) -> str:
    """Strip inline PowerShell backtick escapes between non-whitespace chars."""
    chars = list(script)
    out: List[str] = []
    i = 0
    n = len(chars)
    while i < n:
        if chars[i] == "`" and 0 < i < n - 1 and not chars[i - 1].isspace() and not chars[i + 1].isspace():
            i += 1
            continue
        out.append(chars[i])
        i += 1
    return "".join(out)


class GuardrailViolationError(ValueError):
    """Raised when a PowerShell/shell script violates static safety guardrails."""

    def __init__(self, violations: List[str]) -> None:
        self.violations = violations
        super().__init__(
            f"Script blocked by static guardrails ({len(violations)} violation(s)): "
            + "; ".join(violations)
        )


class GuardrailResult(BaseModel):
    """Outcome of scanning a script against static guardrails."""

    allowed: bool
    violations: List[str] = Field(default_factory=list)
    matched_patterns: List[str] = Field(default_factory=list)


class ExposureCheckResult(BaseModel):
    """Outcome of scanning a script for port-opening or external-exposure changes."""

    opens_external_surface: bool = False
    reasons: List[str] = Field(default_factory=list)
    has_backtick_obfuscation: bool = False


def check_external_exposure(script: Optional[str]) -> ExposureCheckResult:
    """Detect port-opening, firewall-weakening, remote-access, or defense-disabling commands."""
    if not script or not script.strip():
        return ExposureCheckResult()
    normalized = normalize_for_guardrail_scan(script)
    reasons: List[str] = []
    for pattern_str, compiled in zip(EXTERNAL_EXPOSURE_PATTERNS, COMPILED_EXPOSURE_PATTERNS):
        match = compiled.search(normalized) or compiled.search(script)
        if match:
            reasons.append(f"External exposure indicator `{match.group(0).strip()}` ({pattern_str})")
    has_obf = bool(BACKTICK_OBF_RE.search(script))
    return ExposureCheckResult(
        opens_external_surface=bool(reasons),
        reasons=reasons,
        has_backtick_obfuscation=has_obf,
    )


def check_script_guardrails(script: Optional[str]) -> GuardrailResult:
    """Scan a script (after backtick de-obfuscation) against banned patterns."""
    if not script or not script.strip():
        return GuardrailResult(allowed=True)

    normalized = normalize_for_guardrail_scan(script)
    violations: List[str] = []
    matched_patterns: List[str] = []

    for pattern_str, compiled in zip(ALL_BANNED_PATTERNS, COMPILED_BANNED_PATTERNS):
        match = compiled.search(normalized)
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
