"""Area-minimizing model of the CFET thin cell.

``cfet_thin`` routes inside a frame it derives by formula: bands a fixed
distance from rails on the cell edges, gate cuts just past each band, straps
just past the cuts.  Here that frame is the unknown.  The cell stays two gate
pitches wide, on the same contact and gate columns; every height in it is a
solver variable and the objective is the cell height, so an OPTIMAL result is
a proof that no shorter cell exists in the space below.

What is decided
    * the height of the cell and where its two bands sit;
    * the buried rails: on the bottom edge, on the top edge, inside the cell,
      in any combination the rail pitch allows, and which one each VSS
      contact drops to;
    * where each gate is cut between the bands;
    * how far every source/drain bar runs past its sheets;
    * the M0 wiring: which straps exist, on what track, and which contact
      (VG, VSD, the deep VSDB, V0) each takes.

What is given
    * the placement (``placements`` lists every legal one);
    * the cell's wiring contract, as in ``cfet_thin``: each M1 port is a
      line up the whole cell, VDD rises to M1 on the shared edge columns it
      taps, an M0 port on both sides is a wire across the whole cell, VSS
      drops to the buried rails.  Those lines leave no room for another on
      the 21 nm column grid, so signals cross-couple on M0;
    * each tier's sheets centred in its band; gate cuts 10 nm high and 42 nm
      long, from 5 nm outside their gate towards the centre column, off the
      rail contacts on the edge columns (all that a cut's place in x matters
      to); a rail contact landing whole on its rail; a 1 nm grid.

The rules are ``chipforge_cfet``'s deck, by name in ``RULES``.  Each is
applied to every pair of shapes it relates and to their mirror images in the
eight neighbouring cells, so the result tiles mirrored in both directions.
That project's DRC and LVS are the signoff for an exported cell, and its
tests check the other direction: that each rule holding the height here is
one the deck enforces, so none hides a shorter cell.  M0.5 is applied corner
to corner as it is worded; no two straps of this cell come that close.

Lengths are half-nanometres unless a name says nm.
"""

import math
import time
from collections import defaultdict
from dataclasses import dataclass
from itertools import permutations, product

from ortools.sat.python import cp_model

from cpcell.core.band_router import Shape
from cpcell.tech.cfet_thin import GATES, RAILS, TIERS, WIDTH, ThinDevices

FORMAT = "cpcell.cfet_thin_area.v1"
COLUMNS = (0, 21, 42, 63, 84)  # contact, gate, contact, gate, contact
M1_TRACKS = (21, 42, 63)  # what an M1 port's track indexes
# The deck's values, in nm.  VG.3 is "must not interact" there; 1 nm is what
# chipforge_cfet's tech draws with (VG_GCUT_SPACE).
RULES = {
    "BPR.1": 32,
    "BPR.2": 88,
    "ACT.3": 30,
    "ACT.BPR.1": 10,
    "GCUT.1": 10,
    "GCUT.ACT.1": 10,
    "SDCON.2": 20,
    "SDCON.ACT.1": 5,
    "VBPRT.1": 11,
    "VBPRT.6": 5,
    "VBPRT.7": 10,
    "VSDB.6": 6,
    "VSDB.7": 4,
    "VG.3": 1,
    "VG.ACT.1": 6,
    "M0.1": 12,
    "M0.3": 12,
    "M0.4": 17,
    "M0.5": 15,
    "M1.3": 14,
    "V0.6": 18,
}
BAR, VIA, VG, V0, M1 = 16, 13, 14, 14, 14  # widths the deck fixes, nm
LANDING = 12  # M0 past a contact's column, nm
REACH = 40  # how far past a cell edge a shared shape may be drawn, nm


class Aff:
    """An affine form over named variables."""

    __slots__ = ("const", "terms")

    def __init__(self, const=0, terms=()):
        self.const, self.terms = const, dict(terms)

    @staticmethod
    def of(value):
        return value if isinstance(value, Aff) else Aff(value)

    def __add__(self, other):
        other = Aff.of(other)
        terms = dict(self.terms)
        for name, factor in other.terms.items():
            terms[name] = terms.get(name, 0) + factor
        return Aff(self.const + other.const, {n: f for n, f in terms.items() if f})

    __radd__ = __add__

    def __neg__(self):
        return self * -1

    def __sub__(self, other):
        return self + -Aff.of(other)

    def __rsub__(self, other):
        return -self + other

    def __mul__(self, factor):
        return Aff(self.const * factor, {n: f * factor for n, f in self.terms.items()})

    __rmul__ = __mul__

    def value(self, values):
        return self.const + sum(f * values[n] for n, f in self.terms.items())


