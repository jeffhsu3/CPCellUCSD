"""Export CPCell ``cfet_sram`` results as GT2N-derived CFET geometry.

The CFET stacks the NMOS tier (ACT_T) over the PMOS tier (ACT_B) under shared
gates in one 120 nm row.  Layer numbers and dimensions follow
``chipforge_cfet.tech`` and its ``decks/cfet.lydrc``; that project's DRC and
transistor LVS decks are the signoff for this output, not this module.

How the solver's two-band result maps onto the stack:

* NMOS placements are the top tier, PMOS placements the bottom tier.
* A contact on a source/drain column is a VSD on track B (top tier) or a VSDB
  on track C or D (bottom tier; its SDCON_B bar is extended up to the track).
* Tiers carrying one net at one column are joined by a VMERGE.
* A gate with a device in one tier only gets that device's net; the other
  tier's sheets, if they reach it, end inside a DUMMY_B/DUMMY_T tier dummy.
* VSS and VDD never route: a top contact drops to the bottom-edge rail
  (VBPRT), a bottom contact rises to the top-edge rail (VBPR).

Input coordinates are the solver's doubled nanometres.
"""

import argparse
import math
from pathlib import Path

import klayout.db as pya

from cpcell.gds.result import parse_boundary_ports, parse_result
from cpcell.tech.cfet_sram import (
    END_EXTENSION_NM,
    END_SPACING_NM,
    ROW_HEIGHT_NM,
    TRACKS_NM,
)


LAYERS = {
    "GATE": 3,
    "DUMMY": 4,
    "GCUT": 5,
    "BPR": 8,
    "VBPR": 9,
    "SDCON": 10,
    "VSD": 11,
    "VG": 12,
    "M0": 20,
    "V0": 22,
    "M1": 25,
    "ELVT": 94,
    "ULVT": 95,
    "SVT": 96,
    "HVT": 97,
    "ACT_B": 100,
    "ACT_T": 101,
    "DUMMY_B": 102,
    "DUMMY_T": 103,
    "SDCON_B": 110,
    "VBPRT": 112,
    "VSDB": 113,
    "VMERGE": 114,
    "BOUNDARY": 235,
}
VT_FLAVORS = ("lvt", "elvt", "ulvt", "svt", "hvt")
SHEET_BAND = {13: (35, 48), 31: (26, 57)}  # row-local y of the nanosheets
CPP = 42
TRACK_A, TRACK_B, TRACK_C, TRACK_D = TRACKS_NM
TIERS = {"top": ("ACT_T", "DUMMY_T", "VSS"), "bottom": ("ACT_B", "DUMMY_B", "VDD")}
SD_EXTENSION = 5  # contact bar past the sheets
RAIL_CONTACT_END = 5  # rail contacts stop this far from the row edge
RAIL_VIA_HEIGHT = 11
VSDB_ENCLOSURE = 4  # SDCON_B past a VSDB


