"""Export a validated CPCell two-band solution as a CFET thin bitcell.

Layer numbers follow ``chipforge_cfet.tech``; that project's DRC and
transistor LVS decks are the signoff for this output, not this module.
"""

import argparse
import json
from pathlib import Path

import klayout.db as db

from cpcell.gds.gds_CFET_SH import LAYERS
from cpcell.tech.cfet_thin import FORMAT, CfetThinProblem

PIN = 251


def export_thin(solution, filename):
    """Write the cell of ``solution`` to ``filename``; return its layout.

    The solution is rebuilt and checked first: nothing is written unless
    every net is connected through one contact per conductor and no two nets'
    shapes conflict.
    """
    if solution.get("format") != FORMAT:
        raise ValueError("Expected a CPCell CFET two-band routing solution")
    problem = CfetThinProblem(solution["design"])
    if (solution["width_nm"], solution["height_nm"]) != (problem.width, problem.height):
        raise ValueError("Solution dimensions disagree with its device bands")
    problem.router.validate(solution["routes"])
    layout = db.Layout()
    layout.dbu = 0.0005
    cell = layout.create_cell(problem.name)
    boundary = db.Region(db.Box(0, 0, 2 * problem.width, 2 * problem.height))

    def shapes(layer, datatype=0):
        return cell.shapes(layout.layer(LAYERS[layer], datatype))

    def pin(layer, net, metal):
        metal = (metal & boundary).merged()
        shapes(layer, PIN).insert(metal)
        shapes(layer, PIN).insert(db.Text(net, db.Trans(metal.bbox().center())))

    for shape in problem.frame:
        datatype = 250 if shape.layer == "BOUNDARY" else 0
        shapes(shape.layer, datatype).insert(db.Box(*shape.box))
    for y, net in problem.rails:
        rail = db.Box(0, int(2 * y - 32), 2 * problem.width, int(2 * y + 32))
        shapes("BPR", PIN).insert(rail)
        shapes("BPR", PIN).insert(db.Text(net, db.Trans(rail.center())))
    for net, shape in problem.supply_pins:
        pin(shape.layer, net, db.Region(db.Box(*shape.box)))
    pin_metals = {}
    for route in solution["routes"]:
        for shape in problem.edges[route["edge"]].shapes:
            rectangle = db.Box(*shape.box)
            shapes(shape.layer).insert(rectangle)
            if any(
                p["net"] == route["net"] and p["layer"] == shape.layer
                for p in problem.port_records
            ):
                pin_metals.setdefault((route["net"], shape.layer), db.Region()).insert(
                    rectangle
                )
    for (net, layer), metal in pin_metals.items():
        pin(layer, net, metal)
    for index in layout.layer_indexes():
        if layout.get_info(index).datatype == 0:
            drawn = cell.shapes(index)
            merged = db.Region(drawn).merged()
            drawn.clear()
            drawn.insert(merged)
    path = Path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    layout.write(str(path))
    return layout


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result-file", type=Path, required=True)
    parser.add_argument("--gds-file", type=Path, required=True)
    args = parser.parse_args()
    export_thin(json.loads(args.result_file.read_text()), args.gds_file)


if __name__ == "__main__":
    main()
