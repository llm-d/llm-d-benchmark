"""CLI definition for the ``calibrate`` subcommand."""

import argparse
import shutil
import sys
import tempfile
from pathlib import Path

from llmdbenchmark.interface.commands import Command


def _rates(value: str) -> list[float]:
    try:
        rates = [float(x) for x in value.split(",") if x.strip()]
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"not a list of rates: {value!r}") from e
    if not rates or min(rates) <= 0:
        raise argparse.ArgumentTypeError(f"rates must be positive: {value!r}")
    return rates


def add_subcommands(
    parser: argparse._SubParsersAction, parents: list[argparse.ArgumentParser] = None
):
    """Register ``calibrate`` and its ``serving-capacity`` calibration."""
    calibrate_parser = parser.add_parser(
        Command.CALIBRATE.value,
        parents=parents or [],
        description="Measure the per-replica values autoscaling guides are sized "
        "with, and write them to a calibration-report.yaml in the workspace.",
        help="Measure autoscaling inputs (serving capacity R) against a stood-up stack.",
    )
    sub = calibrate_parser.add_subparsers(
        dest="calibration", required=True, title="Calibrations"
    )
    sc = sub.add_parser(
        "serving-capacity",
        help="R, the SLO-bounded req/s one replica serves (docs/serving-capacity.md).",
    )
    sc.add_argument("-p", "--namespace", required=True, help="Namespace of the stack.")
    sc.add_argument(
        "--rates",
        type=_rates,
        default=[0.25, 0.5, 1, 1.5, 2, 3],
        help="Ladder rates in req/s that bracket the knee (default 0.25,0.5,1,1.5,2,3).",
    )
    sc.add_argument(
        "--stage-seconds",
        type=int,
        default=120,
        help="Seconds per ladder or bisection stage (default 120).",
    )
    sc.add_argument(
        "--ttft-target",
        type=float,
        default=2.0,
        help="p90 TTFT target in seconds (default 2).",
    )
    sc.add_argument(
        "--replicas",
        type=int,
        default=1,
        help="Ready replicas the pool is held at (default 1).",
    )
    sc.add_argument(
        "--bisect-steps",
        type=int,
        default=3,
        help="Bisection steps between the last passing and the first missing rate (default 3, 0 skips).",
    )
    sc.add_argument(
        "--hold-seconds",
        type=int,
        default=0,
        help="Confirmation hold at the chosen rate; a miss falls back to the next lower passing rate (default 0, skipped).",
    )
    sc.add_argument(
        "--drain-timeout",
        type=int,
        default=600,
        help="Seconds to wait for the pool to drain before each run (default 600).",
    )
    sc.add_argument(
        "-w",
        "--workload",
        default=None,
        help="Workload profile (default: the guide's own).",
    )
    sc.add_argument(
        "-o",
        "--overrides",
        default=None,
        help="Extra workload overrides k=v,... after the load stages.",
    )


def execute(args: argparse.Namespace, logger) -> int:
    """Run the calibration; return its exit code."""
    from llmdbenchmark.run import calibrate

    llmdbench = shutil.which("llmdbenchmark") or sys.argv[0]
    workspace = Path(
        getattr(args, "workspace", None) or tempfile.mkdtemp(prefix="calibrate-")
    )
    workspace.mkdir(parents=True, exist_ok=True)
    logger.info(f"calibrate {args.calibration}: workspace {workspace}")
    pool = calibrate.Pool(
        llmdbench,
        args.specification_file,
        args.namespace,
        workspace,
        workload=args.workload,
        overrides=args.overrides,
    )
    return calibrate.serving_capacity(
        pool,
        args.rates,
        args.replicas,
        args.ttft_target,
        args.stage_seconds,
        bisect_steps=args.bisect_steps,
        hold_seconds=args.hold_seconds,
        drain_timeout_s=args.drain_timeout,
    )
