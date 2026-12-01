"""Export a validated CPCell two-band solution as a CFET thin bitcell: a
routing of the fixed frame (``cfet_thin``) or a cell whose frame was solved
too (``cfet_thin_area``).

Layer numbers follow ``chipforge_cfet.tech``; that project's DRC and
transistor LVS decks are the signoff for this output, not this module.
"""

import argparse
import json
from pathlib import Path

import klayout.db as db

from cpcell.gds.gds_CFET_SH import LAYERS
from cpcell.tech import cfet_thin_area
from cpcell.tech.cfet_thin import FORMAT, CfetThinProblem
from cpcell.tech.cfet_thin_area import CfetThinAreaProblem

PIN = 251


class _Cell:
    """One cell of a new library, in the exporters' half-nm units."""

    def __init__(self, name, width, height):
        self.layout = db.Layout()
        self.layout.dbu = 0.0005
        self.cell = self.layout.create_cell(name)
        self.boundary = db.Region(db.Box(0, 0, 2 * width, 2 * height))

    def shapes(self, layer, datatype=0):
        return self.cell.shapes(self.layout.layer(LAYERS[layer], datatype))

    def draw(self, shape):
        datatype = 250 if shape.layer == "BOUNDARY" else 0
        self.shapes(shape.layer, datatype).insert(db.Box(*shape.box))

    def pin(self, layer, net, metal, clip=True):
        if clip:
            metal = (metal & self.boundary).merged()
        self.shapes(layer, PIN).insert(metal)
        self.shapes(layer, PIN).insert(db.Text(net, db.Trans(metal.bbox().center())))

    def write(self, filename):
        for index in self.layout.layer_indexes():
            if self.layout.get_info(index).datatype == 0:
                drawn = self.cell.shapes(index)
                merged = db.Region(drawn).merged()
                drawn.clear()
                drawn.insert(merged)
        path = Path(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.layout.write(str(path))
        return self.layout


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
    cell = _Cell(problem.name, problem.width, problem.height)
    for shape in problem.frame:
        cell.draw(shape)
    for y, net in problem.rails:
        rail = db.Box(0, int(2 * y - 32), 2 * problem.width, int(2 * y + 32))
        cell.pin("BPR", net, db.Region(rail), clip=False)
    for net, shape in problem.supply_pins:
        cell.pin(shape.layer, net, db.Region(db.Box(*shape.box)))
    pin_metals = {}
    for route in solution["routes"]:
        for shape in problem.edges[route["edge"]].shapes:
            cell.draw(shape)
            if any(
                p["net"] == route["net"] and p["layer"] == shape.layer
                for p in problem.port_records
            ):
                pin_metals.setdefault((route["net"], shape.layer), db.Region()).insert(
                    db.Box(*shape.box)
                )
    for (net, layer), metal in pin_metals.items():
        cell.pin(layer, net, metal)
    return cell.write(filename)


def draw_thin_area(problem, layout, filename):
    """Write ``layout`` as ``problem`` draws it, unchecked."""
    cell = _Cell(problem.name, problem.width, layout["height"])
    for symbol, shape in problem.drawn(layout):
        cell.draw(shape)
        metal = db.Region(db.Box(*shape.box))
        if shape.layer == "BPR":
            cell.pin("BPR", symbol.net, metal, clip=False)
        elif symbol.kind in ("line", "port"):  # M1 lines, M0 wires across
            cell.pin(shape.layer, symbol.net, metal)
    return cell.write(filename)


def export_thin_area(solution, filename):
    """Write the cell of an area solution to ``filename``; return its layout.

    The model is rebuilt and the layout checked against it first: nothing is
    written unless every connection holds and every rule, at the values the
    solution was solved with (``RULES`` unless it overrides some).
    """
    if solution.get("format") != cfet_thin_area.FORMAT:
        raise ValueError("Expected a CPCell CFET thin-cell area solution")
    problem = CfetThinAreaProblem(
        solution["design"], solution["rules"], solution["max_height_nm"]
    )
    layout = solution["layout"]
    if not problem.check(layout):
        raise ValueError("Layout breaks the rules of its model")
    if (solution["width_nm"], solution["height_nm"]) != (
        problem.width,
        layout["height"],
    ):
        raise ValueError("Solution dimensions disagree with its layout")
    return draw_thin_area(problem, layout, filename)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result-file", type=Path, required=True)
    parser.add_argument("--gds-file", type=Path, required=True)
    args = parser.parse_args()
    solution = json.loads(args.result_file.read_text())
    area = solution.get("format") == cfet_thin_area.FORMAT
    (export_thin_area if area else export_thin)(solution, args.gds_file)


if __name__ == "__main__":
    main()
