"""Find and export the shortest CFET thin 6T bitcell with CPCell.

``reproduce.py`` routes a frame it is given.  This solves the frame as well:
for every legal placement of the devices, the cell height, band, rail and cut
positions, contact bars and M0 wiring that minimize the height
(``cpcell.tech.cfet_thin_area``).  DRC, LVS and array verification live in the
chipforge_cfet project:
``cfet-sram-compiler --architecture thin --bitcells <cell>/cpcell.gds --verify``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from cpcell.gds.gds_CFET_thin import export_thin_area
from cpcell.tech.cfet_thin import CfetThinProblem
from cpcell.tech.cfet_thin_area import CfetThinAreaProblem, placements
from examples.cfet_thin.reproduce import FLAVOR, load_design

EDGE_RAILS = {"rail.mid": 0}  # keep the buried rails on the cell edges


def minimize(design, seconds=120, fixed=None):
    """The shortest cell over every placement of ``design``'s devices, and
    what each placement came to: ``(solution, tried)``."""
    best, tried = None, []
    for candidate in placements(design):
        placement = {
            device["name"]: [device["band"], device["slot"], device["flip"]]
            for device in candidate["devices"]
        }
        try:
            problem = CfetThinAreaProblem(candidate)
        except ValueError as error:  # e.g. a gate the model cannot wire
            tried.append({"placement": placement, "status": f"REJECTED: {error}"})
            continue
        result = problem.solve_result(seconds, fixed)
        tried.append(
            {
                "placement": placement,
                "status": result["status"],
                "height_nm": result.get("height_nm"),
                "wall_time": result["wall_time"],
            }
        )
        if "layout" in result and (
            best is None or result["height_nm"] < best["height_nm"]
        ):
            best = result
    return best, tried


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output-dir", type=Path, default=ROOT / "build/cfet_thin_area"
    )
    parser.add_argument(
        "--flavors",
        nargs="+",
        default=["n31p31_lvt", "n13p13_lvt"],
        help="n<top>p<bottom>_<vt>, sheets 13 or 31 nm",
    )
    parser.add_argument(
        "--edge-rails",
        action="store_true",
        help="keep the buried rails on the top and bottom edges",
    )
    parser.add_argument(
        "--timeout", type=float, default=120, help="seconds per placement"
    )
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
        "profile": "cfet_thin_area",
        "rails": "edge" if args.edge_rails else "free",
        "cells": {},
        "input_sha256": {
            name: hashlib.sha256((EXAMPLE / name).read_bytes()).hexdigest()
            for name in ("reference.cdl", "constraints.json")
        },
    }
    try:
        for flavor in dict.fromkeys(args.flavors):
            design = load_design(flavor)
            name = design["name"]
            print(f"{name}: minimizing the height over placements...", flush=True)
            solution, tried = minimize(
                design, args.timeout, EDGE_RAILS if args.edge_rails else None
            )
            if solution is None:
                raise ValueError(f"No thin cell found for {flavor}")
            problem = CfetThinAreaProblem(solution["design"])
            directory = output / name
            directory.mkdir(exist_ok=True)
            (directory / "solution.json").write_text(
                json.dumps(solution, indent=2) + "\n"
            )
            (directory / "cpcell.cdl").write_text(problem.schematic())
            export_thin_area(solution, directory / "cpcell.gds")
            # Every placement must be settled for the height to be the minimum.
            proven = solution["status"] == "OPTIMAL" and all(
                entry["status"] in ("OPTIMAL", "INFEASIBLE") for entry in tried
            )
            report["cells"][name] = {
                "flavor": flavor,
                "footprint_nm": [solution["width_nm"], solution["height_nm"]],
                "proven_minimum": proven,
                "fixed_frame_height_nm": CfetThinProblem(design).height,
                "gds": str(directory / "cpcell.gds"),
                "cell": problem.summary(solution["layout"]),
                "placements": tried,
            }
            print(
                f"{name}: {solution['width_nm']} x {solution['height_nm']} nm, "
                f"{'proven minimal' if proven else 'not proven minimal'} over "
                f"{len(tried)} placements",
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
