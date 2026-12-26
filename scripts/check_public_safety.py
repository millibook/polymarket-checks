#!/usr/bin/env python3
"""Public release safety scanner for polymarket-checks (zero external dependencies).

Scans every repository file (including this script) for secrets, IPv4 addresses,
local filesystem paths, personal email domains, 20-byte 0x wallet literals,
symlinks escaping the repository, and opaque SHA-256 digests of restricted terms.
Never prints matched literal text to stdout or stderr.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
}

FORBIDDEN_TRACKED_PATTERNS = (
    re.compile(r"(^|/)\.env(\.|$)"),
    re.compile(r"\.(whl|tar\.gz|pem|key|p12|sqlite|db)$"),
    re.compile(r"^dist/"),
    re.compile(r"^build/"),
)

# Line-level detectors; matched substrings are never echoed in failure messages.
SECRET_AND_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("github_pat", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{40,}\b")),
    ("hf_token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("pypi_token", re.compile(r"\bpypi-[A-Za-z0-9_-]{20,}\b")),
    ("api_secret_token", re.compile(r"\bsk-(?:live|proj|ant)-[A-Za-z0-9_\-]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}\b")),
    ("local_user_path_unix", re.compile(r"/(?:Users|home|root|private|var/lib|opt)/[A-Za-z0-9._\-]+/")),
    ("local_user_path_win", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._\-]+")),
    ("file_uri", re.compile("fi" + "le://")),
    ("personal_email", re.compile(r"[A-Za-z0-9._%+\-]+@(?:gmail|qq|163|126|outlook|hotmail)\.com\b", re.IGNORECASE)),
)

IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
# Matches 20-byte addresses (40 hex chars) with either 0x or 0X prefix, excluding 32-byte condition_ids.
WALLET_ADDR_RE = re.compile(r"(?<![A-Fa-f0-9])0[xX][A-Fa-f0-9]{40}(?![A-Fa-f0-9])")
TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._\-]{4,}")

# Truncated salted SHA-256 digests (`pmc-safety-v1:<lowercase-token>`) so zero restricted
# identifiers ever appear in plaintext inside this public scanner.
BLOCKED_TOKEN_DIGESTS: frozenset[str] = frozenset({
    "00a5f95ed88b01c4",
    "0538d570fa59a545",
    "1013348101911aa3",
    "1a8dd19c16b3a054",
    "2175066db2a05081",
    "267c46005d73f102",
    "5114713b230c8fd3",
    "6e1a29f853acd39d",
    "7d3d2ca3dded928c",
    "7f5829afcecfbb55",
    "83a7f0aeae3a69eb",
    "9604d55bb88e33ed",
    "9ae248ff51afafd5",
    "a0d4e4821cf94209",
    "bb344dcd2a6ac937",
    "ca9be2a8ba362f7e",
    "cd22cde0823bb816",
    "cfda18ca13bd2f6f",
})

# Only documentation example addresses in RFC 5737 / loopback are harmless if needed; default none.
ALLOWED_IPV4: frozenset[str] = frozenset()
MAX_FILE_BYTES = 1_048_576  # 1 MiB


def _token_digest(token: str) -> str:
    return hashlib.sha256(f"pmc-safety-v1:{token.lower()}".encode("utf-8")).hexdigest()[:16]


def scan_text(text: str, rel: str = "<memory>") -> list[str]:
    """Scan UTF-8 text and return category-only error messages without leaking matched literals."""
    errors: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for label, pattern in SECRET_AND_PATH_PATTERNS:
            if pattern.search(line):
                errors.append(f"{rel}:{line_no}: matched forbidden pattern [{label}]")

        for match in IPV4_RE.finditer(line):
            candidate = match.group(0)
            if candidate in ALLOWED_IPV4:
                continue
            try:
                ipaddress.IPv4Address(candidate)
            except ipaddress.AddressValueError:
                continue
            errors.append(f"{rel}:{line_no}: matched forbidden pattern [ipv4_literal]")

        if WALLET_ADDR_RE.search(line):
            errors.append(f"{rel}:{line_no}: matched forbidden pattern [wallet_addr_20b]")

        for match in TOKEN_RE.finditer(line):
            tok = match.group(0).strip("._-")
            if not tok:
                continue
            if _token_digest(tok) in BLOCKED_TOKEN_DIGESTS:
                errors.append(f"{rel}:{line_no}: matched forbidden pattern [restricted_identifier]")
                break
            # Also check dot/slash-separated sub-segments (e.g. subdomains).
            for part in tok.split("."):
                if len(part) >= 5 and _token_digest(part) in BLOCKED_TOKEN_DIGESTS:
                    errors.append(f"{rel}:{line_no}: matched forbidden pattern [restricted_identifier]")
                    break
    return errors


def iter_repo_files(root: Path) -> list[Path]:
    root_resolved = root.resolve()
    files: list[Path] = []
    for path in sorted(root.rglob("*")):
        rel_parts = path.relative_to(root).parts
        if any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel_parts):
            continue
        if path.is_symlink():
            target = path.resolve()
            if not target.is_relative_to(root_resolved):
                raise RuntimeError(f"Symlink escapes repo root: {path.relative_to(root).as_posix()}")
            continue
        if path.is_file():
            files.append(path)
    return files


def check_git_tracked(root: Path) -> list[str]:
    errors: list[str] = []
    git_dir = root / ".git"
    if not git_dir.exists():
        return errors
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-files"],
        check=True,
        capture_output=True,
        text=True,
    )
    for rel in proc.stdout.splitlines():
        for pat in FORBIDDEN_TRACKED_PATTERNS:
            if pat.search(rel):
                errors.append(f"{rel}: forbidden tracked artifact in git index")
    return errors


def main() -> int:
    errors: list[str] = []
    errors.extend(check_git_tracked(REPO_ROOT))
    files = iter_repo_files(REPO_ROOT)
    total_bytes = 0

    for path in files:
        rel = path.relative_to(REPO_ROOT).as_posix()
        size = path.stat().st_size
        total_bytes += size
        if size > MAX_FILE_BYTES:
            errors.append(f"{rel}: file exceeds 1 MiB limit ({size} bytes)")
            continue
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"{rel}: unexpected non-UTF-8 binary file in repository")
            continue
        errors.extend(scan_text(text, rel))

    if errors:
        print("Public safety check FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"Public safety passed · {len(files)} files · {total_bytes:,} bytes (self-scanned)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
