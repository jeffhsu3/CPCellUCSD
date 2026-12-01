"""The cfet_sram profile: tier-aware contacts, one gate per column, abutment.

DRC and LVS of the exported cells and arrays run in chipforge_cfet
(tests/test_cpcell_bitcells.py); these tests need only this repository's
dependencies.
"""

from copy import deepcopy
import json
from pathlib import Path
import re
import subprocess
import sys
from unittest.mock import patch

import klayout.db as db
from ortools.sat.python import cp_model
import pytest

from cpcell.core.finfet import FinFET
from cpcell.gds.gds_CFET_SH import LAYERS, CFETLayout, main as export_main
from cpcell.gds.result import parse_boundary_ports, parse_result
from cpcell.tech import cfet_sram
from cpcell.tech.tech import FinFET_Tech
from cpcell.utility import config
from cpcell.utility.entity import LayerStack
from cpcell.utility.util import read_cdl_file


ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples/cfet_sram"
NETLIST = (EXAMPLE / "reference.cdl").read_text()
# The same cell with PMOS access devices, so the tiers swap roles: the
# wordline gates and the bitline contacts belong to the bottom tier only.
PMOS_ACCESS = re.sub(r"(MPG\w .*) VSS nmos", r"\1 VDD pmos", NETLIST)

PC, M0, M1 = 0, 1, 2
A, B, C, D = (2 * y for y in cfet_sram.TRACKS_NM)  # solver rows, doubled nm
# Solver columns of the reference placement (doubled nm).
BL_COL, Q_COL, QB_GATE, Q_GATE, QB_COL, BLN_COL = 42, 126, 168, 252, 294, 378
WL_GATES = (84, 336)


def inputs(directory, netlist=NETLIST, fixed=True, tracks=True):
    """Circuit, technology and the example's configuration for ``netlist``."""
    config.init()
    cdl = directory / "cell.cdl"
    cdl.write_text(netlist)
    circuit = read_cdl_file(cdl)[0]
    tech = FinFET_Tech("test", 2, 4, 46, LayerStack(str(EXAMPLE / "reference.layer")))
    name = circuit.subckt_name
    config.generate_config(4, "FinFET", "SH", [name], directory, layout_profile="cfet_sram")
    path = directory / f"config/{name}.json"
    settings = json.loads(path.read_text())
    overlay = json.loads((EXAMPLE / "constraints.json").read_text())
    if not fixed:
        del overlay["placement_constraints"]
    if not tracks:
        for port in overlay["boundary_ports"]["value"]:
            del port["track"]
    settings.update(overlay)
    settings["max_time"] = {"value": True, "time": 30}
    path.write_text(json.dumps(settings))
    # The core copies this option onto the technology before the profile runs.
    tech.enforce_diffusion_alignment = settings["enforce_diffusion_alignment"]["value"]
    return circuit, tech, path, settings


def solve(directory, **options):
    """The solved model and its result file."""
    circuit, tech, path, _ = inputs(directory, **options)
    cell = FinFET(circuit, tech, cell_config=path, output_dir=directory / "solve")
    return cell, directory / f"solve/result/{circuit.subckt_name}.res"


def feasible(cell, *constraints):
    model = cell.opt.Clone()
    for constraint in constraints:
        model.Add(constraint)
    solver = cp_model.CpSolver()
    solver.parameters.max_time_in_seconds = 30
    solver.parameters.num_search_workers = 1
    status = solver.Solve(model)
    assert status in (cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.INFEASIBLE)
    return status != cp_model.INFEASIBLE


def uses(cell, net, u, v):
    """``net`` occupies the graph edge u-v, in either flow direction."""
    return cell.net_arc_vars[net, u, v] + cell.net_arc_vars[net, v, u] >= 1


def contact(cell, net, row, col):
    return uses(cell, net, (PC, row, col), (M0, row, col))


def boxes(layout, name, layer, datatype=0):
    """Merged rectangles of a cell's layer, as (x0, y0, x1, y1) in nm."""
    shapes = layout.cell(name).shapes(layout.layer(LAYERS[layer], datatype))
    scale = 1000 * layout.dbu
    return sorted(
        tuple(v * scale for v in (b.left, b.bottom, b.right, b.top))
        for b in (polygon.bbox() for polygon in db.Region(shapes).merged().each())
    )


def labels(layout, name):
    cell = layout.cell(name)
    return {
        (layout.get_info(index).layer, shape.text.string)
        for index in layout.layer_indexes()
        for shape in cell.shapes(index).each()
        if shape.is_text()
    }