class CFETLayout:
    """Write one CFET cell, preserving other cells of an existing library.

    ``top_sheet``/``bottom_sheet`` are the physical nanosheet widths (13 or
    31 nm) of the NMOS and PMOS tiers, independent of the abstract device
    width the solver places.  ``ties`` maps a signal net to ``"VSS"`` to draw
    a variant with that net strapped to the rail (the dummy bitcell of an
    array edge row); a tied net has no pin.  Geometry is in nm on a 0.5 nm
    grid.
    """

    DBU = 0.0005
    SOLVER_RESCALE = 2.0

    def __init__(
        self,
        result_file,
        subckt_name,
        gds_file,
        top_sheet=31,
        bottom_sheet=31,
        vt="lvt",
        ties=None,
    ):
        for sheet in (top_sheet, bottom_sheet):
            if sheet not in SHEET_BAND:
                raise ValueError("CFET sheet widths must be 13 or 31 nm")
        if vt not in VT_FLAVORS:
            raise ValueError(f"Unsupported CFET VT flavor: {vt}")
        if not subckt_name or len(subckt_name.encode("ascii")) > 32:
            raise ValueError("GDS cell names must contain 1–32 ASCII characters")
        self.result_file = result_file
        self.subckt_name = subckt_name
        self.sheets = {"top": top_sheet, "bottom": bottom_sheet}
        self.bands = {tier: SHEET_BAND[sheet] for tier, sheet in self.sheets.items()}
        self.vt = vt
        self.ties = dict(ties or {})
        (
            self.tech_data,
            self.pmos_transistor_data,
            self.nmos_transistor_data,
            self.metal_data,
        ) = parse_result(result_file)
        self.boundary_ports = parse_boundary_ports(result_file)
        if self.tech_data.layout_profile != "cfet_sram":
            raise ValueError(
                f"The CFET exporter needs a cfet_sram result, got {self.tech_data.layout_profile}"
            )
        self.width = self.tech_data.col * CPP
        self.height = ROW_HEIGHT_NM
        self._validate_result()

        # Generate in isolation: a failed export cannot damage an existing
        # library.
        self.layout = pya.Layout()
        self.layout.dbu = self.DBU
        self.cell = self.layout.create_cell(subckt_name)
        self.draw()
        self.save(gds_file)

    # -- result checks -------------------------------------------------------

    def _validate_result(self):
        expected = {
            "track": 4,
            "cp_pitch": 42,
            "m0_pitch": 24,
            "m1_pitch": 42,
            "cp_width": 14,
            "m0_width": 12,
            "m1_width": 14,
        }
        for field, value in expected.items():
            actual = getattr(self.tech_data, field)
            if not math.isclose(actual, value):
                raise ValueError(
                    f"CFET requires {field}={value}, got {actual}; "
                    "solve with examples/cfet_sram/reference.layer"
                )
        if self.tech_data.col < 2:
            raise ValueError("CFET requires at least two CPP columns")

        self.gates = {"top": {}, "bottom": {}}
        self.terminals = {"top": {}, "bottom": {}}
        for tier, transistors, row in (
            ("top", self.nmos_transistor_data, 0),
            ("bottom", self.pmos_transistor_data, 96),
        ):
            rail = TIERS[tier][2]
            for tran in transistors:
                if tran.y != row or tran.width != 84 or tran.height != 48:
                    raise ValueError(
                        f"Unsupported placement for {tran.name}: expected one solver finger in the {tier} tier"
                    )
                left = tran.x / self.SOLVER_RESCALE
                gate = left + 21
                if left < 21 or left + 63 > self.width or gate % CPP != 0:
                    raise ValueError(f"Transistor {tran.name} is outside the CFET gate grid")
                if gate in self.gates[tier]:
                    raise ValueError(f"Overlapping {tier}-tier transistors at gate x={gate}")
                self.gates[tier][gate] = tran.gate_net
                left_net, right_net = (
                    (tran.drain_net, tran.source_net)
                    if tran.flip
                    else (tran.source_net, tran.drain_net)
                )
                for x, net in ((left, left_net), (left + 42, right_net)):
                    if self.terminals[tier].setdefault(x, net) != net:
                        raise ValueError(
                            f"Conflicting {tier}-tier diffusion nets at x={x}: "
                            f"{self.terminals[tier][x]}, {net}"
                        )
                    if self._is_power(net) and net.upper() != rail:
                        raise ValueError(
                            f"The {tier} tier reaches the {rail} rail only; {tran.name} connects to {net}"
                        )
        for x in self.gates["top"].keys() & self.gates["bottom"].keys():
            if self.gates["top"][x] != self.gates["bottom"][x]:
                raise ValueError(
                    f"Stacked devices at gate x={x} need one gate net, got "
                    f"{self.gates['top'][x]} and {self.gates['bottom'][x]}"
                )
        for net, rail in self.ties.items():
            if rail != "VSS" or net not in self.tech_data.io_pins:
                raise ValueError("ties maps signal I/O nets to 'VSS'")

        for metal in self.metal_data:
            a, b = metal.metal_0, metal.metal_1
            if not (0 <= a <= b <= 2 and b - a <= 1):
                raise ValueError(f"cfet_sram routes on PC, M0 and M1 only: {metal}")
            x0, y0, x1, y1 = self._route_coords(metal)
            if any(y not in TRACKS_NM for y in (y0, y1)):
                raise ValueError(f"Route is off the CFET track grid: {metal}")
            if not (0 <= x0 <= self.width and 0 <= x1 <= self.width):
                raise ValueError(f"Route outside the cell: {metal}")
            if a != b and (x0 != x1 or y0 != y1):
                raise ValueError(f"Via endpoints must coincide: {metal}")
            if a == b and ((a in (0, 2) and x0 != x1) or (a == 1 and y0 != y1)):
                raise ValueError(f"Route has an unsupported direction: {metal}")
            if a != 0:
                continue
            # PC edges and contacts are drawn as gates, contact bars, VMERGE
            # and contact vias; check that the device behind each one exists.
            rows = [y for y in TRACKS_NM if min(y0, y1) <= y <= max(y0, y1)]
            if x0 % CPP == 0:
                if metal.net not in (self.gates["top"].get(x0), self.gates["bottom"].get(x0)):
                    raise ValueError(f"No gate on this net for route: {metal}")
                if b == 1 and y0 == TRACK_B:
                    raise ValueError(f"A gate contact on track B lies over the sheets: {metal}")
            else:
                for y in rows:
                    if self.terminals[self._tier(y)].get(x0) != metal.net:
                        raise ValueError(f"No matching device terminal for route: {metal}")
                if b == 1 and y0 == TRACK_A:
                    raise ValueError(f"A top-tier contact reaches M0 on track B only: {metal}")

    @staticmethod
    def _is_power(net):
        return net.upper() in ("VDD", "VSS")

    @staticmethod
    def _tier(y):
        """Tier whose contact a source/drain PC node at track ``y`` belongs to."""
        return "top" if y in (TRACK_A, TRACK_B) else "bottom"

    def _route_coords(self, metal):
        return (
            metal.col_0 / self.SOLVER_RESCALE,
            metal.row_0 / self.SOLVER_RESCALE,
            metal.col_1 / self.SOLVER_RESCALE,
            metal.row_1 / self.SOLVER_RESCALE,
        )

    # -- primitives ----------------------------------------------------------

    def _box(self, layer, x0, y0, x1, y1, datatype=0):
        if x1 <= x0 or y1 <= y0:
            raise ValueError(f"Invalid {layer} rectangle: {(x0, y0, x1, y1)}")
        coords = [v / (1000 * self.DBU) for v in (x0, y0, x1, y1)]
        if any(not math.isclose(v, round(v), abs_tol=1e-8) for v in coords):
            raise ValueError(f"{layer} rectangle is off the 0.5 nm manufacturing grid")
        box = pya.Box(*(round(v) for v in coords))
        self.cell.shapes(self.layout.layer(LAYERS[layer], datatype)).insert(box)
        return box

    def _pin(self, layer, net, box):
        # Pin-purpose rectangle and text on datatype 251, as GT2N draws them.
        shapes = self.cell.shapes(self.layout.layer(LAYERS[layer], 251))
        shapes.insert(box)
        center = box.center()
        shapes.insert(pya.Text(net, pya.Trans(center.x, center.y)))

    def _region(self, layer):
        return pya.Region(self.cell.shapes(self.layout.layer(LAYERS[layer], 0))).merged()

    def _units(self, nm):
        return round(nm / (1000 * self.DBU))

    def _metal(self, layer, net, x0, y0, x1, y1):
        box = self._box(layer, max(0, x0), y0, min(self.width, x1), y1)
        self.route_regions.setdefault((layer, net), pya.Region()).insert(box)

    def _track(self, layer, x, y, half_width):
        self._box(layer, x - half_width, y - 6, x + half_width, y + 6)

    # -- drawing -------------------------------------------------------------

    def draw(self):
        w, h = self.width, self.height
        self._box("BOUNDARY", 0, 0, w, h, datatype=250)
        if self.vt != "lvt":
            self._box(self.vt.upper(), 0, 0, w, h)
        for net, y in (("vss", 0), ("vdd", h)):
            self._pin("BPR", net, self._box("BPR", 0, y - 16, w, y + 16))
            self._box("GCUT", -7, y - 5, w + 7, y + 5)

        self._draw_devices()
        self._draw_contacts()
        self.route_regions = {}
        self._draw_routes()
        self._draw_boundary_ports()
        self._draw_ties()
        self._draw_pins()
        self._validate_geometry()
        # Join shared diffusions and the overlapping pieces of each wire.
        for layer in ("ACT_T", "ACT_B", "M0", "M1"):
            shapes = self.cell.shapes(self.layout.layer(LAYERS[layer], 0))
            region = pya.Region(shapes).merged()
            shapes.clear()
            shapes.insert(region)

    def _draw_devices(self):
        for tier, (act, _, _) in TIERS.items():
            lo, hi = self.bands[tier]
            for gate in self.gates[tier]:
                self._box(act, gate - CPP, lo, gate + CPP, hi)
        for i in range(self.tech_data.col + 1):
            x = i * CPP
            self._box("GATE", x - 7, 0, x + 7, self.height)
            live = [tier for tier in TIERS if x in self.gates[tier]]
            if not live:
                # Cell edges and diffusion breaks: inactive in both tiers.
                self._box("DUMMY", x - 7, 0, x + 7, self.height)
                continue
            for tier, (_, dummy, _) in TIERS.items():
                # Split gate: this tier's sheets end here under a live gate
                # of the other tier.
                reaches = x - CPP in self.gates[tier] or x + CPP in self.gates[tier]
                if tier not in live and reaches:
                    lo, hi = self.bands[tier]
                    self._box(dummy, x - 7, lo, x + 7, hi)

    def _draw_contacts(self):
        vsdb_top = {}  # x -> top of the highest VSDB on that bottom contact
        for metal in self.metal_data:
            x, y, _, _ = self._route_coords(metal)
            if (metal.metal_0, metal.metal_1) == (0, 1) and x % CPP and y in (TRACK_C, TRACK_D):
                vsdb_top[x] = max(vsdb_top.get(x, 0), y + 6 + VSDB_ENCLOSURE)
        for x, net in self.terminals["top"].items():
            lo, hi = self.bands["top"]
            if self._is_power(net):
                lo = RAIL_CONTACT_END
                self._box("VBPRT", x - 8, lo, x + 8, lo + RAIL_VIA_HEIGHT)
            else:
                lo -= SD_EXTENSION
            self._box("SDCON", x - 8, lo, x + 8, hi + SD_EXTENSION)
        for x, net in self.terminals["bottom"].items():
            lo, hi = self.bands["bottom"]
            if self._is_power(net):
                top = self.height - RAIL_CONTACT_END
                self._box("VBPR", x - 8, top - RAIL_VIA_HEIGHT, x + 8, top)
            else:
                top = max(hi + SD_EXTENSION, vsdb_top.get(x, 0))
            self._box("SDCON_B", x - 8, lo - SD_EXTENSION, x + 8, top)
            if not self._is_power(net) and self.terminals["top"].get(x) == net:
                # The solver treats stacked same-net terminals as one node.
                self._track("VMERGE", x, TRACK_B, 8)

    def _draw_routes(self):
        m0_end, m1_end = END_EXTENSION_NM["M0"], END_EXTENSION_NM["M1"]
        for metal in self.metal_data:
            a, b = metal.metal_0, metal.metal_1
            x0, y0, x1, y1 = self._route_coords(metal)
            if a == b == 0:
                continue
            if a != b:
                if a == 0 and x0 % CPP == 0:
                    self._track("VG", x0, y0, 7)
                elif a == 0:
                    self._track("VSD" if y0 == TRACK_B else "VSDB", x0, y0, 6.5)
                else:
                    self._track("V0", x0, y0, 7)
                    self._metal("M1", metal.net, x0 - 7, y0 - m1_end, x0 + 7, y0 + m1_end)
                # Every via needs an M0 landing, including via-only nodes.
                self._metal("M0", metal.net, x0 - m0_end, y0 - 6, x0 + m0_end, y0 + 6)
            elif a == 1:
                self._metal("M0", metal.net, min(x0, x1) - m0_end, y0 - 6, max(x0, x1) + m0_end, y0 + 6)
            else:
                self._metal("M1", metal.net, x0 - 7, min(y0, y1) - m1_end, x0 + 7, max(y0, y1) + m1_end)

    def _draw_boundary_ports(self):
        for port in self.boundary_ports:
            layer, net, side = port["layer"], port["net"], port["side"]
            row, col = port["row"], port["col"]
            index = {"M0": 1, "M1": 2}.get(layer)
            if index is None:
                raise ValueError(f"Boundary port {port['name']} is on an unsupported layer")
            # The attachment must be on a route of this net, including via
            # endpoints and points inside merged wire segments.
            connected = any(
                metal.net == net
                and index in (metal.metal_0, metal.metal_1)
                and min(metal.row_0, metal.row_1) <= row <= max(metal.row_0, metal.row_1)
                and min(metal.col_0, metal.col_1) <= col <= max(metal.col_0, metal.col_1)
                for metal in self.metal_data
            )
            if net not in self.tech_data.io_pins or not connected:
                raise ValueError(f"Boundary port {port['name']} is not attached to a routed signal I/O net")
            x, y = col / self.SOLVER_RESCALE, row / self.SOLVER_RESCALE
            if side in ("top", "bottom"):
                if y != (max(TRACKS_NM) if side == "top" else min(TRACKS_NM)):
                    raise ValueError(f"Boundary port {port['name']} must attach at the outer routing row")
                self._metal(layer, net, x - 7, y if side == "top" else 0, x + 7, self.height if side == "top" else y)
            elif side == "left":
                if col != 0:
                    raise ValueError(f"Boundary port {port['name']} must attach at the left routing edge")
                self._metal(layer, net, 0, y - 6, END_EXTENSION_NM["M0"], y + 6)
            else:
                self._metal(layer, net, min(x, self.width - END_EXTENSION_NM["M0"]), y - 6, self.width, y + 6)

    def _draw_ties(self):
        """Strap each tied net to VSS: a VSD on track A, where the top tier's
        rail contact passes under the net's M0."""
        for net in self.ties:
            reach = pya.Region(
                pya.Box(-self._units(6.5 + 4), -self._units(6), self._units(6.5 + 4), self._units(6))
            )
            wire = self.route_regions.get(("M0", net), pya.Region()).merged()
            sites = [
                x
                for x, rail in sorted(self.terminals["top"].items())
                if self._is_power(rail)
                and (reach.moved(self._units(x), self._units(TRACK_A)) - wire).is_empty()
            ]
            if not sites:
                raise ValueError(f"{net} has no M0 on track A over a VSS contact to tie it to the rail")
            self._track("VSD", sites[len(sites) // 2], TRACK_A, 6.5)

    def _draw_pins(self):
        """One pin per boundary-port wire; nets without ports pin all their
        metal on the highest layer they use."""
        edges = {"left": 0, "right": self.width, "bottom": 0, "top": self.height}
        for net in self.tech_data.io_pins:
            if net in self.ties:
                continue
            ports = [port for port in self.boundary_ports if port["net"] == net]
            layers = {port["layer"] for port in ports} or {
                max(layer for layer, name in self.route_regions if name == net)
            }
            for layer in sorted(layers):
                for polygon in self.route_regions[layer, net].merged().each():
                    box = polygon.bbox()
                    at_edge = any(
                        port["layer"] == layer
                        and self._units(edges[port["side"]])
                        == getattr(box, port["side"])
                        for port in ports
                    )
                    if at_edge or not ports:
                        self._pin(layer, net, box)

    # -- geometry checks -------------------------------------------------------

    def _validate_geometry(self):
        """Reject geometry the abstract grid cannot rule out, before writing."""
        for layer in ("M0", "M1"):
            nets = [
                (net, region.merged())
                for (name, net), region in self.route_regions.items()
                if name == layer
            ]
            for i, (net, region) in enumerate(nets):
                for other_net, other in nets[i + 1 :]:
                    if not region.interacting(other).is_empty():
                        raise ValueError(
                            f"CFET {layer} geometry would short {net} and {other_net}; revise the routing constraints"
                        )
        # Array abutment: metal that is not a port keeps half the same-track
        # spacing to the edges it faces, so mirrored neighbours stay legal.
        ports = {(port["layer"], port["net"], port["side"]) for port in self.boundary_ports}
        for (layer, net), region in self.route_regions.items():
            sides = ("left", "right") if layer == "M0" else ("bottom", "top")
            limit = self._units(self.width if layer == "M0" else self.height)
            clearance = END_SPACING_NM[layer] / 2
            for polygon in region.merged().each():
                box = polygon.bbox()
                low, high = (box.left, box.right) if layer == "M0" else (box.bottom, box.top)
                for side, gap in zip(sides, (low, limit - high)):
                    if gap == 0 and (layer, net, side) in ports:
                        continue
                    if gap < self._units(clearance):
                        raise ValueError(
                            f"{net} {layer} is {gap * 1000 * self.DBU:g} nm from the {side} edge; "
                            f"mirrored abutment needs {clearance:g} nm or a boundary port"
                        )

        vg = self._region("VG")
        if not (vg - self._region("GATE")).is_empty():
            raise ValueError("CFET VG must lie completely inside GATE")
        if not vg.interacting(self._region("GCUT") + self._region("DUMMY")).is_empty():
            raise ValueError("CFET VG must not touch GCUT or a full DUMMY gate")
        act = self._region("ACT_T") + self._region("ACT_B")
        if not (vg.sized(0, self._units(6), 2) & act).is_empty():
            raise ValueError("CFET VG must clear the sheets by 6 nm vertically")
        vsdb = self._region("VSDB")
        if not (vsdb.sized(self._units(6)) & self._region("ACT_T")).is_empty():
            raise ValueError("CFET VSDB must clear the top-tier sheets by 6 nm")
        if not (vsdb.sized(self._units(4)) & self._region("SDCON")).is_empty():
            raise ValueError("CFET VSDB must clear the top-tier contacts by 4 nm")

    # -- outputs ---------------------------------------------------------------

    def pins(self):
        """Subcircuit pins: untied I/O nets in netlist order, then the rails."""
        return [net for net in self.tech_data.io_pins if net not in self.ties] + ["vdd", "vss"]

    def schematic(self):
        """Physical CDL of the drawn cell, for the CFET transistor LVS deck."""

        def node(net):
            net = self.ties.get(net, net)
            return net.lower() if self._is_power(net) else net

        lines = [f".subckt {self.subckt_name} {' '.join(self.pins())}"]
        for tier, transistors in (
            ("top", self.nmos_transistor_data),
            ("bottom", self.pmos_transistor_data),
        ):
            kind, bulk = ("nmos", "vss") if tier == "top" else ("pmos", "vdd")
            for tran in transistors:
                nets = " ".join(node(n) for n in (tran.drain_net, tran.gate_net, tran.source_net))
                lines.append(
                    f"{tran.name} {nets} {bulk} {kind}_{self.vt} "
                    f"W={self.sheets[tier] / 1000:g}u L=0.014u M=1"
                )
        lines.append(f".ends {self.subckt_name}")
        return "\n".join(lines) + "\n"

    def save(self, filename):
        path = Path(filename)
        if path.exists():
            library = pya.Layout()
            library.read(str(path))
            boundary = library.find_layer(LAYERS["BOUNDARY"], 250)
            cfet = library.find_layer(LAYERS["ACT_T"], 0)
            if boundary is None or cfet is None:
                raise ValueError("Existing GDS is not a CFET library (missing prBoundary 235/250 or ACT_T 101/0)")
            # Require a DBU that exactly represents this backend's half-nm grid.
            ratio = self.DBU / library.dbu
            if not math.isclose(ratio, round(ratio)) or ratio < 1:
                raise ValueError("Existing GDS DBU cannot represent the CFET 0.5 nm grid")
            target = library.cell(self.subckt_name)
            if target is None:
                target = library.create_cell(self.subckt_name)
            else:
                target.clear()
            target.copy_tree(self.cell)
            self.layout, self.cell = library, target
        path.parent.mkdir(parents=True, exist_ok=True)
        self.layout.write(str(path))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--result_file", required=True)
    parser.add_argument("--subckt_name", required=True)
    parser.add_argument("--gds_file", required=True)
    parser.add_argument("--top_sheet", type=int, choices=sorted(SHEET_BAND), default=31)
    parser.add_argument("--bottom_sheet", type=int, choices=sorted(SHEET_BAND), default=31)
    parser.add_argument("--vt", choices=VT_FLAVORS, default="lvt")
    parser.add_argument("--tie", action="append", default=[], metavar="NET", help="strap this signal net to VSS (repeatable)")
    parser.add_argument("--cdl_file", help="also write the physical CDL here")
    args = parser.parse_args()
    try:
        layout = CFETLayout(
            args.result_file,
            args.subckt_name,
            args.gds_file,
            top_sheet=args.top_sheet,
            bottom_sheet=args.bottom_sheet,
            vt=args.vt,
            ties={net: "VSS" for net in args.tie},
        )
        if args.cdl_file:
            Path(args.cdl_file).write_text(layout.schematic())
    except (ValueError, KeyError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
