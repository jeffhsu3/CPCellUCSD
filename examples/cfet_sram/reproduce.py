"""Solve and export the CFET 6T bitcell (and its dummy variant) with CPCell.

DRC, LVS and array verification live in the chipforge_cfet project:
``cfet-sram-compiler --bitcells <output>/<flavor>/cpcell.gds --verify``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from cpcell.gds.gds_CFET_SH import CFETLayout, SHEET_BAND, VT_FLAVORS
from cpcell.gds.result import parse_boundary_ports, parse_result
from cpcell.utility.config import generate_config

CIRCUIT = "SRAM6T_CFET"
FOOTPRINT_NM = (210, 120)
FLAVOR = re.compile(
    rf"n({'|'.join(map(str, SHEET_BAND))})p({'|'.join(map(str, SHEET_BAND))})_({'|'.join(VT_FLAVORS)})"
)


def cell_name(flavor, dummy=False):
    """The names chipforge_cfet.cells.sram_6t gives its hand-drawn cells."""
    return f"cfet_sram_6t_{'dummy_' if dummy else ''}{flavor}"


def solve(output, timeout=60, free_placement=False):
    generate_config(4, "FinFET", "SH", [CIRCUIT], output, layout_profile="cfet_sram")
    config_file = output / f"config/{CIRCUIT}.json"
    settings = json.loads(config_file.read_text())
    overlay = json.loads((EXAMPLE / "constraints.json").read_text())
    if free_placement:
        del overlay["placement_constraints"]
    settings.update(overlay)
    settings["max_time"] = {"value": True, "time": timeout}
    config_file.write_text(json.dumps(settings, indent=2) + "\n")
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH"))))
    env.setdefault("MPLCONFIGDIR", str(output / "mpl"))
    with (output / "solve.log").open("w") as log:
        run = subprocess.run(
            [
                sys.executable,
                "-m",
                "cpcell",
                "--layer",
                str(EXAMPLE / "reference.layer"),
                "--netlist",
                str(EXAMPLE / "reference.cdl"),
                "--cell_names",
                CIRCUIT,
                "--cell_config",
                str(config_file),
                "--output_dir",
                str(output),
                "--flag_log_constraints",
                "False",
            ],
            cwd=ROOT,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            timeout=timeout + 60,
        )
    result = output / f"result/{CIRCUIT}.res"
    if run.returncode or not result.exists():
        raise RuntimeError(f"CPCell failed; see {output / 'solve.log'}")
    tech, pmos, nmos, routes = parse_result(result)
    if (tech.col * tech.cp_pitch, len(pmos), len(nmos)) != (FOOTPRINT_NM[0], 2, 4):
        raise RuntimeError("The solve did not reach the 5-CPP footprint with 4 NMOS over 2 PMOS")
    if any(max(r.metal_0, r.metal_1) > 2 for r in routes):
        raise RuntimeError("Unexpected routing above M1")
    return result


def export(result, directory, flavor):
    """Write the bitcell and its dummy (wordline tied to VSS) into one library."""
    match = FLAVOR.fullmatch(flavor)
    if not match:
        raise ValueError(f"Flavor {flavor!r} is not n<13|31>p<13|31>_<vt>")
    top, bottom, vt = int(match[1]), int(match[2]), match[3]
    directory.mkdir(parents=True, exist_ok=True)
    gds = directory / "cpcell.gds"
    gds.unlink(missing_ok=True)  # a fresh library per run
    netlists = []
    for dummy in (False, True):
        layout = CFETLayout(
            result,
            cell_name(flavor, dummy),
            gds,
            top_sheet=top,
            bottom_sheet=bottom,
            vt=vt,
            ties={"WL": "VSS"} if dummy else None,
        )
        netlists.append(layout.schematic())
    (directory / "cpcell.cdl").write_text(
        "* CFET 6T bitcells placed and routed by CPCell (examples/cfet_sram)\n" + "".join(netlists)
    )
    return gds


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "build/cfet_sram")
    parser.add_argument(
        "--flavors",
        nargs="+",
        default=["n31p31_lvt", "n13p13_lvt"],
        help="n<top sheet>p<bottom sheet>_<vt>, e.g. n31p13_svt",
    )
    parser.add_argument(
        "--free-placement",
        action="store_true",
        help="drop the fixed transistor placement and let the solver place the six devices",
    )
    parser.add_argument("--timeout", type=int, default=60, help="solver time limit in seconds")
    args = parser.parse_args(argv)
    output = args.output_dir.resolve()
    output.mkdir(parents=True, exist_ok=True)
    report = {"status": "running", "verification_status": "not_run", "cells": {}}
    try:
        print("Placing and routing the CFET 6T with CPCell...", flush=True)
        result = solve(output, args.timeout, args.free_placement)
        report["footprint_nm"] = list(FOOTPRINT_NM)
        report["result"] = str(result)
        report["free_placement"] = args.free_placement
        report["boundary_ports"] = parse_boundary_ports(result)
        report["input_sha256"] = {
            path.name: hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (
                EXAMPLE / "reference.cdl",
                EXAMPLE / "reference.layer",
                output / f"config/{CIRCUIT}.json",
            )
        }
        for flavor in dict.fromkeys(args.flavors):
            gds = export(result, output / flavor, flavor)
            report["cells"][flavor] = {
                "gds": str(gds),
                "cdl": str(gds.with_suffix(".cdl")),
                "bitcell": cell_name(flavor),
                "dummy": cell_name(flavor, dummy=True),
            }
        report["status"] = "passed"
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = str(exc)
        raise
    finally:
        (output / "report.json").write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(f"Results: {output / 'report.json'}", flush=True)


if __name__ == "__main__":
    main()
