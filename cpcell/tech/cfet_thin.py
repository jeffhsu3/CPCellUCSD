"""GT2N-derived CFET thin-cell technology adapter.

Two bands of stacked devices under two gates: each band is an NMOS tier over
a PMOS tier, band 1 above band 0 and mirrored about the cell's middle.  The
adapter builds the devices and their intrinsic conductors from a fixed
band/slot placement and offers BandRouter the legal contact sites; no metal
routes come from it.  Dimensions and layers follow ``chipforge_cfet``, whose
DRC and LVS decks are the signoff for the result.

What the CFET changes from the planar ``gt2n_thin`` adapter:

* Tier-aware contacts.  A top-tier source/drain bar takes a VSD; a bottom-tier
  bar takes a VSDB, a deep via that must clear the top tier's sheets and bars.
  Stacked bars on one signal net are one conductor, joined by a VMERGE.  VSS
  drops from a top bar to the rail on the cell edge.  VDD rises from a bottom
  bar to M1 on the shared edge column (``supply="frontside"``, the default),
  which is fixed metal the routes must clear, or to a rail through the middle
  of the cell (``"backside"``).
* Split gates.  Stacked devices share their gate.  A tier with one device in
  a band ends under the other gate, inside a tier dummy (DUMMY_T/DUMMY_B).
* Gate cuts inside the cell.  Slot 0's gate is cut just above band 0 and slot
  1's just below band 1, wherever the two bands put different nets on it; a
  gate is cut at the top or bottom edge unless its net is a cell I/O, which
  the mirrored neighbour shares.  Conductors are what the cuts leave.
* Abutment.  The cell tiles mirrored in both directions, so a routing node on
  an edge belongs to a net with a boundary port there.
"""

from collections import defaultdict
from itertools import pairwise

import klayout.db as db

from cpcell.core.band_router import BandRouter, RouteEdge, Shape, close_boxes
from cpcell.tech import gt2n_thin
from cpcell.tech.gt2n_thin import box, canonical_net, region

FORMAT = "cpcell.cfet_bands.v1"
WIDTH = 84
GATES = (21, 63)
SHEETS = (13, 31)
VT_FLAVORS = ("lvt", "elvt", "ulvt", "svt", "hvt")
SUPPLIES = ("frontside", "backside")  # the first is the default
# Device model -> (tier, the rail its tier reaches, sheet layer, tier dummy).
TIERS = {
    "nmos": ("top", "vss", "ACT_T", "DUMMY_T"),
    "pmos": ("bottom", "vdd", "ACT_B", "DUMMY_B"),
}
RAILS = {tier: rail for tier, rail, _, _ in TIERS.values()}
RAIL_PITCH = 120  # BPR.2: 88 nm between 32 nm rails
# Half-nm, as BandRouter measures: the deck's M0.3-5, M1.3-5 and V0.6.
SPACING = {
    "M0": dict(horizontal=34, vertical=24, corner=30),
    "M1": dict(horizontal=28, vertical=40, corner=32),
    "V0": dict(horizontal=28, vertical=28, corner=36),
}


def bitcell_name(top_width, bottom_width, vt="lvt", supply="frontside"):
    """The name ``chipforge_cfet.cells.sram_6t_thin`` gives its hand-drawn cell."""
    fs = "fs_" if supply == "frontside" else ""
    return f"cfet_sram_6t_thin_{fs}n{top_width}p{bottom_width}_{vt}"


def design_from_circuit(
    circuit, settings, top_width, bottom_width, vt="lvt", supply="frontside", name=None
):
    """``gt2n_thin``'s design with the CFET's flavor: ``n_width``/``p_width``
    are the sheet widths of the top (NMOS) and bottom (PMOS) tiers.  The cell
    is named ``name``, by default as the bitcell of that flavor and supply."""
    design = gt2n_thin.design_from_circuit(circuit, settings, top_width, bottom_width)
    name = name or bitcell_name(top_width, bottom_width, vt, supply)
    return {**design, "vt": vt, "supply": supply, "name": name}


