"""Two-band CFET routing and standalone export, without the sibling
chipforge_cfet checkout whose decks verify the result."""

from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
import sys

import klayout.db as db
import pytest

from cpcell.gds.gds_CFET_SH import LAYERS
from cpcell.gds.gds_CFET_thin import export_thin
from cpcell.tech.cfet_thin import CfetThinProblem
from examples.cfet_thin.reproduce import EXAMPLE, load_design

ROOT = Path(__file__).resolve().parents[1]
SHEETS = ((31, 31), (13, 13), (31, 13), (13, 31))
VARIANTS = [(n, p, supply) for supply in ("backside", "frontside") for n, p in SHEETS]


def flavor(n, p, vt="lvt"):
    return f"n{n}p{p}_{vt}"


@pytest.fixture(scope="module")
def solutions():
    return {
        (n, p, supply): CfetThinProblem(load_design(flavor(n, p), supply)).solve()
        for n, p, supply in VARIANTS
    }


def region(layout, cell, name, datatype=0):
    return db.Region(cell.shapes(layout.layer(LAYERS[name], datatype))).merged()


def export(solution, path):
    """The exported cell, through the serialized form the exporter reads."""
    layout = export_thin(json.loads(json.dumps(solution)), path)
    return layout, layout.cell(solution["design"]["name"])


def test_all_variants_route_export_and_retain_boundary_pins(solutions, tmp_path):
    for (n, p, supply), solution in solutions.items():
        problem = CfetThinProblem(solution["design"])
        fs = supply == "frontside"
        assert solution["status"] == "OPTIMAL"
        # Three backside rails take two rail pitches; without the middle one
        # the bands and the gap between them set the height.
        height = 240 if not fs else 164 if (n, p) == (13, 13) else 200
        assert (solution["width_nm"], solution["height_nm"]) == (84, height)
        assert problem.name == f"cfet_sram_6t_thin_{'fs_' if fs else ''}n{n}p{p}_lvt"
        filename = tmp_path / f"{problem.name}.gds"
        export(solution, filename)
        layout = db.Layout()
        layout.read(str(filename))
        cell = layout.cell(problem.name)
        assert layout.dbu == 0.0005

        def heights(layer):
            return {box.bbox().height() for box in region(layout, cell, layer).each()}

        assert region(layout, cell, "BOUNDARY", 250).bbox() == db.Box(
            0, 0, 168, 2 * height
        )
        assert (heights("ACT_T"), heights("ACT_B")) == ({2 * n}, {2 * p})
        wl = db.Region(db.Box(70, 0, 98, 2 * height))
        vdd = db.Region()
        if fs:  # VDD up both shared edge columns, clipped to the cell
            vdd.insert(db.Box(0, 0, 14, 2 * height))
            vdd.insert(db.Box(154, 0, 168, 2 * height))
        assert (region(layout, cell, "M1", 251) ^ (wl + vdd)).is_empty()
        bitlines = db.Region()
        for y in (problem.bitline, height - problem.bitline):
            bitlines.insert(db.Box(0, int(2 * y - 12), 168, int(2 * y + 12)))
        assert (region(layout, cell, "M0", 251) ^ bitlines).is_empty()
        rails = [box.bbox().center().y for box in region(layout, cell, "BPR").each()]
        assert rails == ([0, 2 * height] if fs else [0, height, 2 * height])
        counts = {
            layer: region(layout, cell, layer).count()
            for layer in ("VBPRT", "VBPR", "VSDB", "VMERGE", "VSD", "VG", "V0")
        }
        assert counts == {
            "VBPRT": 2,
            "VBPR": 0 if fs else 2,
            "VSDB": 2 if fs else 0,
            "VMERGE": 2,
            "VSD": 4,
            "VG": 4,
            "V0": 4 if fs else 2,
        }
        assert len(solution["design"]["devices"]) == 6
        assert len(problem.intrinsic) == 8  # Shared gates and merged contacts.
        schematic = problem.schematic()
        assert schematic.count(f"nmos_lvt W={n / 1000:g}u") == 4
        assert schematic.count(f"pmos_lvt W={p / 1000:g}u") == 2
        assert schematic.count("L=0.014u") == 6