@dataclass(frozen=True, eq=False)
class Sym:
    """A rectangle: fixed in x, affine in y, drawn when its literals hold."""

    layer: str
    x0: int
    x1: int
    y0: Aff
    y1: Aff
    when: tuple = ()
    net: str | None = None
    kind: str = ""


def neg(literal):
    return literal[0], not literal[1]


def _clearance(dx, rule, metric, rules):
    """The vertical gap two shapes ``dx`` apart in x must keep, or None when
    the rule leaves them free.

    ``projection`` measures facing edges only; ``euclid`` also corner to
    corner; ``touch`` forbids overlapping and abutting, ``overlap`` only
    overlapping; ``m0`` is M0.3 to M0.5 together.
    """
    if metric == "projection":
        return rule if dx < 0 else None
    if metric == "touch":
        return rule if dx <= 0 else None
    if metric == "overlap":
        return 0 if dx < 0 else None
    if metric == "m0":
        if dx < 0:  # at 0 nothing faces: the corners answer to M0.5
            return rules["M0.3"]
        if dx >= rules["M0.4"]:
            return None
        rule = rules["M0.5"]
        if dx >= rule:
            return 0
    if dx <= 0:
        return rule
    if dx >= rule:
        return None
    return math.isqrt(rule * rule - dx * dx - 1) + 1