class CfetThinProblem:
    """Fixed two-gate, two-band CFET cell; routing is optimized."""

    def __init__(self, design):
        self.design = design
        self.widths = {"top": design["n_width"], "bottom": design["p_width"]}
        if any(type(w) is not int or w not in SHEETS for w in self.widths.values()):
            raise ValueError("Thin sheets must be 13 or 31 nm")
        self.vt, self.supply = design["vt"], design["supply"]
        if self.vt not in VT_FLAVORS:
            raise ValueError(f"Unsupported CFET VT flavor: {self.vt}")
        if self.supply not in SUPPLIES:
            raise ValueError(f"Unsupported supply: {self.supply}")
        self.name = design["name"]
        if not self.name or len(self.name.encode("ascii")) > 32:
            raise ValueError("GDS cell names must contain 1-32 ASCII characters")
        self.width = WIDTH
        self.io = {canonical_net(pin) for pin in design["io_pins"]}
        self._stack()
        self.frame, self.fixed, self.supply_pins = [], [], []
        self.terminals = defaultdict(list)
        self.intrinsic = []
        self._placement()
        self._frame()
        self._gates()
        self._contacts()
        self.ports = self._ports()
        self.edges = []
        self._grid()
        self._access()
        self.router = BandRouter(
            self.edges, dict(self.terminals), self.ports, spacing=SPACING
        )

    def _stack(self):
        """Band 0 from the bottom edge up; band 1 is its mirror image.

        Over the band: 10 nm to the gate cut, the 10 nm cut, 1 nm so a gate
        contact does not touch it, then the strap track.  The straps of the
        two bands put their contacts in one column, 20 nm apart (SDCON.2).
        A backside VDD rail through the middle needs 120 nm to each edge rail.
        """
        widest = max(self.widths.values())
        low = 26  # BPR half width 16 + ACT.BPR.1 10
        self.local = {
            tier: (low + (widest - w) / 2, low + (widest + w) / 2)
            for tier, w in self.widths.items()
        }
        self.envelope = (low, low + widest)
        self.bitline = low + widest / 2
        self.cut = (self.envelope[1] + 10, self.envelope[1] + 20)
        self.strap = self.cut[1] + 7
        self.height = 2 * (self.strap + 6) + 20
        if self.supply == "backside":
            self.height = max(self.height, 2 * RAIL_PITCH)
        h = self.height
        self.rows = [0, self.bitline, self.strap, h - self.strap, h - self.bitline, h]
        self.xs, self.m1_xs = [0, 21, 42, 63, 84], [21, 42, 63]

    def _span(self, band, low, high):
        """A y range given for band 0, in band ``band``."""
        return (low, high) if band == 0 else (self.height - high, self.height - low)

    def _add(self, layer, x0, y0, x1, y1):
        shape = box(layer, x0, y0, x1, y1)
        self.frame.append(shape)
        return shape

    def _band(self, layer, band, x0, low, x1, high):
        """A frame shape given for band 0, drawn in band ``band``."""
        y0, y1 = self._span(band, low, high)
        return self._add(layer, x0, y0, x1, y1)

    def _placement(self):
        self.devices = self.design["devices"]
        self.gates, self.diffusion, self.active = {}, {}, set()
        names = set()
        for dev in self.devices:
            band, slot = dev["band"], dev["slot"]
            if (
                type(band) is not int
                or type(slot) is not int
                or band not in (0, 1)
                or slot not in (0, 1)
                or type(dev["flip"]) is not bool
            ):
                raise ValueError("Illegal fixed-band placement")
            if dev["model"] not in TIERS:
                raise ValueError(f"Unsupported device model: {dev['model']}")
            tier, rail = TIERS[dev["model"]][:2]
            if dev["name"] in names or (band, slot, tier) in self.active:
                raise ValueError("Overlapping or duplicated placement")
            names.add(dev["name"])
            self.active.add((band, slot, tier))
            if dev["b"] != rail:
                raise ValueError("Unsupported body connection")
            if self.gates.setdefault((band, slot), dev["g"]) != dev["g"]:
                raise ValueError("Stacked devices need one gate net")
            left, right = (dev["s"], dev["d"]) if dev["flip"] else (dev["d"], dev["s"])
            for x, net in ((42 * slot, left), (42 * (slot + 1), right)):
                if self.diffusion.setdefault((band, tier, x), net) != net:
                    raise ValueError("Adjacent devices disagree on shared diffusion")
        if len(self.gates) != 4:
            raise ValueError(
                "Thin profile requires a device at both gates of each band"
            )

    def _frame(self):
        h = self.height
        for x in GATES:  # past the edges to enclose shared gate contacts
            self._add("GATE", x - 7, -10, x + 7, h + 10)
        for tier, _, sheets, dummy in TIERS.values():
            low, high = self.local[tier]
            for band in (0, 1):
                slots = [s for s in (0, 1) if (band, s, tier) in self.active]
                for slot in slots:
                    gate = GATES[slot]
                    left, right = max(0, gate - 42), min(84, gate + 42)
                    self._band(sheets, band, left, low, right, high)
                if len(slots) == 1:  # the sheets end under the other gate
                    gate = GATES[1 - slots[0]]
                    self._band(dummy, band, gate - 7, low, gate + 7, high)
        for slot, band in ((0, 0), (1, 1)):
            if self.gates[0, slot] != self.gates[1, slot]:
                self._band(
                    "GCUT", band, 42 * slot, self.cut[0], 42 * slot + 42, self.cut[1]
                )
        for band, y in ((0, 0), (1, h)):
            for slot in (0, 1):
                if self.gates[band, slot] not in self.io:
                    x = 33 if slot else 9
                    self._add("GCUT", x, y - 5, x + 42, y + 5)
        if self.vt != "lvt":
            self._add(self.vt.upper(), 0, 0, 84, h)
        self.rails = [(0, "vss"), (h, "vss")]
        if self.supply == "backside":
            self.rails.insert(1, (h / 2, "vdd"))
        for y, _ in self.rails:
            self._add("BPR", 0, y - 16, 84, y + 16)
        self._add("BOUNDARY", 0, 0, 84, h)

    def _gates(self):
        poly = region(self.frame, "GATE") - region(self.frame, "GCUT")
        for polygon in poly.merged().each():
            nets = {
                net
                for (band, slot), net in self.gates.items()
                if polygon.inside(
                    db.Point(
                        2 * GATES[slot], int(sum(self._span(band, *self.envelope)))
                    )
                )
            }
            assert len(nets) <= 1, "a gate is cut wherever its bands differ"
            if nets:
                x = polygon.bbox().center().x
                self._terminal(nets.pop(), [("VG", db.Region(polygon))], x)

    def _contacts(self):
        """One bar per tier and column: rail taps, and signal conductors."""
        h = self.height
        columns = defaultdict(dict)
        for (band, tier, x), net in self.diffusion.items():
            columns[band, x][tier] = net
        reach = self.strap + 6  # a bar run into the gap, to the strap track
        for (band, x), nets in sorted(columns.items()):
            for tier, net in nets.items():
                if net in RAILS.values() and (net != RAILS[tier] or x not in (0, 84)):
                    raise ValueError(
                        f"The {tier} tier taps {RAILS[tier]} only, on a shared cell edge"
                    )
            signals = {t: n for t, n in nets.items() if n not in RAILS.values()}
            if len(set(signals.values())) > 1:
                raise ValueError("Stacked source/drains need one signal net")
            if x in (0, 84) and not set(signals.values()) <= self.io:
                # The mirrored neighbour shares this contact.
                raise ValueError("A signal on a shared cell edge must be a cell I/O")
            sites = []

            def bar(layer, via, low, high):
                shape = self._band(layer, band, x - 8, low, x + 8, high)
                if via:
                    sites.append((via, db.Region(db.Box(*shape.box))))

            if "top" in nets:
                low, high = self.local["top"]
                if nets["top"] == "vss":
                    bar("SDCON", None, 5, high + 5)
                    self._band("VBPRT", band, x - 8, 5, x + 8, 16)
                else:
                    bar("SDCON", "VSD", low - 5, reach if x == 42 else high + 5)
            if "bottom" in nets:
                low, high = self.local["bottom"]
                if nets["bottom"] != "vdd":
                    lone = x == 42 and "top" not in nets
                    bar("SDCON_B", "VSDB", low - 5, reach if lone else high + 5)
                elif self.supply == "backside":
                    bar("SDCON_B", None, low - 5, h / 2 - 5)
                    self._band("VBPR", band, x - 8, h / 2 - 16, x + 8, h / 2 - 5)
                else:
                    bar("SDCON_B", None, low - 5, reach)
                    self._vdd_column(
                        x, self._span(band, self.strap - 6, self.strap + 6)
                    )
            if len(signals) == 2:
                self._band(
                    "VMERGE", band, x - 8, self.bitline - 6, x + 8, self.bitline + 6
                )
            if signals:
                self._terminal(next(iter(signals.values())), sites, 2 * x)

    def _vdd_column(self, x, track):
        """Frontside VDD: a deep via, M0 landing and V0 on the bar, under an
        M1 line up the shared edge column."""
        self._add("VSDB", x - 6.5, track[0], x + 6.5, track[1])
        metal = [
            self._add("M0", x - 12, track[0], x + 12, track[1]),
            self._add("V0", x - 7, track[0], x + 7, track[1]),
            self._add("M1", x - 7, -10, x + 7, self.height + 10),
        ]
        self.fixed += metal
        self.supply_pins.append(("vdd", metal[-1]))

    def _terminal(self, net, sites, x):
        node = ("T", str(len(self.intrinsic)))
        self.intrinsic.append((node, net, sites, x))
        self.terminals[net].append(node)

    def _ports(self):
        ports = defaultdict(list)
        self.port_records = []
        names = set()
        for port in self.design["ports"]:
            if set(port) != {"name", "net", "side", "layer", "track"}:
                raise ValueError("Thin ports require name, net, side, layer, track")
            if (
                not isinstance(port["name"], str)
                or not port["name"]
                or port["name"] in names
            ):
                raise ValueError("Thin port names must be nonempty and unique")
            names.add(port["name"])
            if port["net"] not in self.io or port["net"] in RAILS.values():
                raise ValueError("Boundary port must be a signal I/O net")
            index, side = port["track"], port["side"]
            if port["layer"] == "M0" and side in ("left", "right"):
                if type(index) is not int or index not in range(len(self.rows)):
                    raise ValueError("Invalid M0 port track")
                node = (1, int(2 * self.rows[index]), 0 if side == "left" else 168)
            elif port["layer"] == "M1" and side in ("bottom", "top"):
                if type(index) is not int or index not in range(len(self.m1_xs)):
                    raise ValueError("Invalid M1 port track")
                node = (
                    2,
                    0 if side == "bottom" else 2 * self.height,
                    2 * self.m1_xs[index],
                )
            else:
                raise ValueError("Invalid thin port side/layer")
            if any(node == existing["node"] for existing in self.port_records):
                raise ValueError("Boundary ports cannot share a node")
            ports[port["net"]].append(node)
            self.port_records.append({**port, "node": node})
        return dict(ports)

    def _owners(self, node):
        """Nets that may use a grid node, or None for any.

        Metal on an edge runs on into the mirrored neighbour.  On the left
        and right edges that is sound for the net with a port at that very
        node; on the bottom and top edges for a net with a port on that
        edge, which the cells stacked there share.
        """
        if node[0] == "T":
            return None
        _, y, x = node
        owners = None
        for at_edge, side, exact in (
            (x == 0, "left", True),
            (x == 2 * WIDTH, "right", True),
            (y == 0, "bottom", False),
            (y == 2 * self.height, "top", False),
        ):
            if at_edge:
                nets = {
                    p["net"]
                    for p in self.port_records
                    if p["side"] == side and (not exact or p["node"] == node)
                }
                owners = nets if owners is None else owners & nets
        return owners

    def _offer(self, u, v, shapes, cost, owner=None):
        """Add a candidate unless fixed metal or an edge of the cell rules it
        out; on an edge, one copy per net allowed there."""
        if any(
            f.layer == s.layer and close_boxes(s.box, f.box, SPACING.get(s.layer, 0))
            for s in shapes
            for f in self.fixed
        ):
            return 0
        owners = [o for o in (self._owners(u), self._owners(v)) if o is not None]
        if not owners:
            self.edges.append(RouteEdge(u, v, shapes, cost, owner))
            return 1
        allowed = set.intersection(*owners)
        if owner is not None:
            allowed &= {owner}
        for net in sorted(allowed):
            self.edges.append(RouteEdge(u, v, shapes, cost, net))
        return len(allowed)

    def _grid(self):
        def node(layer, x, y):
            return (layer, int(2 * y), int(2 * x))

        for y in self.rows:
            for a, b in pairwise(self.xs):
                shape = box("M0", a - 12, y - 6, b + 12, y + 6)
                self._offer(node(1, a, y), node(1, b, y), (shape,), int(2 * (b - a)))
        for x in self.m1_xs:
            for a, b in pairwise(self.rows):
                shape = box("M1", x - 7, a - 10, x + 7, b + 10)
                self._offer(node(2, x, a), node(2, x, b), (shape,), int(2 * (b - a)))
            for y in self.rows:
                shapes = (
                    box("V0", x - 7, y - 6, x + 7, y + 6),
                    box("M0", x - 12, y - 6, x + 12, y + 6),
                    box("M1", x - 7, y - 10, x + 7, y + 10),
                )
                self._offer(node(1, x, y), node(2, x, y), shapes, 100)

    def _access(self):
        top_sheets = region(self.frame, "ACT_T")
        sheets = top_sheets + region(self.frame, "ACT_B")
        top_bars = region(self.frame, "SDCON")
        cuts = region(self.frame, "GCUT")
        for node, net, sites, x in self.intrinsic:
            count = 0
            for layer, conductor in sites:
                for y_nm in self.rows:
                    y = int(2 * y_nm)
                    half = 14 if layer == "VG" else 13
                    rect = db.Box(x - half, y - 12, x + half, y + 12)
                    via = db.Region(rect)
                    if not (via - conductor).is_empty():
                        continue
                    if layer == "VG" and not (
                        # VG.ACT.1: 6 nm above and below; VG.3: off the cut.
                        (via.sized(0, 12, 2) & sheets).is_empty()
                        and (via.sized(1) & cuts).is_empty()
                    ):
                        continue
                    if layer == "VSDB" and not (
                        # VSDB.6/7: 6 nm to the top sheets, 4 nm to its bars.
                        (via.sized(12) & top_sheets).is_empty()
                        and (via.sized(8) & top_bars).is_empty()
                    ):
                        continue
                    shapes = (
                        Shape(layer, (rect.left, rect.bottom, rect.right, rect.top)),
                        Shape("M0", (x - 24, y - 12, x + 24, y + 12)),
                    )
                    count += self._offer(node, (1, y, x), shapes, 100, net)
            if not count:
                raise ValueError(f"No legal contact access for {net} {node}")

    def solve(self, seconds=30):
        return {
            "format": FORMAT,
            "design": self.design,
            "width_nm": self.width,
            "height_nm": self.height,
            **self.router.solve(seconds),
        }

    def schematic(self):
        pins = " ".join(canonical_net(pin) for pin in self.design["io_pins"])
        lines = [f".subckt {self.name} {pins}"]
        for dev in self.devices:
            width = self.widths[TIERS[dev["model"]][0]]
            lines.append(
                f"{dev['name']} {dev['d']} {dev['g']} {dev['s']} {dev['b']} "
                f"{dev['model']}_{self.vt} W={width / 1000:g}u L=0.014u M=1"
            )
        return "\n".join(lines + [f".ends {self.name}", ""])
