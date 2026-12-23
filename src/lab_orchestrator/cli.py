"""Command-line interface for lab-orchestrator."""

from __future__ import annotations

import argparse
import importlib.resources
import shutil
import sys
from pathlib import Path
from typing import List, Optional

from . import __version__
from . import core


def _copy_asset(asset_name: str, dest: Path, force: bool = False) -> Path:
    if dest.exists() and not force:
        raise FileExistsError(
            f"Refusing to overwrite existing file '{dest}'. Pass --force to overwrite."
        )
    dest.parent.mkdir(parents=True, exist_ok=True)
    src = importlib.resources.files("lab_orchestrator").joinpath("assets", asset_name)
    with importlib.resources.as_file(src) as src_path:
        shutil.copyfile(src_path, dest)
    return dest


def _cmd_init_skill(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="lab-orchestrator init-skill",
        description="Export the bundled Claude Science SKILL.md template.",
    )
    parser.add_argument(
        "--out",
        default="./lab-orchestrator-skill",
        help="Target directory where SKILL.md will be written (default: ./lab-orchestrator-skill).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite SKILL.md if it already exists at the destination.",
    )
    args = parser.parse_args(argv)
    try:
        out_file = _copy_asset("SKILL.md", Path(args.out).expanduser().resolve() / "SKILL.md", force=args.force)
    except FileExistsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote Claude Science skill template: {out_file}")
    return 0


def _cmd_init_example(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="lab-orchestrator init-example",
        description="Export a portable 4-tier example campaign JSON spec.",
    )
    parser.add_argument(
        "--out",
        default="./example_campaign.json",
        help="Target file path (default: ./example_campaign.json).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite the destination file if it already exists.",
    )
    args = parser.parse_args(argv)
    try:
        out_file = _copy_asset("example_campaign.json", Path(args.out).expanduser().resolve(), force=args.force)
    except FileExistsError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    print(f"Wrote example campaign spec: {out_file}")
    return 0


def _print_help() -> None:
    core.build_parser().print_help()
    print("\nPackage helpers:")
    print("  init-skill    Export bundled Claude Science SKILL.md template (--out DIR)")
    print("  init-example  Export portable 4-tier example_campaign.json (--out FILE)")
    print("  --version     Print lab-orchestrator version")


def main(argv: Optional[List[str]] = None) -> int:
    core._configure_stdio_utf8()
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] in ("-V", "--version"):
        print(f"lab-orchestrator {__version__}")
        return 0
    if args and args[0] == "init-skill":
        return _cmd_init_skill(args[1:])
    if args and args[0] == "init-example":
        return _cmd_init_example(args[1:])
    if args and args[0] in ("-h", "--help"):
        _print_help()
        return 0
    if not args:
        _print_help()
        return 2
    return core.main(args)


if __name__ == "__main__":
    sys.exit(main())
