"""The area-minimizing CFET thin-cell model, without the sibling
chipforge_cfet checkout whose decks verify what it draws."""

from copy import deepcopy
import json
import math
from pathlib import Path
import subprocess
import sys

import klayout.db as db
import pytest

from cpcell.gds.gds_CFET_SH import LAYERS
from cpcell.gds.gds_CFET_thin import PIN, export_thin_area
from cpcell.tech.cfet_thin import CfetThinProblem
from cpcell.tech.cfet_thin_area import (
    RULES,
    Aff,
    CfetThinAreaProblem,
    _clearance,
    placements,
)
from examples.cfet_thin.minimize import EDGE_RAILS, main, minimize
from examples.cfet_thin.reproduce import load_design

ROOT = Path(__file__).resolve().parents[1]
SHEETS = ((31, 31), (13, 13), (31, 13), (13, 31))


def problem(n=31, p=31, **options):
    return CfetThinAreaProblem(load_design(f"n{n}p{p}_lvt"), **options)


@pytest.fixture(scope="module")
def solutions():
    return {sheets: problem(*sheets).solve() for sheets in SHEETS}


def minimum(n, p, rules=None):
    """What the height comes to, rule by rule.  Each band keeps a margin to
    its edge, held four ways; between the bands are two cuts, each clear of
    the sheets and of a gate contact under its strap, the straps a track
    apart."""
    r = {**RULES, **(rules or {})}
    margin = max(
        r["ACT.3"] / 2,  # the sheets and their mirror image
        r["GCUT.1"] / 2 + r["GCUT.ACT.1"],  # the cut on the edge
        r["M0.1"] / 2 + r["VSDB.7"] + r["SDCON.ACT.1"],  # the deep VDD via there
        r["SDCON.2"] / 2 + r["SDCON.ACT.1"],  # contact bars and their images
    )
    gap = 2 * (r["GCUT.ACT.1"] + r["GCUT.1"] + r["VG.3"] + r["M0.1"]) + r["M0.3"]
    return 2 * math.ceil(margin) + 2 * max(n, p) + gap


def test_heights_are_proven_minimal_and_follow_the_rules(solutions):
    for (n, p), solution in solutions.items():
        assert solution["status"] == "OPTIMAL"
        assert [stage["status"] for stage in solution["stages"]] == ["OPTIMAL"] * 3
        height = 134 if (n, p) == (13, 13) else 170
        assert solution["height_nm"] == solution["height_bound_nm"] == height
        assert height == minimum(n, p)
        # Shorter than the frame cfet_thin routes, by the same 30 nm.
        assert CfetThinProblem(solution["design"]).height - height == 30
        cell = problem(n, p).summary(solution["layout"])
        # One rail through the middle; both bands 15 nm off their edges.
        assert cell["rails"] == {"mid": height / 2}
        widest = max(n, p)
        lows = [cell["bands"][f"{band}.{tier}"] for band in (0, 1) for tier in ("top",)]
        assert lows[0][0] - (widest - n) / 2 == 15
        assert height - lows[1][1] - (widest - n) / 2 == 15


def test_storage_nodes_strap_from_different_tiers(solutions):
    """What the hand-drawn cell does not do: one storage node leaves its top
    bar and the other its bottom bar, so the two bars that run into the gap
    are on different layers and need no 20 nm between them."""
    cell = problem().summary(solutions[31, 31]["layout"])
    straps = {s["net"]: s for s in cell["straps"] if s["net"] in ("Q", "QB")}
    vias = {
        net: {c.rsplit(".", 1)[1] for c in strap["contacts"]} - {"VG"}
        for net, strap in straps.items()
    }
    assert sorted(map(sorted, vias.values())) == [["VSD"], ["VSDB"]]
    # A track apart, where bars of one tier would hold them 32 nm apart.
    assert abs(straps["Q"]["y"] - straps["QB"]["y"]) == 24


def test_pinned_to_its_choices_the_model_gives_todays_frame():
    """Rails on the edges and both storage nodes strapped from top bars is
    the cell ``cfet_thin`` routes: the model lands on its height."""
    for n, p in ((31, 31), (13, 13)):
        model = problem(n, p)
        top_bars = {
            name: 0
            for name in model.names
            if name.startswith(("m0.Q.", "m0.QB.")) and name.endswith(".VSDB")
        }
        frame = CfetThinProblem(model.design).height
        pinned = model.solve_result(60, {**EDGE_RAILS, **top_bars})
        assert (pinned["status"], pinned["height_nm"]) == ("OPTIMAL", frame)
        # Each choice on its own: the rail is worth 22 nm, the deep via 8.
        assert model.solve_result(60, EDGE_RAILS)["height_nm"] == frame - 8
        assert model.solve_result(60, top_bars)["height_nm"] == frame - 22