@pytest.fixture(scope="module")
def bitcell(tmp_path_factory):
    return solve(tmp_path_factory.mktemp("bitcell"))


@pytest.fixture(scope="module")
def pmos_access(tmp_path_factory):
    return solve(tmp_path_factory.mktemp("pmos_access"), netlist=PMOS_ACCESS)


@pytest.fixture(scope="module")
def example(tmp_path_factory):
    output = tmp_path_factory.mktemp("example")
    run = subprocess.run(
        [
            sys.executable,
            str(EXAMPLE / "reproduce.py"),
            "--output-dir",
            str(output),
            "--flavors",
            "n31p31_lvt",
            "n13p13_lvt",
            "n31p13_svt",
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert run.returncode == 0, run.stdout + run.stderr
    return output


# -- the example ---------------------------------------------------------------


def test_example_reproduces_the_five_cpp_bitcell(example):
    report = json.loads((example / "report.json").read_text())
    assert report["status"] == "passed"
    assert report["footprint_nm"] == [210, 120]
    result = example / "result/SRAM6T_CFET.res"
    tech, pmos, nmos, routes = parse_result(result)
    assert (tech.layout_profile, tech.col) == ("cfet_sram", 5)
    placed = {t.name: (t.x, t.y, t.flip) for t in pmos + nmos}
    assert placed == {
        "MPGLS0": (42, 0, False),
        "MPDLS0": (126, 0, False),
        "MPDRS0": (210, 0, True),
        "MPGRS0": (294, 0, True),
        "MPULS0": (126, 96, False),
        "MPURS0": (210, 96, True),
    }
    assert max(max(r.metal_0, r.metal_1) for r in routes) == M1
    ports = {p["name"]: (p["layer"], p["row"], p["col"]) for p in parse_boundary_ports(result)}
    assert ports == {
        "WL_left": ("M0", A, 0),
        "WL_right": ("M0", A, BLN_COL),
        "BL_top": ("M1", D, BL_COL),
        "BL_bottom": ("M1", A, BL_COL),
        "BLN_top": ("M1", D, BLN_COL),
        "BLN_bottom": ("M1", A, BLN_COL),
    }
    for flavor, cells in report["cells"].items():
        layout = db.Layout()
        layout.read(cells["gds"])
        assert {c.name for c in layout.each_cell()} == {
            f"cfet_sram_6t_{flavor}",
            f"cfet_sram_6t_dummy_{flavor}",
        }


def test_free_placement_finds_the_same_footprint(tmp_path):
    cell, result = solve(tmp_path, fixed=False)
    tech, pmos, nmos, _ = parse_result(result)
    assert tech.col == 5
    gates = {t.name: (t.x + 42) // 2 for t in pmos + nmos}  # gate centre, nm
    for top, bottom in (("MPDLS0", "MPULS0"), ("MPDRS0", "MPURS0")):
        assert gates[top] == gates[bottom]
    # Stacked devices share one gate conductor; there is no cut between tiers.
    x = {name: var.x_var for name, var in cell.transistor_vars.items()}
    assert feasible(cell, x["MPDLS0"] == x["MPULS0"])
    assert not feasible(cell, x["MPGLS0"] == x["MPULS0"])


# -- solver rules --------------------------------------------------------------


def test_contacts_follow_the_tiers(bitcell):
    cell, _ = bitcell
    # BL is a top-tier terminal: it reaches M0 on track B only.
    assert feasible(cell, contact(cell, "BL", B, BL_COL))
    for row in (A, C, D):
        assert not feasible(cell, contact(cell, "BL", row, BL_COL))
    # Q is in both tiers at its column: VSD on B, or VSDB on C or D.
    for row in (B, C, D):
        assert feasible(cell, contact(cell, "Q", row, Q_COL))
    assert not feasible(cell, contact(cell, "Q", A, Q_COL))
    # Gate contacts stay off track B, which lies over the sheets.
    for row in (C, D):
        assert feasible(cell, contact(cell, "QB", row, QB_GATE))
    assert not feasible(cell, contact(cell, "QB", B, QB_GATE))


def test_merge_needs_the_net_in_both_tiers(bitcell):
    cell, _ = bitcell
    merge = lambda net, col: uses(cell, net, (PC, B, col), (PC, C, col))  # noqa: E731
    assert feasible(cell, merge("Q", Q_COL))
    assert not feasible(cell, merge("BL", BL_COL))


def test_one_tier_gates_are_contacted_through_the_other_tier(pmos_access):
    cell, result = pmos_access
    routes = parse_result(result)[3]
    vias = {(r.net, r.row_0, r.col_0) for r in routes if (r.metal_0, r.metal_1) == (PC, M0)}
    # The wordline gates exist in the bottom tier only, yet take their
    # contact on track A; the bitline contacts are now deep vias on C or D.
    assert {("WL", A, col) for col in WL_GATES} <= vias
    assert {row for net, row, _ in vias if net in ("BL", "BLN")} <= {C, D}
    assert not feasible(cell, contact(cell, "BL", B, BL_COL))


def test_landings_of_different_nets_keep_their_end_spacing(bitcell):
    cell, _ = bitcell
    q, qb = contact(cell, "Q", C, Q_COL), contact(cell, "QB", C, QB_GATE)
    assert feasible(cell, q) and feasible(cell, qb)
    assert not feasible(cell, q, qb)  # 21 nm apart on one track


def test_internal_metal_keeps_off_the_cell_edges(bitcell):
    cell, _ = bitcell
    # M1 on track A would face its mirror image 8 nm away across the rail.
    assert not feasible(cell, uses(cell, "Q", (M1, A, Q_COL), (M1, B, Q_COL)))
    assert feasible(cell, uses(cell, "Q", (M1, B, Q_COL), (M1, C, Q_COL)))
    assert feasible(cell, uses(cell, "BL", (M1, A, BL_COL), (M1, B, BL_COL)))
    assert not feasible(cell, uses(cell, "Q", (M0, C, 0), (M0, C, 42)))


def test_opposite_ports_run_straight_through(tmp_path):
    def staggered(cell):
        """BL enters at the top over its contact but leaves one column over."""
        start = cell.circuit.nets["BL"].num_terminals()
        names = [p["name"] for p in cell.boundary_ports["BL"]]
        top = cell.node_is_SON_vars["BL"][start + names.index("BL_top")]
        bottom = cell.node_is_SON_vars["BL"][start + names.index("BL_bottom")]
        return top[M1, D, BL_COL] == 1, bottom[M1, A, Q_COL] == 1

    (tmp_path / "ruled").mkdir()
    cell, result = solve(tmp_path / "ruled", tracks=False)
    ports = {p["name"]: p for p in parse_boundary_ports(result)}
    assert ports["WL_left"]["row"] == ports["WL_right"]["row"]
    for net in ("BL", "BLN"):
        assert ports[f"{net}_top"]["col"] == ports[f"{net}_bottom"]["col"]
    assert not feasible(cell, *staggered(cell))
    # The abutment rule is what forbids it: the grid alone would route it.
    (tmp_path / "unruled").mkdir()
    with patch.object(cfet_sram, "constrain_abutment", lambda cell: None):
        cell, _ = solve(tmp_path / "unruled", tracks=False)
    assert feasible(cell, *staggered(cell))


# -- configuration -------------------------------------------------------------


def test_profile_supplies_minima_and_keeps_stricter_settings(tmp_path):
    circuit, tech, _, settings = inputs(tmp_path)
    assert settings["contact_rows"]["value"] == {"gate": [0, 2, 3], "diffusion": [1, 2, 3]}
    settings["contact_rows"]["value"] = {"gate": [0]}
    settings["eol_c2c_rule"]["value"] = {"M0": 100, "M1": 0, "M2": 0}
    settings["mar_c2c_rule"]["value"] = {}
    before = deepcopy(settings)
    result = cfet_sram.prepare_config(settings, tech, circuit)
    assert settings == before
    assert result["contact_rows"]["value"] == {"gate": [0], "diffusion": [1, 2, 3]}
    assert result["eol_c2c_rule"]["value"] == {"M0": 100, "M1": 80, "M2": 82}
    assert result["mar_c2c_rule"]["value"] == {"M0": 0, "M1": 16, "M2": 0}
    for key in ("routing_layers", "placement_constraints", "boundary_ports"):
        assert result[key] == settings[key]


@pytest.mark.parametrize(
    "key,value,match",
    [
        ("enforce_diffusion_alignment", True, "places the tiers independently"),
        ("routing_layers", ["M0", "M1", "M2"], "M0 and M1 only"),
        ("contact_rows", {"gate": [1]}, "gate contact_rows"),
        ("contact_rows", {"diffusion": [0]}, "diffusion contact_rows"),
        ("contact_rows", {"diffusion": []}, "diffusion contact_rows"),
        ("supervia", ["M0", "M1"], "via-only M1"),
        ("eol_c2c_rule", {"M0": float("nan")}, "finite and nonnegative"),
    ],
)
def test_core_rejects_settings_the_stack_cannot_honour(tmp_path, key, value, match):
    circuit, tech, path, settings = inputs(tmp_path)
    settings[key]["value"] = value
    path.write_text(json.dumps(settings))
    output = tmp_path / "solve"
    with pytest.raises(ValueError, match=match):
        FinFET(circuit, tech, cell_config=path, output_dir=output)
    assert not output.exists()


def test_profile_rejects_grids_and_netlists_it_cannot_export(tmp_path):
    wrong_rail = NETLIST.replace("MPDL Q QB VSS VSS", "MPDL Q QB VDD VSS")
    circuit, tech, _, settings = inputs(tmp_path, netlist=wrong_rail)
    with pytest.raises(ValueError, match="to VSS only"):
        cfet_sram.prepare_config(settings, tech, circuit)
    circuit, tech, _, settings = inputs(tmp_path)
    tech.layer_stack.metal_layers[1].tracks = [14, 42, 72, 102]
    with pytest.raises(ValueError, match="M0 grid of examples/cfet_sram"):
        cfet_sram.prepare_config(settings, tech, circuit)


def test_config_cli_selects_profile(tmp_path):
    config.main([
        "--layout_profile", "cfet_sram", "--cell_names", "BIT",
        "--output_dir", str(tmp_path),
    ])
    settings = json.loads((tmp_path / "config/BIT.json").read_text())
    assert settings["layout_profile"]["value"] == "cfet_sram"
    assert settings["routing_layers"]["value"] == ["M0", "M1"]
    assert settings["eol_c2c_rule"]["value"] == {"M0": 82, "M1": 80, "M2": 82}


# -- export --------------------------------------------------------------------


@pytest.mark.parametrize(
    "flavor,top,bottom", [("n31p31_lvt", (26, 57), (26, 57)), ("n31p13_svt", (26, 57), (35, 48))]
)
def test_export_draws_the_stack(example, flavor, top, bottom):
    layout = db.Layout()
    layout.read(str(example / flavor / "cpcell.gds"))
    name = f"cfet_sram_6t_{flavor}"
    box = lambda layer, datatype=0: boxes(layout, name, layer, datatype)  # noqa: E731
    centres = lambda layer: [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b in box(layer)]  # noqa: E731

    assert box("BOUNDARY", 250) == [(0, 0, 210, 120)]
    assert box("SVT") == ([(0, 0, 210, 120)] if flavor.endswith("svt") else [])
    # Four NMOS over two PMOS: the bottom sheets end inside the access
    # gates, which stay live for the top tier (a per-tier split gate).
    assert box("ACT_T") == [(0, top[0], 210, top[1])]
    assert box("ACT_B") == [(42, bottom[0], 168, bottom[1])]
    assert box("DUMMY_B") == [(x - 7, *bottom)[:2] + (x + 7, bottom[1]) for x in (42, 168)]
    assert box("DUMMY_T") == []
    assert box("DUMMY") == [(-7, 0, 7, 120), (203, 0, 217, 120)]
    # Tier-aware contacts: top tier on track B, bottom tier by a deep via on
    # C or D under an extended bar, storage nodes merged across the tiers.
    assert centres("VSD") == [(21, 42), (189, 42)]
    assert centres("VMERGE") == [(63, 42), (147, 42)]
    deep = box("VSDB")
    assert [(b[0] + b[2]) / 2 for b in deep] == [63, 147]
    assert {(b[1] + b[3]) / 2 for b in deep} == {72, 96}
    bars = {(b[0] + b[2]) / 2: b for b in box("SDCON_B")}
    for via in deep:
        assert bars[(via[0] + via[2]) / 2][3] == via[3] + 4
    assert centres("VBPRT") == [(105, 10.5)] and centres("VBPR") == [(105, 109.5)]
    gate_contacts = centres("VG")
    assert sorted(x for x, _ in gate_contacts) == [42, 84, 126, 168]
    assert {y for x, y in gate_contacts if x in (42, 168)} == {14}
    assert {y for x, y in gate_contacts if x in (84, 126)} == {72, 96}
    # Array contract: wordline through on track A, bitlines through on M1,
    # nothing else on M1.
    assert (0, 8, 210, 20) in box("M0")
    assert box("M1") == [(14, 0, 28, 120), (182, 0, 196, 120)]
    assert labels(layout, name) == {(20, "WL"), (25, "BL"), (25, "BLN"), (8, "vdd"), (8, "vss")}


def test_dummy_bitcell_ties_the_wordline_to_vss(example):
    layout = db.Layout()
    layout.read(str(example / "n31p31_lvt/cpcell.gds"))
    name = "cfet_sram_6t_dummy_n31p31_lvt"
    # A VSD on track A, where the VSS rail contact passes under the wordline.
    assert set(boxes(layout, name, "VSD")) - set(boxes(layout, "cfet_sram_6t_n31p31_lvt", "VSD")) == {
        (98.5, 8, 111.5, 20)
    }
    assert labels(layout, name) == {(25, "BL"), (25, "BLN"), (8, "vdd"), (8, "vss")}
    netlist = (example / "n31p31_lvt/cpcell.cdl").read_text()
    assert ".subckt cfet_sram_6t_n31p31_lvt WL BL BLN vdd vss" in netlist
    assert ".subckt cfet_sram_6t_dummy_n31p31_lvt BL BLN vdd vss" in netlist
    assert "MPGLS0 Q WL BL vss nmos_lvt W=0.031u L=0.014u M=1" in netlist
    assert "MPGLS0 Q vss BL vss nmos_lvt W=0.031u L=0.014u M=1" in netlist
    assert "MPULS0 vdd QB Q vdd pmos_lvt W=0.031u L=0.014u M=1" in netlist
    mixed = (example / "n31p13_svt/cpcell.cdl").read_text()
    assert "nmos_svt W=0.031u" in mixed and "pmos_svt W=0.013u" in mixed


def test_export_splits_the_gate_in_either_tier(pmos_access, tmp_path):
    _, result = pmos_access
    gds, cdl = tmp_path / "cell.gds", tmp_path / "cell.cdl"
    with patch.object(sys, "argv", [
        "gds_CFET_SH", "--result_file", str(result), "--subckt_name", "pg",
        "--gds_file", str(gds), "--top_sheet", "13", "--cdl_file", str(cdl),
    ]):
        export_main()
    layout = db.Layout()
    layout.read(str(gds))
    assert boxes(layout, "pg", "ACT_T") == [(42, 35, 168, 48)]
    assert boxes(layout, "pg", "ACT_B") == [(0, 26, 210, 57)]
    assert boxes(layout, "pg", "DUMMY_T") == [(35, 35, 49, 48), (161, 35, 175, 48)]
    assert boxes(layout, "pg", "DUMMY_B") == []
    assert boxes(layout, "pg", "VSD") == []
    assert [(b[0] + b[2]) / 2 for b in boxes(layout, "pg", "VSDB")] == [21, 63, 147, 189]
    assert "MPGLS0 Q WL BL vdd pmos_lvt W=0.031u L=0.014u M=1" in cdl.read_text()
    assert "MPDLS0 vss QB Q vss nmos_lvt W=0.013u L=0.014u M=1" in cdl.read_text()


def test_export_rejects_results_it_cannot_draw(bitcell, tmp_path):
    _, result = bitcell
    text = result.read_text()

    def export(pattern=None, replacement=None, **options):
        edited = tmp_path / "edited.res"
        changed, count = re.subn(pattern, replacement, text, flags=re.M) if pattern else (text, 1)
        assert count == 1
        edited.write_text(changed)
        return CFETLayout(edited, "cell", tmp_path / "out.gds", **options)

    route = r"^{0}(\s+)(\d+)\.0(\s+){1}\.0(\s+{3}\s+=>\s+){2}(\s+)\2\.0"
    with pytest.raises(ValueError, match="needs a cfet_sram result"):
        export(r"(LAYOUT_PROFILE\s+)cfet_sram", r"\1gt2n_sram")
    with pytest.raises(ValueError, match="track B lies over the sheets"):
        # Move Q's gate contact from track C or D onto the sheets.
        export(route.format(PC, Q_GATE, M0, "Q"), rf"{PC}\g<1>{B}.0\g<3>{Q_GATE}.0\g<4>{M0}\g<5>{B}.0")
    with pytest.raises(ValueError, match="mirrored abutment needs"):
        # Stretch Q's M0 to the left cell edge without making it a port.
        export(rf"^{M0}(\s+\d+\.0\s+){Q_COL}\.0(\s+Q\s+=>\s+{M0}\s)", rf"{M0}\g<1>0.0\g<2>")
    with pytest.raises(ValueError, match="no M0 on track A over a VSS contact"):
        export(ties={"BL": "VSS"})
    with pytest.raises(ValueError, match="ties maps signal I/O nets"):
        export(ties={"WL": "VDD"})
    with pytest.raises(ValueError, match="13 or 31 nm"):
        export(top_sheet=20)
    assert not (tmp_path / "out.gds").exists()
    export()
    assert (tmp_path / "out.gds").exists()
