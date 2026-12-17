#!/usr/bin/env python3
"""Print one security scanner's exact pin from the pyproject.toml security extra.

The Security and Release evidence workflows install their scanners through
this script, so the ``security`` extra is the only place a scanner version is
written down and a Dependabot bump of it reaches CI in the same pull request.
"""

from __future__ import annotations

import argparse
import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PYPROJECT = ROOT / "pyproject.toml"
_EXACT_PIN = re.compile(r"([A-Za-z0-9][A-Za-z0-9._-]*)==([0-9][A-Za-z0-9.+!-]*)")


class PinError(ValueError):
    """The security extra does not hold exactly one exact pin for a tool."""


def _normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def security_pins(pyproject: Path = DEFAULT_PYPROJECT) -> dict[str, str]:
    """Map each normalized scanner name in the security extra to its exact pin."""
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    try:
        extra = data["project"]["optional-dependencies"]["security"]
    except (KeyError, TypeError) as exc:
        raise PinError("pyproject.toml has no security extra") from exc
    if not isinstance(extra, list):
        raise PinError("the security extra is not a list")
    pins: dict[str, str] = {}
    for requirement in extra:
        match = _EXACT_PIN.fullmatch(str(requirement))
        if match is None:
            raise PinError(f"security extra entry is not an exact pin: {requirement!r}")
        name = _normalize(match.group(1))
        if name in pins:
            raise PinError(f"security extra pins {name} more than once")
        pins[name] = str(requirement)
    return pins


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Print one scanner's exact pin from the pyproject.toml security extra."
    )
    parser.add_argument("tool", help="scanner name, for example bandit")
    parser.add_argument(
        "--pyproject",
        type=Path,
        default=DEFAULT_PYPROJECT,
        help="project file to read (default: the repository pyproject.toml)",
    )
    args = parser.parse_args(argv)
    try:
        pins = security_pins(args.pyproject)
    except (OSError, tomllib.TOMLDecodeError, PinError) as exc:
        print(f"security tool pin failed: {exc}", file=sys.stderr)
        return 2
    pin = pins.get(_normalize(args.tool))
    if pin is None:
        print(
            f"security tool pin failed: {args.tool} is not in the security extra", file=sys.stderr
        )
        return 2
    print(pin)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