def test_placements_are_searched():
    design = load_design()
    found = placements(design)
    # Stacked devices share a gate and neighbours a diffusion: two ways, up
    # to mirror images, to seat the six devices.
    assert len(found) == 2
    best, tried = minimize(design, 60)
    assert sorted(entry["status"] for entry in tried) == ["INFEASIBLE", "OPTIMAL"]
    assert best["height_nm"] == 170

    def seats(candidate):
        return {
            d["name"]: (d["band"], d["slot"], d["flip"]) for d in candidate["devices"]
        }

    def images(candidate):
        return [
            {
                name: (band ^ my, slot ^ mx, flip ^ mx)
                for name, (band, slot, flip) in seats(candidate).items()
            }
            for mx in (False, True)
            for my in (False, True)
        ]

    # The example's own placement is the one that works, turned half round.
    assert seats(design) in images(best["design"])
    # The other puts both access devices on one gate: the storage nodes'
    # bars would have to pass each other on the centre column.
    other = next(c for c in found if seats(c) not in images(best["design"]))
    access = {d["slot"] for d in other["devices"] if d["g"] == "WL"}
    assert len(access) == 1


def test_rules_move_the_height_as_the_chain_says():
    for rules, change in (
        ({"GCUT.1": 9}, -2),
        ({"GCUT.ACT.1": 9}, -2),
        ({"VG.3": 0}, -2),
        ({"VG.3": 2}, 2),
        ({"M0.3": 11}, -1),
        ({"M0.3": 14}, 2),
        # The margin to each edge is held four ways: it gives only when all
        # four do, and grows with any one.
        ({"ACT.3": 28}, 0),
        ({"SDCON.2": 18}, 0),
        ({"ACT.3": 28, "GCUT.ACT.1": 9}, -2),
        ({"ACT.3": 28, "GCUT.ACT.1": 9, "SDCON.ACT.1": 4}, -4),
        ({"ACT.3": 32}, 2),
        ({"SDCON.2": 24}, 4),
        ({"VSDB.7": 6}, 4),
        # Not what holds the cell.
        ({"BPR.2": 87}, 0),
        ({"VG.ACT.1": 5}, 0),
    ):
        result = problem(rules=rules).solve_result(60)
        assert result["status"] == "OPTIMAL"
        assert result["height_nm"] == 170 + change == minimum(31, 31, rules)
        assert result["rules"] == rules
    # Rails need their pitch: too far apart to fit, the cell is rail-bound.
    assert problem(13, 13, rules={"BPR.2": 120}).solve_result(60)["height_nm"] == 152
    with pytest.raises(ValueError, match="Unknown rules"):
        problem(rules={"GCUT.9": 1})
    with pytest.raises(ValueError, match="nonnegative integers"):
        problem(rules={"M0.3": 11.5})


def test_m0_corners_in_line_answer_to_the_corner_rule():
    """Two straps whose corners are exactly in line face each other nowhere:
    the deck measures them corner to corner (M0.5), not as facing (M0.3)."""
    assert _clearance(-1, None, "m0", RULES) == RULES["M0.3"]
    assert _clearance(0, None, "m0", RULES) == RULES["M0.5"]
    assert _clearance(9, None, "m0", RULES) == 12  # 9 by 12 is 15 corner to corner
    assert _clearance(RULES["M0.5"], None, "m0", RULES) == 0
    assert _clearance(RULES["M0.4"], None, "m0", RULES) is None


def test_the_layout_grid_allows_nothing_shorter():
    """Heights are solved in whole nm.  With every height on the layout's
    0.5 nm grid instead, the model proves the same minimum."""

    class HalfGrid(CfetThinAreaProblem):
        def _nm(self, name, low, high):
            self.ints[name] = (2 * low, 2 * high)
            return Aff(0, {name: 1})

    for n, p in ((31, 31), (13, 13), (31, 13)):
        result = HalfGrid(load_design(f"n{n}p{p}_lvt")).solve_result(60)
        height = result["stages"][0]
        assert (height["objective"], height["status"]) == ("height", "OPTIMAL")
        assert height["value"] == height["bound"] == 2 * minimum(n, p)


def test_no_cell_under_the_height_limit_is_reported():
    result = problem(max_height_nm=169).solve_result(60)
    assert result["status"] == "INFEASIBLE" and "layout" not in result
    with pytest.raises(ValueError, match="No thin cell found: INFEASIBLE"):
        problem(max_height_nm=169).solve(60)


def test_check_accepts_the_optimum_and_rejects_its_neighbours(solutions):
    model = problem()
    layout = solutions[31, 31]["layout"]
    assert model.check(layout)
    # One nm shorter with nothing else moved, a strap's gate contact on its
    # cut, a contact bar short of its sheets, a rail the cell does not use.
    for name, value in (
        ("height", layout["height"] - 1),
        ("m0.Q.12.0.y", layout["m0.Q.12.0.y"] - 1),
        ("cut1", layout["cut1"] - 1),
        ("bar.0.0.top.hi", layout["bar.0.0.top.hi"] - 1),
        ("rail.bottom", 1),
        ("m0.Q.12.0.on", 0),
    ):
        assert layout[name] != value
        assert not model.check({**layout, name: value}), name
    with pytest.raises(ValueError, match="every variable"):
        model.check({name: value for name, value in layout.items() if name != "cut0"})
    with pytest.raises(ValueError, match="every variable"):
        model.check({**layout, "cut0": 56.5})


