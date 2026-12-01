"""Route and export the CFET thin 6T bitcell with CPCell.

DRC, LVS and array verification live in the chipforge_cfet project:
``cfet-sram-compiler --architecture thin --bitcells <cell>/cpcell.gds --verify``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from cpcell.gds.gds_CFET_thin import export_thin
from cpcell.tech.cfet_thin import (
    SHEETS,
    SUPPLIES,
    VT_FLAVORS,
    CfetThinProblem,
    design_from_circuit,
)
from cpcell.utility import config
from cpcell.utility.util import read_cdl_file

FLAVOR = re.compile(
    rf"n({'|'.join(map(str, SHEETS))})p({'|'.join(map(str, SHEETS))})_({'|'.join(VT_FLAVORS)})"
)


def load_design(flavor="n31p31_lvt", supply="frontside", netlist=None, name=None):
    """The design of ``reference.cdl`` (or ``netlist``, with the same device
    names) under ``constraints.json``: flavor ``n<top>p<bottom>_<vt>``, 13 or
    31 nm sheets per tier.  ``name`` replaces the bitcell's name."""
    match = FLAVOR.fullmatch(flavor)
    if not match:
        raise ValueError(f"Unknown flavor: {flavor}")
    # The CDL reader uses these globals; explicit supply names also allow this
    # example to run outside the repository working directory.
    config.PWR_NET_NAMES = ["VDD"]
    config.GND_NET_NAMES = ["VSS"]
    circuit = read_cdl_file(netlist or EXAMPLE / "reference.cdl")[0]
    settings = json.loads((EXAMPLE / "constraints.json").read_text())
    top, bottom, vt = match.groups()
    return design_from_circuit(
        circuit, settings, int(top), int(bottom), vt, supply, name
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "build/cfet_thin")
    parser.add_argument(
        "--flavors",
        nargs="+",
        default=["n31p31_lvt", "n13p13_lvt"],
        help="n<top>p<bottom>_<vt>, sheets 13 or 31 nm",
    )
    parser.add_argument(
        "--supplies",
        nargs="+",
        choices=SUPPLIES,
        default=["frontside"],
        help="VDD on M1 up the shared edge columns, or on a backside rail "
        "through the cell (taller)",
    )
    parser.add_argument("--timeout", type=float, default=30)
    args = parser.parse_args(argv)
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    for flavor in args.flavors:
        if not FLAVOR.fullmatch(flavor):
            parser.error(f"unknown flavor {flavor}")
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "status": "running",
        "verification_status": "not_run",
        "spice_status": "not_run",
        "profile": "cfet_thin",
        "cells": {},
        "input_sha256": {
            name: hashlib.sha256((EXAMPLE / name).read_bytes()).hexdigest()
            for name in ("reference.cdl", "constraints.json")
        },
    }
    try:
        for supply in dict.fromkeys(args.supplies):
            for flavor in dict.fromkeys(args.flavors):
                problem = CfetThinProblem(load_design(flavor, supply))
                print(
                    f"{problem.name}: routing the fixed two-band placement...",
                    flush=True,
                )
                solution = problem.solve(args.timeout)
                directory = output / problem.name
                directory.mkdir(exist_ok=True)
                (directory / "solution.json").write_text(
                    json.dumps(solution, indent=2) + "\n"
                )
                (directory / "cpcell.cdl").write_text(problem.schematic())
                export_thin(solution, directory / "cpcell.gds")
                report["cells"][problem.name] = {
                    "flavor": flavor,
                    "supply": supply,
                    "footprint_nm": [problem.width, problem.height],
                    "gds": str(directory / "cpcell.gds"),
                    "solver": {
                        key: solution[key]
                        for key in ("status", "objective", "wall_time")
                    },
                }
                print(
                    f"{problem.name}: {solution['status']}, "
                    f"{problem.width} x {problem.height} nm",
                    flush=True,
                )
        report["status"] = "passed"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        raise
    finally:
        (output / "report.json").write_text(
            json.dumps(report, indent=2, allow_nan=False) + "\n"
        )
    print(f"Results: {output / 'report.json'}", flush=True)


if __name__ == "__main__":
    main()