class CfetThinAreaProblem(ThinDevices):
    """Two-gate, two-band CFET cell whose frame and wiring are both solved."""

    def __init__(self, design, rules=None, max_height_nm=400):
        super().__init__(design)
        unknown = set(rules or ()) - set(RULES)
        if unknown:
            raise ValueError(f"Unknown rules: {sorted(unknown)}")
        self.overrides = dict(rules or {})
        values = {**RULES, **self.overrides}
        if any(type(v) is not int or v < 0 for v in values.values()):
            raise ValueError("Rule values are nonnegative integers, in nm")
        self.rules = {name: 2 * value for name, value in values.items()}
        if type(max_height_nm) is not int or max_height_nm < 1:
            raise ValueError("max_height_nm must be a positive integer")
        self.limit = max_height_nm
        self.ints, self.bools, self.constraints, self.shapes = {}, [], [], []
        self.h = self._nm("height", 1, self.limit)
        self._ports()
        self._frame()
        self._bars()
        self._nets()
        self._straps()
        self._connect()
        self._rules()
        self._objectives()

    # -- variables and constraints, kept as data: every solve gets a new model

    def _nm(self, name, low, high):
        """An integer number of nm, as its half-nm value."""
        self.ints[name] = (low, high)
        return Aff(0, {name: 2})

    def _bool(self, name=None):
        name = name or f"_{len(self.bools)}"
        self.bools.append(name)
        return name, True

    def _le(self, a, b, when=()):
        self.constraints.append(("le", Aff.of(a) - b, tuple(when)))

    def _eq(self, a, b, when=()):
        self._le(a, b, when)
        self._le(b, a, when)

    def _any(self, literals):
        self.constraints.append(("any", tuple(literals), ()))

    def _implies(self, a, b):
        self._any([neg(a), b])

    def _apart(self, a, b, gap, when):
        """The y ranges ``a`` and ``b`` keep ``gap`` between them."""
        below = self._bool()
        self._le(a[1] + gap, b[0], (*when, below))
        self._le(b[1] + gap, a[0], (*when, neg(below)))

    def _add(self, layer, x0, x1, y0, y1, **attributes):
        shape = Sym(layer, x0, x1, Aff.of(y0), Aff.of(y1), **attributes)
        self.shapes.append(shape)
        return shape

    # -- geometry rules --------------------------------------------------------

    def _space(self, first, second, rule, metric="euclid", exempt=None):
        """``rule`` between every shape of ``first`` and of ``second``, and
        their images in the neighbouring cells."""
        seen = set()
        for a in first:
            for b in second:
                if (id(b), id(a)) in seen or (exempt and exempt(a, b)):
                    continue
                seen.add((id(a), id(b)))
                self._pair(a, b, rule, metric)

    def _pair(self, a, b, rule, metric):
        width, when = 4 * WIDTH, (*a.when, *b.when)
        columns = dict.fromkeys(
            [(b.x0, b.x1), (-b.x1, -b.x0), (width - b.x1, width - b.x0)]
        )
        rows = [(b.y0, b.y1), (-b.y1, -b.y0), (2 * self.h - b.y1, 2 * self.h - b.y0)]
        for x0, x1 in columns:
            dx = max(a.x0 - x1, x0 - a.x1)
            gap = _clearance(dx, rule, metric, self.rules)
            if gap is None:
                continue
            for index, row in enumerate(rows):
                if a is b and dx <= 0:
                    # Itself, or itself run on into the neighbour beside it;
                    # the neighbours above and below are _clear_edges' part.
                    continue
                if a is b and index == 0:
                    # Its own image beside it, on the same y: never legal.
                    if not a.when:
                        raise ValueError(f"{a.layer} cannot tile at this pitch")
                    self._any([neg(literal) for literal in a.when])
                    continue
                self._apart((a.y0, a.y1), row, gap, when)

    def _clear_edges(self, shape, gap, when=()):
        """A shape keeps ``gap`` from its own images above and below."""
        self._le(gap, 2 * shape.y0, (*shape.when, *when))
        self._le(gap, 2 * (self.h - shape.y1), (*shape.when, *when))

    def _join_or_clear(self, low, high, gap, shared, when=()):
        """A stretch of a net either runs on into the neighbour (a net the
        neighbour shares) or keeps ``gap`` from its image there."""
        for distance in (low, self.h - high):
            if shared:
                joined = self._bool()
                self._le(distance, 0, (*when, joined))
                self._le(gap, 2 * distance, (*when, neg(joined)))
            else:
                self._le(gap, 2 * distance, when)

    # -- the cell --------------------------------------------------------------

    def _ports(self):
        """M1 ports become lines up the cell, M0 ports wires across it."""
        sides = defaultdict(set)
        names, self.port_records = set(), []
        for port in self.design["ports"]:
            if set(port) != {"name", "net", "side", "layer", "track"}:
                raise ValueError("Thin ports require name, net, side, layer, track")
            name, net, side = port["name"], port["net"], port["side"]
            if not isinstance(name, str) or not name or name in names:
                raise ValueError("Thin port names must be nonempty and unique")
            names.add(name)
            if net not in self.io or net in RAILS.values():
                raise ValueError("Boundary port must be a signal I/O net")
            if port["layer"] == "M0" and side in ("left", "right"):
                sides[net, "M0", None].add(side)  # the solver picks the track
            elif port["layer"] == "M1" and side in ("bottom", "top"):
                track = port["track"]
                if type(track) is not int or track not in range(len(M1_TRACKS)):
                    raise ValueError("Invalid M1 port track")
                sides[net, "M1", M1_TRACKS[track]].add(side)
            else:
                raise ValueError("Invalid thin port side/layer")
            self.port_records.append(dict(port))
        if any(len(found) != 2 for found in sides.values()):
            raise ValueError("A port needs its opposite: wires cross the whole cell")
        self.through = sorted(net for net, layer, _ in sides if layer == "M0")
        self.lines = {x: net for net, layer, x in sides if layer == "M1"}
        if len(self.through) != len(set(self.through)):
            raise ValueError("One M0 wire per net")
        for (_, tier, x), net in self.diffusion.items():
            if net == RAILS["bottom"] and tier == "bottom":
                self.lines.setdefault(x, net)
        clear = max(self.rules["M1.3"], self.rules["V0.6"]) + 2 * M1
        columns = sorted(self.lines)
        if any(2 * (b - a) < clear for a, b in zip(columns, columns[1:])):
            raise ValueError("M1 lines are too close")
        # Nets the neighbour above/below, or beside, shares.
        self.shared_y = set(RAILS.values()) | set(self.lines.values())
        self.shared_x = set(RAILS.values()) | set(self.through)

    def _frame(self):
        r = self.rules
        widest = max(self.widths.values())
        self.base, self.sheets = [], {}
        for band in (0, 1):
            base = self._nm(f"band{band}", 0, self.limit)
            self.base.append(base)
            for tier, _, layer, dummy in TIERS.values():
                slots = [s for s in (0, 1) if (band, s, tier) in self.active]
                if not slots:
                    continue
                y0 = base + (widest - self.widths[tier])
                y1 = y0 + 2 * self.widths[tier]
                x0 = min(max(0, GATES[s] - 42) for s in slots)
                x1 = max(min(WIDTH, GATES[s] + 42) for s in slots)
                self.sheets[band, tier] = self._add(layer, 2 * x0, 2 * x1, y0, y1)
                if len(slots) == 1:  # the sheets end under the other gate
                    x = 2 * GATES[1 - slots[0]]
                    self._add(dummy, x - 14, x + 14, y0, y1)
        self._le(self.base[0] + 2 * widest, self.base[1])
        for x in GATES:  # past the edges to enclose shared gate contacts
            self._add("GATE", 2 * x - 14, 2 * x + 14, -20, self.h + 20)
        # A cut runs from 5 nm outside its gate towards the centre column:
        # off the edge columns, where the rail contacts are, which is all a
        # cut's place in x matters to.
        self.cuts = {}
        for slot in (0, 1):
            x0 = 2 * (33 if slot else 9)
            if self.gates[0, slot] != self.gates[1, slot]:
                low = self._nm(f"cut{slot}", 0, self.limit)
                cut = self._add("GCUT", x0, x0 + 84, low, low + r["GCUT.1"])
                self.cuts[slot] = cut
                for (band, _), sheets in self.sheets.items():
                    under, over = (sheets, cut) if band == 0 else (cut, sheets)
                    self._le(under.y1 + r["GCUT.ACT.1"], over.y0)
            for band, edge in ((0, Aff(0)), (1, self.h)):
                if self.gates[band, slot] not in self.io:
                    half = r["GCUT.1"] // 2
                    self._add("GCUT", x0, x0 + 84, edge - half, edge + half)
        if len(self.cuts) == 2:  # two cuts meet as one rectangle or not at all
            level = self._bool()
            a, b = self.cuts.values()
            self._eq(a.y0, b.y0, (level,))
            self._apart((a.y0, a.y1), (b.y0, b.y1), 1, (neg(level),))
        half = r["BPR.1"] // 2
        self.rail = {}
        for name in ("bottom", "mid", "top"):
            on = self._bool(f"rail.{name}")
            centre = {"bottom": Aff(0), "top": self.h}.get(name)
            if centre is None:
                centre = self._nm("rail.mid.y", 0, self.limit)
                self._eq(centre, 0, (neg(on),))
            self.rail[name] = self._add(
                "BPR", 0, 2 * WIDTH, centre - half, centre + half, when=(on,), net="vss"
            )
        if self.vt != "lvt":
            self._add(self.vt.upper(), 0, 2 * WIDTH, 0, self.h)
        self._add("BOUNDARY", 0, 2 * WIDTH, 0, self.h)

    def _bars(self):
        """One contact bar per tier and column, as long as the solver likes;
        a VSS bar gets its drop to a rail."""
        r = self.rules
        self.bars, self.taps = {}, []
        for (band, x), nets in self._columns().items():
            for tier, net in nets.items():
                key = f"bar.{band}.{x}.{tier}"
                low = self._nm(f"{key}.lo", -REACH, self.limit + REACH)
                high = self._nm(f"{key}.hi", -REACH, self.limit + REACH)
                sheets = self.sheets[band, tier]
                self._le(low + r["SDCON.ACT.1"], sheets.y0)
                self._le(sheets.y1 + r["SDCON.ACT.1"], high)
                tap = net == RAILS["top"]
                bar = self._add(
                    "SDCON" if tier == "top" else "SDCON_B",
                    *(2 * x - BAR, 2 * x + BAR, low, high),
                    net=net,
                    kind="tap" if tap else "bar",
                )
                self.bars[band, x, tier] = bar
                if tap:
                    self._tap(bar, f"tap.{band}.{x}")
                else:  # rail contacts are exempt from each other
                    self._join_or_clear(
                        bar.y0, bar.y1, r["SDCON.2"], net in self.shared_y
                    )
            if len(nets) == 2 and len(set(nets.values())) == 1:
                centre = self.base[band] + max(self.widths.values())
                self._add("VMERGE", 2 * x - BAR, 2 * x + BAR, centre - 12, centre + 12)

    def _tap(self, bar, key):
        r = self.rules
        low = self._nm(key, -REACH, self.limit + REACH)
        tap = self._add("VBPRT", bar.x0, bar.x1, low, low + r["VBPRT.1"], net=bar.net)
        self._le(bar.y0, tap.y0)
        self._le(tap.y1, bar.y1)
        self._clear_edges(tap, 1)
        rails = []
        for name, rail in self.rail.items():
            on = self._bool(f"{key}.{name}")
            rails.append(on)
            self._implies(on, rail.when[0])
            self._le(rail.y0, tap.y0, (on,))
            self._le(tap.y1, rail.y1, (on,))
        self.constraints.append(("one", tuple(rails), ()))
        self.taps.append((tap, dict(zip(self.rail, rails))))

    def _nets(self):
        """What each net must join: source/drain bars, the pieces the cuts
        leave of each gate, its M1 lines and its wire across the cell."""
        self.terminals = defaultdict(list)
        for (band, x), nets in self._columns().items():
            for net in sorted(set(nets.values()) - {RAILS["top"]}):
                vias = [
                    (via, self.bars[band, x, tier])
                    for tier, via in (("top", "VSD"), ("bottom", "VSDB"))
                    if nets.get(tier) == net
                ]
                self._terminal(net, f"bar.{band}.{x}", COLUMNS.index(x), vias)
        for slot in (0, 1):
            column = 2 * slot + 1
            under, over = self.gates[0, slot], self.gates[1, slot]
            if RAILS["top"] in (under, over):
                raise ValueError("A gate tied to vss is not supported")
            if under == over:
                self._terminal(under, f"gate{slot}", column, [("VG", None)])
            else:
                cut = self.cuts[slot]
                self._terminal(under, f"gate{slot}.0", column, [("VG", (cut, True))])
                self._terminal(over, f"gate{slot}.1", column, [("VG", (cut, False))])
        for x, net in sorted(self.lines.items()):
            line = self._add(
                "M1", 2 * x - M1, 2 * x + M1, -20, self.h + 20, net=net, kind="line"
            )
            self._terminal(net, f"line{x}", COLUMNS.index(x), [("V0", line)], True)
        for net in self.through:
            self._terminal(net, "port", None, [], True)

    def _terminal(self, net, name, column, vias, root=False):
        self.terminals[net].append(
            {"name": name, "column": column, "vias": vias, "root": root}
        )

    def _straps(self):
        """Candidate M0 straps: between any two columns a net has something
        on, twice over; a strap is one rectangle on one track."""
        r = self.rules
        track = r["M0.1"]
        self.straps = []
        for net, terminals in sorted(self.terminals.items()):
            columns = sorted(
                {t["column"] for t in terminals if t["column"] is not None}
            )
            spans = [("port", 0, 4)] if net in self.through else []
            for left in columns:
                for right in columns:
                    if left > right:
                        continue
                    if (left == 0 or right == 4) and net not in self.shared_x:
                        continue  # it would run on into the neighbour's net
                    spans += [(f"{left}{right}.{copy}", left, right) for copy in (0, 1)]
            earlier = None
            for label, left, right in spans:
                key = f"m0.{net}.{label}"
                on = self._bool(f"{key}.on")
                y = self._nm(f"{key}.y", 0, self.limit)
                x0 = 2 * (COLUMNS[left] - LANDING)
                x1 = 2 * (COLUMNS[right] + LANDING)
                metal = self._add(
                    *("M0", x0, x1, y - track // 2, y + track // 2),
                    when=(on,),
                    net=net,
                    kind="port" if label == "port" else "",
                )
                strap = dict(key=key, net=net, on=on, y=y, metal=metal, vias={})
                strap.update(left=left, right=right, port=label == "port")
                self.straps.append(strap)
                # On an edge it is the neighbour's too; else clear of its image.
                clear = r["M0.1"] + r["M0.3"]
                for distance in (y, self.h - y):
                    if net in self.shared_y:
                        edge = self._bool()
                        self._le(distance, 0, (on, edge))
                        self._le(clear, 2 * distance, (on, neg(edge)))
                    else:
                        self._le(clear, 2 * distance, (on,))
                self._le(0, y)
                self._le(y, self.h)
                self._eq(y, 0, (neg(on),))
                self._contacts(strap, terminals)
                if strap["port"]:
                    self._any([on])
                elif label.endswith(".1"):  # the second copy sits above the first
                    self._implies(on, earlier["on"])
                    self._le(earlier["y"] + 2, y, (on,))
                earlier = strap

    def _contacts(self, strap, terminals):
        r = self.rules
        half = r["M0.1"] // 2
        y, on = strap["y"], strap["on"]
        down, up = defaultdict(list), defaultdict(list)
        for terminal in terminals:
            column = terminal["column"]
            if column is None or not strap["left"] <= column <= strap["right"]:
                continue
            x = 2 * COLUMNS[column]
            for layer, host in terminal["vias"]:
                used = self._bool(f"{strap['key']}.{terminal['name']}.{layer}")
                self._implies(used, on)
                size = {"VG": VG, "V0": V0}.get(layer, VIA)
                via = self._add(
                    layer, x - size, x + size, y - half, y + half, when=(used,)
                )
                if layer == "V0":
                    up[column].append(used)
                else:
                    down[column].append(used)
                if layer in ("VSD", "VSDB"):  # inside its bar
                    self._le(host.y0, via.y0, (used,))
                    self._le(via.y1, host.y1, (used,))
                elif layer == "VG" and host:  # on its side of the gate's cut
                    cut, under = host
                    if under:
                        self._le(via.y1 + r["VG.3"], cut.y0, (used,))
                    else:
                        self._le(cut.y1 + r["VG.3"], via.y0, (used,))
                strap["vias"].setdefault(terminal["name"], []).append(used)
        for vias in list(down.values()):
            self.constraints.append(("most", tuple(vias), ()))
        if strap["port"]:
            return
        # A strap ends on contacts; on one column it stacks a via and a V0.
        ends = {strap["left"], strap["right"]}
        if len(ends) == 2:
            for column in ends:
                self._any([neg(on), *down[column], *up[column]])
        else:
            column = strap["left"]
            self._any([neg(on), *down[column]])
            self._any([neg(on), *up[column]])

    def _connect(self):
        """Each net is one tree: every terminal reaches a root (its M1 lines,
        its wire across the cell, else its first terminal) through straps."""
        for net, terminals in sorted(self.terminals.items()):
            straps = [s for s in self.straps if s["net"] == net]
            if not any(t["root"] for t in terminals):
                terminals[0]["root"] = True
            on, depth = {}, {}
            for strap in straps:
                for terminal in terminals:
                    name = terminal["name"]
                    if name == "port":
                        on[strap["key"], name] = strap["port"]
                        continue
                    vias = strap["vias"].get(name, [])
                    if len(vias) > 1:
                        joined = self._bool()
                        self._any([neg(joined), *vias])
                        for via in vias:
                            self._implies(via, joined)
                        vias = [joined]
                    on[strap["key"], name] = vias[0] if vias else False
            for terminal in terminals:
                if not terminal["root"]:
                    name = f"_depth.{net}.{terminal['name']}"
                    self.ints[name] = (1, len(terminals))
                    depth[terminal["name"]] = Aff(0, {name: 1})
            for terminal in terminals:
                name = terminal["name"]
                if terminal["root"]:
                    continue
                parents = []
                for strap in straps:
                    mine = on[strap["key"], name]
                    if mine is False:
                        continue
                    for other in terminals:
                        theirs = on[strap["key"], other["name"]]
                        if other is terminal or theirs is False:
                            continue
                        parent = self._bool()
                        parents.append(parent)
                        self._implies(parent, mine)
                        if theirs is not True:
                            self._implies(parent, theirs)
                        if not other["root"]:
                            self._le(depth[other["name"]] + 1, depth[name], (parent,))
                if not parents:
                    raise ValueError(f"No strap can reach {net} at {name}")
                self.constraints.append(("one", tuple(parents), ()))

    def _rules(self):
        r = self.rules
        by = defaultdict(list)
        for shape in self.shapes:
            by[shape.layer].append(shape)
        sheets = by["ACT_T"] + by["ACT_B"]
        for layer in ("ACT_T", "ACT_B"):
            self._space(by[layer], by[layer], r["ACT.3"])
            for shape in by[layer]:
                self._clear_edges(shape, r["ACT.3"])
        self._space(sheets, by["BPR"], r["ACT.BPR.1"], "projection")
        self._space(by["BPR"], by["BPR"], r["BPR.2"], "projection")
        self._clear_edges(self.rail["mid"], r["BPR.2"])
        for rail, shape in self.rail.items():  # no rail without a drop to it
            self._any([neg(shape.when[0]), *(choice[rail] for _, choice in self.taps)])
        self._space(by["GCUT"], sheets, r["GCUT.ACT.1"], "projection")
        for cut in self.cuts.values():
            self._clear_edges(cut, 1)
        for layer in ("SDCON", "SDCON_B"):
            self._space(
                *(by[layer], by[layer], r["SDCON.2"], "projection"),
                exempt=lambda a, b: a.kind == b.kind == "tap",
            )
        self._space(by["VBPRT"], by["GCUT"], 0, "overlap")
        self._space(by["VBPRT"], by["SDCON_B"], r["VBPRT.6"])
        self._space(by["VBPRT"], by["ACT_B"], r["VBPRT.7"])
        self._space(by["VBPRT"], by["VBPRT"], 1, "touch")
        self._space(by["VG"], by["GCUT"], r["VG.3"], "touch")
        self._space(by["VG"], sheets, r["VG.ACT.1"])
        self._space(by["VSDB"], by["ACT_T"], r["VSDB.6"])
        self._space(by["VSDB"], by["SDCON"], r["VSDB.7"])
        self._space(by["M0"], by["M0"], None, "m0")

    def _objectives(self):
        """After the height: short bars, few and short straps, few contacts
        and rails; then everything drawn towards the middle of the cell."""
        wiring = Aff()
        for bar in self.bars.values():
            wiring += bar.y1 - bar.y0
        for strap in self.straps:
            length = strap["metal"].x1 - strap["metal"].x0
            wiring += Aff(0, {strap["on"][0]: length})
            for vias in strap["vias"].values():
                for via in vias:
                    wiring += Aff(0, {via[0]: 60})
        for rail in self.rail.values():
            wiring += Aff(0, {rail.when[0][0]: 100})
        # Twice each centre, to compare with the height.
        places = [2 * strap["y"] for strap in self.straps]
        places.append(self.rail["mid"].y0 + self.rail["mid"].y1)
        places += [cut.y0 + cut.y1 for cut in self.cuts.values()]
        places += [tap.y0 + tap.y1 for tap, _ in self.taps]
        centring = Aff()
        for index, place in enumerate(places):
            name = f"_off.{index}"
            self.ints[name] = (0, 8 * (self.limit + REACH))
            off = Aff(0, {name: 1})
            self._le(place - self.h, off)
            self._le(self.h - place, off)
            centring += off
        self.objectives = [
            ("height", self.h),
            ("wiring", wiring),
            ("centring", centring),
        ]

    # -- solving ---------------------------------------------------------------

    def _model(self):
        model = cp_model.CpModel()
        var = {n: model.NewIntVar(lo, hi, n) for n, (lo, hi) in self.ints.items()}
        var.update({name: model.NewBoolVar(name) for name in self.bools})
        false = model.NewConstant(0)

        def literal(item):
            return var[item[0]] if item[1] else var[item[0]].Not()

        def expression(form):
            return form.const + sum(f * var[n] for n, f in form.terms.items())

        for kind, body, when in self.constraints:
            if kind == "any":
                model.AddBoolOr([literal(item) for item in body])
            elif kind == "one":
                model.AddExactlyOne([literal(item) for item in body])
            elif kind == "most":
                model.AddAtMostOne([literal(item) for item in body])
            elif body.terms:
                constraint = model.Add(expression(body) <= 0)
                if when:
                    constraint.OnlyEnforceIf([literal(item) for item in when])
            elif body.const > 0:
                model.AddBoolOr([literal(neg(item)) for item in when] or [false])
        return model, var, expression

    @property
    def names(self):
        """The variables a layout gives a value: all but the model's own."""
        return [n for n in (*self.ints, *self.bools) if not n.startswith("_")]

    def _run(self, model, seconds):
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = max(seconds, 0.01)
        solver.parameters.num_search_workers = 1
        solver.parameters.random_seed = 32
        status = solver.Solve(model)
        if status == cp_model.MODEL_INVALID:
            raise ValueError(f"Invalid model: {model.Validate()}")
        return solver, status

    def solve_result(self, seconds=120, fixed=None):
        """Minimize the height, then the wiring, then centre what is free.

        OPTIMAL means the height is proven minimal; FEASIBLE that a cell was
        found but the proof did not finish in time; INFEASIBLE that no cell
        up to ``max_height_nm`` exists.  ``fixed`` pins variables by name.
        """
        if not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("Solver timeout must be finite and positive")
        started = time.monotonic()
        kept, stages, layout, proven = [], [], None, None
        for name, objective in self.objectives:
            model, var, expression = self._model()
            for pinned, value in (fixed or {}).items():
                model.Add(var[pinned] == value)
            for form, value in kept:
                model.Add(expression(form) == value)
            model.Minimize(expression(objective))
            solver, status = self._run(model, seconds - (time.monotonic() - started))
            if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                if layout is None:
                    return {
                        "format": FORMAT,
                        "status": solver.StatusName(status),
                        "wall_time": time.monotonic() - started,
                    }
                break  # out of time: keep the last stage's cell
            value = round(solver.ObjectiveValue())
            kept.append((objective, value))
            layout = {n: int(solver.Value(var[n])) for n in self.names}
            stages.append(
                {
                    "objective": name,
                    "status": solver.StatusName(status),
                    "value": value,
                    "bound": solver.BestObjectiveBound(),
                }
            )
            if proven is None:
                proven = status == cp_model.OPTIMAL
        return {
            "format": FORMAT,
            "design": self.design,
            "rules": self.overrides,
            "max_height_nm": self.limit,
            "status": "OPTIMAL" if proven else "FEASIBLE",
            "width_nm": self.width,
            "height_nm": layout["height"],
            "height_bound_nm": math.ceil(stages[0]["bound"] / 2 - 1e-6),
            "layout": layout,
            "stages": stages,
            "wall_time": time.monotonic() - started,
        }

    def solve(self, seconds=120, fixed=None):
        result = self.solve_result(seconds, fixed)
        if result["status"] not in ("OPTIMAL", "FEASIBLE"):
            raise ValueError(f"No thin cell found: {result['status']}")
        return result

    def check(self, layout, seconds=60):
        """Whether ``layout`` (every named variable -> value) obeys the model."""
        if set(layout) != set(self.names) or any(
            type(value) is not int for value in layout.values()
        ):
            raise ValueError("A layout gives every variable of its model an integer")
        model, var, _ = self._model()
        for name, value in layout.items():
            low, high = self.ints.get(name, (0, 1))
            if not low <= value <= high:
                return False
            model.Add(var[name] == value)
        solver, status = self._run(model, seconds)
        if status == cp_model.UNKNOWN:
            raise ValueError("Layout check ran out of time")
        return status in (cp_model.OPTIMAL, cp_model.FEASIBLE)

    # -- results ---------------------------------------------------------------

    def drawn(self, layout):
        """The symbolic shapes ``layout`` draws, with their rectangles."""
        result = []
        for shape in self.shapes:
            if all(bool(layout[name]) == wanted for name, wanted in shape.when):
                y0, y1 = shape.y0.value(layout), shape.y1.value(layout)
                result.append((shape, Shape(shape.layer, (shape.x0, y0, shape.x1, y1))))
        return result

    def summary(self, layout):
        """The cell in nm, for reports: bands, rails, cuts and straps."""

        def nm(value):
            return value / 2 if value % 2 else value // 2

        def span(shape):
            return [nm(shape.y0.value(layout)), nm(shape.y1.value(layout))]

        straps = []
        for strap in self.straps:
            if layout[strap["on"][0]]:
                straps.append(
                    {
                        "net": strap["net"],
                        "y": nm(strap["y"].value(layout)),
                        "columns": [COLUMNS[strap["left"]], COLUMNS[strap["right"]]],
                        "contacts": sorted(
                            via[0].removeprefix(strap["key"] + ".")
                            for vias in strap["vias"].values()
                            for via in vias
                            if layout[via[0]]
                        ),
                    }
                )
        return {
            "height": layout["height"],
            "bands": {
                f"{band}.{tier}": span(sheets)
                for (band, tier), sheets in sorted(self.sheets.items())
            },
            "rails": {
                name: nm((rail.y0 + rail.y1).value(layout)) / 2
                for name, rail in self.rail.items()
                if layout[rail.when[0][0]]
            },
            "cuts": {f"gate{slot}": span(cut) for slot, cut in self.cuts.items()},
            "bars": {
                f"{band}.{x}.{tier}": span(bar)
                for (band, x, tier), bar in sorted(self.bars.items())
            },
            "straps": sorted(straps, key=lambda s: (s["y"], s["columns"])),
        }


def placements(design):
    """``design`` with its devices on every legal choice of the 2 x 2 stacked
    sites, one per class of mirror images (left-right, top-bottom)."""
    devices = design["devices"]
    sites = [(band, slot) for band in (0, 1) for slot in (0, 1)]
    tiers = defaultdict(list)
    for index, device in enumerate(devices):
        if device["model"] not in TIERS:
            raise ValueError(f"Unsupported device model: {device['model']}")
        tiers[TIERS[device["model"]][0]].append(index)
    if any(len(members) > len(sites) for members in tiers.values()):
        return []

    def choices(members):
        for chosen in permutations(sites, len(members)):
            for flips in product((False, True), repeat=len(members)):
                yield dict(zip(members, zip(chosen, flips)))

    found, seen = [], set()
    for top in choices(tiers["top"]):
        for bottom in choices(tiers["bottom"]):
            spec = {**top, **bottom}
            images = set()
            for mirror_x, mirror_y in product((False, True), repeat=2):
                images.add(
                    tuple(
                        (band ^ mirror_y, slot ^ mirror_x, flip ^ mirror_x)
                        for (band, slot), flip in (spec[i] for i in range(len(devices)))
                    )
                )
            key = min(images)
            if key in seen:
                continue
            seen.add(key)
            placed = [
                {**device, "band": band, "slot": slot, "flip": flip}
                for device, (band, slot, flip) in zip(devices, key)
            ]
            candidate = {**design, "devices": placed}
            try:
                ThinDevices(candidate)._columns()
            except ValueError:
                continue
            found.append(candidate)
    return found
