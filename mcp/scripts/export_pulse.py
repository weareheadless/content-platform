#!/usr/bin/env python3
"""Export public Pulse JSON locally. No publishing, network or catalog writes."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mcp_server.pulse import DEFAULT_DB, build_pulse, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--as-of")
    parser.add_argument("--days", type=int, default=7)
    parser.add_argument("--freshness-days", type=int, default=90)
    parser.add_argument("--min-observations", type=int, default=3)
    args = parser.parse_args()
    payload = build_pulse(args.db, as_of=args.as_of, days=args.days,
                          freshness_days=args.freshness_days, min_observations=args.min_observations)
    write_json(payload, args.output)
    print(f"Pulse export: {args.output}; {len(payload['metrics'])} metric groups")


if __name__ == "__main__":
    main()
