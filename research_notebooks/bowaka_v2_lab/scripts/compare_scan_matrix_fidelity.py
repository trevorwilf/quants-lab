"""Compare every matrix cell without modifying either store."""
import argparse
import json
from pathlib import Path

from bowaka_v2_lab.scanner.matrix_fidelity import compare_matrix_stores


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--reference", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    report = compare_matrix_stores(args.reference, args.candidate)
    with args.out.open("x", encoding="utf-8") as handle:
        json.dump(report, handle, indent=2)
    print(json.dumps({k: v for k, v in report.items() if k != "issues"}))
    return 0 if report["status"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