def test_gates_are_cut_between_the_bands_and_on_the_edges(solutions):
    for solution in solutions.values():
        problem = CfetThinProblem(solution["design"])
        h, top = 2 * problem.height, 2 * problem.envelope[1]
        cuts = sorted(s.box for s in problem.frame if s.layer == "GCUT")
        # Slot 0 just above band 0, slot 1 just below band 1 (10 nm clear of
        # the sheets, 10 nm high); the other inverter gate's end on the edge.
        assert cuts == sorted(
            [
                (0, top + 20, 84, top + 40),
                (84, h - top - 40, 168, h - top - 20),
                (66, -10, 150, 10),
                (18, h - 10, 102, h + 10),
            ]
        )
        # What the cuts leave: each gate a wordline piece through one edge
        # and a storage-node piece.
        pieces = {
            (net, sites[0][1].bbox())
            for _, net, sites, _ in problem.intrinsic
            if sites[0][0] == "VG"
        }
        assert pieces == {
            ("WL", db.Box(28, -20, 56, top + 20)),
            ("Q", db.Box(28, top + 40, 56, h - 10)),
            ("QB", db.Box(112, 10, 140, h - top - 40)),
            ("WL", db.Box(112, h - top - 20, 140, h + 20)),
        }
        # Access devices are top tier only: the bottom sheets end under their
        # gates in a tier dummy.
        assert sorted(s.box[0] for s in problem.frame if s.layer == "DUMMY_B") == [
            28,
            112,
        ]
        assert not [s for s in problem.frame if s.layer == "DUMMY_T"]


def test_routes_are_the_solvers_and_stay_off_the_neighbours(solutions):
    for solution in solutions.values():
        problem = CfetThinProblem(solution["design"])
        width, height = 2 * problem.width, 2 * problem.height
        m1 = set()
        for route in solution["routes"]:
            for shape in problem.edges[route["edge"]].shapes:
                x0, y0, x1, y1 = shape.box
                # Metal on a cell edge runs on into the mirrored neighbour:
                # only a net with a port there may use it.
                if x0 <= 0 or x1 >= width:
                    assert route["net"] in ("BL", "BLN")
                if y0 <= 0 or y1 >= height:
                    assert route["net"] == "WL"
                if shape.layer == "M1":
                    m1.add(route["net"])
        # The storage nodes cross-couple on M0 in the gap between the bands.
        assert m1 == {"WL"}
        strap = {int(2 * problem.strap), int(height - 2 * problem.strap)}
        for net in ("Q", "QB"):
            nodes = {
                node[1]
                for route in solution["routes"]
                if route["net"] == net
                for node in (
                    problem.edges[route["edge"]].u,
                    problem.edges[route["edge"]].v,
                )
                if node[0] != "T"
            }
            assert len(nodes) == 1 and nodes <= strap


def test_frontside_supply_is_fixed_metal_the_routes_must_clear():
    back = CfetThinProblem(load_design(supply="backside"))
    front = CfetThinProblem(load_design(supply="frontside"))
    assert not back.fixed and not back.supply_pins
    assert sorted(s.layer for s in front.fixed) == ["M0", "M0", "M1", "M1", "V0", "V0"]
    assert [net for net, _ in front.supply_pins] == ["vdd", "vdd"]

    def tracks(problem):
        return {
            (s.box[0] + s.box[2]) // 2
            for edge in problem.edges
            for s in edge.shapes
            if s.layer == "M1"
        }

    # VDD on M1 up the edge columns takes the tracks beside them.
    assert (tracks(back), tracks(front)) == ({42, 84, 126}, {84})
    assert len(front.edges) < len(back.edges)


def test_corrupt_solution_rejected_before_overwriting(solutions, tmp_path):
    path = tmp_path / "preserved.gds"
    path.write_bytes(b"previous result")
    solution = deepcopy(solutions[31, 31, "backside"])
    problem = CfetThinProblem(solution["design"])
    # Remove a selected intrinsic contact: a missing connection cannot export.
    index = next(
        i
        for i, route in enumerate(solution["routes"])
        if problem.edges[route["edge"]].u[0] == "T"
    )
    del solution["routes"][index]
    with pytest.raises(ValueError, match="Disconnected route"):
        export_thin(solution, path)
    solution = deepcopy(solutions[31, 31, "backside"])
    solution["height_nm"] += 1
    with pytest.raises(ValueError, match="dimensions"):
        export_thin(solution, path)
    # A solution of the planar thin profile is not one of this one.
    solution = dict(solutions[31, 31, "backside"], format="cpcell.fixed_bands.v1")
    with pytest.raises(ValueError, match="CFET two-band"):
        export_thin(solution, path)
    assert path.read_bytes() == b"previous result"


