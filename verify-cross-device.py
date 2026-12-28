#!/usr/bin/env python3
"""Consolidated cross-device verification workflow.

Safe local checks (default, no Rapture connection):
  python3 verify-cross-device.py --local ADAM
Approved inference checks (run on each laptop only after approval):
  python3 verify-cross-device.py --local ADAM --inference --allow-remote
"""
import argparse
import json
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent
if str(BASE) not in sys.path:
    sys.path.insert(0, str(BASE))

from adam_core import verify as V  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="ADAM/ORACLE cross-device verification workflow")
    parser.add_argument("--local", choices=("ADAM", "ORACLE"), default="ADAM")
    parser.add_argument("--folder", default=None)
    parser.add_argument("--voice-dir", default=None)
    parser.add_argument("--inference", action="store_true", help="Run tiny local inference check")
    parser.add_argument("--allow-remote", action="store_true",
                        help="Approval flag: contact the other laptop's inference endpoint via the existing loopback tunnel")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    if args.allow_remote and not args.inference:
        print("ERROR: --allow-remote requires --inference.", file=sys.stderr)
        return 2
    report = V.full_report(args.local, args.folder, args.voice_dir,
                           allow_remote=args.allow_remote, inference=args.inference)
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"Cross-device verification — {report['assistant']} {report['version']} ({report['mode']})")
        for c in report["checks"]:
            mark = "SKIP" if c.get("skipped") else ("OK" if c["ok"] else "FAIL")
            print(f"  [{mark}] {c['name']}: {c['detail']}")
        print(("PASS" if report["ok"] else "FAIL") + ": " + report["note"])
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
