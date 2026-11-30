"""Attribute a build/test failure to the environment or to the candidate.

The single rule that prevents the mistakes this project made: a failure is only
a *model* failure when the evidence points at lines the candidate actually
touched. Everything that looks like network, dependency, toolchain, isolation
or quota trouble is an environment failure and must not enter the model's
denominator.

`classify()` returns (category, evidence) where category is one of:
    ENV_NETWORK, ENV_DEPENDENCY, ENV_TOOLCHAIN, ENV_ISOLATION, ENV_QUOTA,
    ENV_TIMEOUT, ENV_DEVICE, MODEL_COMPILE, MODEL_TEST, UNKNOWN
"""
from __future__ import annotations

import re
from dataclasses import dataclass

ENV_CATEGORIES = {
    "ENV_NETWORK", "ENV_DEPENDENCY", "ENV_TOOLCHAIN", "ENV_ISOLATION",
    "ENV_QUOTA", "ENV_TIMEOUT", "ENV_DEVICE",
}

# (category, compiled regex, human hint). Order matters: the first hit wins.
#
# MODEL_COMPILE is deliberately checked BEFORE ENV_DEPENDENCY. Build tools emit
# dependency noise on the way to a real compiler error: Elixir prints
# "Could not fetch record ... (using cache instead)" then continues and fails at
# "== Compilation error in file lib/foo.ex ==". Matching the dependency text
# first relabelled genuine candidate compile errors as ENV_DEPENDENCY, which
# would have moved real model failures out of the denominator.
SIGNATURES: list[tuple[str, re.Pattern, str]] = [
    ("ENV_NETWORK", re.compile(
        r"Could not GET|Could not HEAD|Connection refused|Connection reset|"
        r"GnuTLS recv error|SSL_ERROR|TLS handshake|"
        r"Temporary failure in name resolution|UnknownHost|"
        r"dial tcp .*i/o timeout|upstream connect error|"
        r"Failed to connect to .* port 443|Read timed out", re.I),
     "network unreachable during build/test"),
    ("ENV_TOOLCHAIN", re.compile(
        r"Unsupported class file major version|requires (Java|JDK) \d+|"
        r"Gradle .* requires|incompatible version of Kotlin|"
        r"Language version .* is no longer supported|"
        r"was compiled with an incompatible version|"
        r"version mismatch|jdks? .* not found|"
        r"\bR: not found|command not found", re.I),
     "toolchain version mismatch"),
    ("ENV_ISOLATION", re.compile(
        r"detected dubious ownership|not a git repository|"
        r"Too many open files|epoll_create|"
        r"Permission denied|Operation not permitted|"
        r"Read-only file system|no such device", re.I),
     "sandbox/isolation prevented execution"),
    ("ENV_QUOTA", re.compile(
        r"No space left on device|OutOfMemoryError|GC overhead limit|"
        r"Cannot allocate memory|Killed$", re.I | re.M),
     "resource exhaustion"),
    ("ENV_TIMEOUT", re.compile(r"^\s*timeout( after)?\b|Command timed out", re.I | re.M),
     "the stage exceeded its budget"),
    ("ENV_DEVICE", re.compile(
        r"DEVICE_REQUIRED|no devices|hdc.*not found|emulator.*not running|"
        r"GetCurrentTopAbility failed", re.I),
     "case needs a device/emulator"),
    # Concrete compiler/runtime verdicts about the code under test outrank any
    # dependency chatter that preceded them.
    ("MODEL_COMPILE", re.compile(
        r'^\s*e: .*(Unresolved reference|Type mismatch|Type inference failed|'
        r'Expecting|Conflicting declarations|duplicate|not enough information)|'
        r'^\s*error: .*(cannot find symbol|incompatible types|; expected|'
        r'no suitable method|does not override)|'
        r'==\s*Compilation error in file|'
        r'\*\*\s*\(CompileError\)|'
        r'CompileError|SyntaxError', re.I | re.M),
     "candidate source does not compile"),
    ("ENV_DEPENDENCY", re.compile(
        r"there is no package called|ERROR: dependencies .+ are not available|"
        r"Could not resolve all (files|dependencies)|"
        r"Plugin \[?id: .*\]? was not found|could not be resolved|"
        r"Failed to fetch|no matching distribution|"
        r"Package .* not found|cannot find crate|"
        r"cannot load such file|Can't locate .* in @INC", re.I),
     "dependency could not be resolved offline"),
]

# Lines that carry a source location, e.g.
#   e: file:///…/BaselineFormat.kt:1:13 Unresolved reference 'X'
#   src/Foo.java:42: error: cannot find symbol
LOCATION = re.compile(r"(?P<path>[^\s:'\"]+\.(?:kt|java|scala|swift|ex|exs|eex|"
                      r"rb|pl|pm|xs|lua|jl|r|dart|ets|ts)):(?P<line>\d+)")


@dataclass
class Attribution:
    category: str
    evidence: str
    located_failures: list[tuple[str, int]]
    on_candidate_lines: bool

    @property
    def is_environment(self) -> bool:
        return self.category in ENV_CATEGORIES

    @property
    def counts_against_model(self) -> bool:
        if self.is_environment:
            return False
        return self.category in ("MODEL_COMPILE", "MODEL_TEST")


def classify(log_text: str,
             candidate_lines: dict[str, set[int]] | None = None,
             *,
             exit_code: int | None = None) -> Attribution:
    """Classify one stage log.

    `candidate_lines` maps a file basename to the set of line numbers the
    candidate patch produced. When supplied, a MODEL_* attribution additionally
    requires at least one located failure to fall on those lines.
    """
    text = log_text or ""
    located = [(m.group("path").split("/")[-1], int(m.group("line")))
               for m in LOCATION.finditer(text)]

    for category, pattern, hint in SIGNATURES:
        m = pattern.search(text)
        if not m:
            continue
        on_candidate = False
        if category.startswith("MODEL") and candidate_lines:
            for name, line in located:
                if line in candidate_lines.get(name, set()):
                    on_candidate = True
                    break
            if not on_candidate and located:
                # The compiler complained, but not about anything the candidate
                # wrote: that is not the model's fault.
                return Attribution("UNKNOWN", 
                                   f"{hint}: failures not on candidate lines",
                                   located, False)
            if not located:
                on_candidate = True  # no locations at all: keep the signature
        return Attribution(category, f"{hint}: {m.group(0)[:120]}",
                           located, on_candidate)

    if exit_code in (124, None) and not text.strip():
        return Attribution("ENV_TIMEOUT", "no output and no exit status",
                           located, False)
    if exit_code == 127:
        return Attribution("ENV_TOOLCHAIN", "exit 127 (command not found)",
                           located, False)
    return Attribution("UNKNOWN", "no signature matched", located, False)