def test_placement_and_electrical_constraints_are_enforced():
    design = load_design()
    index = {dev["name"]: i for i, dev in enumerate(design["devices"])}

    def broken(message, edit):
        bad = deepcopy(design)
        edit(bad)
        with pytest.raises(ValueError, match=message):
            CfetThinProblem(bad)

    def device(name, **fields):
        return lambda bad: bad["devices"][index[name]].update(fields)

    broken("shared diffusion", device("MPDLS0", flip=True))
    # Stacked devices are one gate: pull-up and pull-down cannot differ.
    broken("one gate net", device("MPULS0", g="other"))
    broken("Overlapping", device("MPGRS0", band=0, slot=1))
    broken("Illegal fixed-band", device("MPGLS0", band=2))
    broken("device at both gates", lambda bad: bad["devices"].pop(index["MPGRS0"]))
    # Each tier reaches its own rail only, and only on a shared edge.
    pull_down = design["devices"][index["MPDLS0"]]
    rail = next(key for key in ("d", "s") if pull_down[key] == "vss")
    broken("top tier taps vss only", device("MPDLS0", **{rail: "vdd"}))
    broken("Unsupported body", device("MPULS0", b="vss"))
    # The mirrored neighbour shares an edge contact: no internal net there.
    broken(
        "shared cell edge must be a cell I/O", lambda bad: bad["io_pins"].remove("BL")
    )
    broken("Unsupported device model", device("MPULS0", model="nmos_io"))
    broken(
        "share a node", lambda bad: bad["ports"].append(dict(bad["ports"][0], name="x"))
    )
    broken("Invalid M1 port track", lambda bad: bad["ports"][0].update(track=True))
    broken("signal I/O net", lambda bad: bad["ports"][0].update(net="Q"))
    broken("13 or 31", lambda bad: bad.update(n_width=20))
    broken("Unsupported supply", lambda bad: bad.update(supply="topside"))
    broken("VT flavor", lambda bad: bad.update(vt="rvt"))
    broken("1-32 ASCII", lambda bad: bad.update(name="x" * 33))


def test_pmos_access_devices_split_the_gate_in_the_top_tier(tmp_path):
    """The tiers swap roles: the top sheets end in DUMMY_T under the wordline
    gates and the bitlines take deep vias beside them."""
    netlist = (EXAMPLE / "reference.cdl").read_text()
    netlist, changed = re.subn(r"(MPG\w .*) VSS nmos", r"\1 VDD pmos", netlist)
    assert changed == 2
    (tmp_path / "pg.cdl").write_text(netlist)
    for supply in ("backside", "frontside"):
        design = load_design("n31p13_lvt", supply, tmp_path / "pg.cdl", f"pg_{supply}")
        problem = CfetThinProblem(design)
        solution = problem.solve()
        assert solution["status"] == "OPTIMAL"
        assert sorted(s.box[0] for s in problem.frame if s.layer == "DUMMY_T") == [
            28,
            112,
        ]
        assert not [s for s in problem.frame if s.layer == "DUMMY_B"]
        layout, cell = export(solution, tmp_path / f"{supply}.gds")
        assert cell.name == f"pg_{supply}"
        vias = {
            layer: sorted(
                b.bbox().center().x for b in region(layout, cell, layer).each()
            )
            for layer in ("VSD", "VSDB")
        }
        # Storage nodes from the top bar at x = 42; bitlines, and frontside
        # VDD, through deep vias on the edges.
        assert vias["VSD"] == [84, 84]
        assert vias["VSDB"] == ([0, 0, 168, 168] if supply == "frontside" else [0, 168])
        assert problem.schematic().count("pmos_lvt W=0.013u") == 4


def reproduce(tmp_path, *arguments):
    output = tmp_path / "new" / "results"
    subprocess.run(
        [
            sys.executable,
            str(ROOT / "examples/cfet_thin/reproduce.py"),
            "--output-dir",
            str(output),
            *arguments,
        ],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        timeout=60,
    )
    report = json.loads((output / "report.json").read_text())
    assert report["status"] == "passed"
    assert report["verification_status"] == report["spice_status"] == "not_run"
    for name, cell in report["cells"].items():
        assert Path(cell["gds"]).is_file()
        assert (output / name / "solution.json").is_file()
    return report["cells"]


def test_cli_works_outside_repo_and_defaults_to_frontside_vdd(tmp_path):
    cells = reproduce(tmp_path)
    assert {name: cell["footprint_nm"] for name, cell in cells.items()} == {
        "cfet_sram_6t_thin_fs_n31p31_lvt": [84, 200],
        "cfet_sram_6t_thin_fs_n13p13_lvt": [84, 164],
    }
    assert load_design()["supply"] == "frontside"


def test_cli_selects_flavors_and_supplies(tmp_path):
    cells = reproduce(
        tmp_path, "--flavors", "n31p13_svt", "--supplies", "backside", "frontside"
    )
    assert {name: cell["footprint_nm"] for name, cell in cells.items()} == {
        "cfet_sram_6t_thin_n31p13_svt": [84, 240],
        "cfet_sram_6t_thin_fs_n31p13_svt": [84, 200],
    }
    for name, cell in cells.items():
        layout = db.Layout()
        layout.read(cell["gds"])
        assert not region(layout, layout.cell(name), "SVT").is_empty()
