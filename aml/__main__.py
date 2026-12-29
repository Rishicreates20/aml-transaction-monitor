"""Command line: python -m aml run [--profile US|IN]"""

import argparse
import logging
from pathlib import Path

from aml.config import load_config
from aml.db import connect
from aml.evaluate import evaluate, to_markdown
from aml.generate_data import generate
from aml.load import apply_rules, load
from aml.report import write_reports

STEPS = ["generate", "load", "rules", "report", "evaluate"]


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m aml", description="AML transaction monitor")
    parser.add_argument("step", choices=["run", *STEPS], help="'run' does every step in order")
    parser.add_argument("--profile", default="US", choices=["US", "IN"])
    parser.add_argument("--data-dir", type=Path, help="default: data/<profile>")
    parser.add_argument("--out-dir", type=Path, help="default: output/<profile>")
    parser.add_argument("--seed", type=int, help="override data.seed from config.yaml")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    cfg = load_config(args.profile)
    if args.seed is not None:
        cfg["data"]["seed"] = args.seed
    data_dir = args.data_dir or Path("data") / args.profile
    out_dir = args.out_dir or Path("output") / args.profile
    steps = STEPS if args.step == "run" else [args.step]

    if "generate" in steps:
        print("Generated:", generate(cfg, data_dir))
    if steps == ["generate"]:
        return
    with connect() as conn:  # commits on success, rolls back on error
        if "load" in steps:
            print("Staged:", load(conn, cfg, data_dir))
            conn.commit()
        if "rules" in steps:
            print("Alerts:", apply_rules(conn))
            conn.commit()
        if "report" in steps:
            print("Reported:", write_reports(conn, cfg, out_dir), "in", out_dir)
        if "evaluate" in steps:
            rules, checks = evaluate(conn, data_dir)
            text = f"{to_markdown(rules)}\n\n{to_markdown(checks)}\n"
            out_dir.mkdir(parents=True, exist_ok=True)
            (out_dir / "evaluation.md").write_text(text, encoding="utf-8")
            print("\n" + text)


if __name__ == "__main__":
    main()