def region(layout, cell, name, datatype=0):
    return db.Region(cell.shapes(layout.layer(LAYERS[name], datatype))).merged()


def boxes(layout, cell, name, datatype=0):
    """Rectangles of a layer in nm."""
    return sorted(
        tuple(v / 2 for v in (b.left, b.bottom, b.right, b.top))
        for b in (polygon.bbox() for polygon in region(layout, cell, name, datatype))
    )


def test_export_draws_the_solved_frame_with_its_pins(solutions, tmp_path):
    for (n, p), solution in solutions.items():
        name = solution["design"]["name"]
        filename = tmp_path / f"{name}.gds"
        export_thin_area(json.loads(json.dumps(solution)), filename)
        layout = db.Layout()
        layout.read(str(filename))
        cell = layout.cell(name)
        h = solution["height_nm"]
        assert layout.dbu == 0.0005
        assert boxes(layout, cell, "BOUNDARY", 250) == [(0, 0, 84, h)]
        # The rail, through the middle and across the cell.
        assert boxes(layout, cell, "BPR") == [(0, h / 2 - 16, 84, h / 2 + 16)]
        assert len(boxes(layout, cell, "VBPRT")) == 2
        # Wordline and both VDD lines up the cell on M1.
        assert boxes(layout, cell, "M1") == [
            (x - 7, -10, x + 7, h + 10) for x in (0, 42, 84)
        ]
        through = [b for b in boxes(layout, cell, "M0") if (b[0], b[2]) == (-12, 96)]
        assert len(through) == 2
        labels = sorted(
            (
                info.name if (info := layout.get_info(index)).name else index,
                shape.text.string,
            )
            for index in layout.layer_indexes()
            if layout.get_info(index).datatype == PIN
            for shape in cell.shapes(index).each()
            if shape.is_text()
        )
        assert sorted(text for _, text in labels) == [
            *("BL", "BLN", "WL", "vdd", "vdd", "vss")
        ]
        # Each storage node: one merge of its stacked drains.
        assert len(boxes(layout, cell, "VMERGE")) == 2
        if (n, p) == (31, 31):
            assert boxes(layout, cell, "GCUT") == [
                (9, 56, 51, 66),
                (9, 165, 51, 175),
                (33, -5, 75, 5),
                (33, 104, 75, 114),
            ]


def test_corrupt_solution_rejected_before_overwriting(solutions, tmp_path):
    solution = deepcopy(solutions[13, 13])
    filename = tmp_path / "cell.gds"
    export_thin_area(solution, filename)
    written = filename.read_bytes()
    moved = deepcopy(solution)
    moved["layout"]["cut0"] += 1
    with pytest.raises(ValueError, match="breaks the rules"):
        export_thin_area(moved, filename)
    resized = {**solution, "height_nm": solution["height_nm"] - 2}
    with pytest.raises(ValueError, match="dimensions"):
        export_thin_area(resized, filename)
    with pytest.raises(ValueError, match="thin-cell area solution"):
        export_thin_area({**solution, "format": "cpcell.cfet_bands.v1"}, filename)
    assert filename.read_bytes() == written


def test_cli_outside_the_repo(tmp_path):
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "examples/cfet_thin/minimize.py"),
            *("--output-dir", str(tmp_path), "--flavors", "n13p13_lvt"),
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        timeout=120,
    )
    report = json.loads((tmp_path / "report.json").read_text())
    name = "cfet_sram_6t_thin_n13p13_lvt"
    cell = report["cells"][name]
    assert report["status"] == "passed" and report["rails"] == "free"
    assert cell["footprint_nm"] == [84, 134] and cell["proven_minimum"]
    assert cell["fixed_frame_height_nm"] == 164
    assert cell["cell"]["rails"] == {"mid": 67.0}
    assert len(cell["placements"]) == 2
    # The exporter's own command line takes the solution too.
    copy = tmp_path / "again.gds"
    subprocess.run(
        [
            sys.executable,
            *("-m", "cpcell.gds.gds_CFET_thin"),
            *("--result-file", str(tmp_path / name / "solution.json")),
            *("--gds-file", str(copy)),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
        timeout=120,
    )
    assert copy.stat().st_size == (tmp_path / name / "cpcell.gds").stat().st_size


def test_edge_rails_option(tmp_path):
    main(["--output-dir", str(tmp_path), "--flavors", "n31p31_lvt", "--edge-rails"])
    report = json.loads((tmp_path / "report.json").read_text())
    cell = report["cells"]["cfet_sram_6t_thin_n31p31_lvt"]
    assert report["rails"] == "edge" and cell["footprint_nm"] == [84, 192]
    assert cell["cell"]["rails"] == {"bottom": 0.0, "top": 192.0}
