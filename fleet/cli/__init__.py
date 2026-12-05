"""Owns the fleet command and its verbs."""

from argparse import ArgumentParser
from pathlib import Path


def main(argv=None):
    version_file = Path(__file__).resolve().parents[2] / "VERSION"
    version = f"fleet {version_file.read_text(encoding='utf-8').strip()}"

    parser = ArgumentParser(prog="fleet")
    parser.add_argument("--version", action="version", version=version)
    verbs = parser.add_subparsers(dest="verb", required=True)
    verbs.add_parser("status", help="print the framework version")
    parser.parse_args(argv)
    print(version)
    return 0
