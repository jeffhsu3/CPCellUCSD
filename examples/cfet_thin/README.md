# Route the CFET thin 6T bitcell with CPCell

This example generates the **thin** CFET 6T of `chipforge_cfet`
(`cfet_sram_6t_thin_<flavor>`): two gate pitches wide, two bands of stacked
devices high, each gate cut between the bands, VDD on M1. It is the CFET
counterpart of the [GT2N thin 6T](../gt2n_thin/README.md): stacking the PMOS
under the NMOS folds that cell's four bands into two.

| Cell | Footprint | Area | vs. row cell |
| --- | --- | --- | --- |
| Row 6T (`examples/cfet_sram`) | 210 × 120 nm | 0.0252 µm² | |
| Thin, 31 nm sheets | 84 × 200 nm | 0.0168 µm² | −33% |
| Thin, 13 nm sheets | 84 × 164 nm | 0.0138 µm² | −45% |
| Thin at [minimum height](#minimum-height), 31 nm sheets | 84 × 170 nm | 0.0143 µm² | −43% |
| Thin at [minimum height](#minimum-height), 13 nm sheets | 84 × 134 nm | 0.0113 µm² | −55% |

`cpcell.tech.cfet_thin.CfetThinProblem` builds the devices from the CDL and a
fixed placement, derives the gate cuts and the shared gate and contact
conductors, and hands `cpcell.core.band_router.BandRouter` the legal contact
sites; CP-SAT selects the contacts and the M0/M1 routes. No reference polygons
or routes are injected. This is **fixed placement with optimized routing**: it
does not search placements or cell dimensions. `minimize.py` does, on a second
model, and proves the cell height minimal ([Minimum height](#minimum-height)).

## Placement and ports

Bands are numbered bottom to top; slots 0/1 put gates at x=21/63 nm. Each band
is the NMOS tier over the PMOS tier.

| Band | Tier | Slot 0 | Slot 1 |
| --- | --- | --- | --- |
| 1 | Top (NMOS) | PDR: vss–QB, gate Q | PGR: QB–BLN, gate WL |
| 1 | Bottom (PMOS) | PUR: vdd–QB, gate Q | Empty (split gate) |
| 0 | Top (NMOS) | PGL: BL–Q, gate WL | PDL: Q–vss, gate QB |
| 0 | Bottom (PMOS) | Empty (split gate) | PUL: Q–vdd, gate QB |

Diffusions and their contacts continue through the left and right boundaries,
so the bitline and supply contacts are shared with the mirrored neighbours and
the cell has no edge dummy gates. The wordline gate contacts are shared across
the bottom and top boundaries. The wordline crosses the cell vertically on M1
at x=42 nm; BL and BLN cross it horizontally on M0 over the bands. The storage
nodes cross-couple on M0 in the gap between the bands.

`constraints.json` holds the expanded transistor names with `band`, `slot`,
`flip` placements, and the `ports` (`name`, `net`, `side`, `layer`, `track`):

- M0 has left/right ports. Tracks 0–5 are at
  `[0, band 0 centre, strap 0, strap 1, band 1 centre, H]`.
- M1 has bottom/top ports. Tracks 0–2 are at x=`[21, 42, 63]` nm.

## Generate

From the CPCellUCSD repository root:

```bash
.venv/bin/python examples/cfet_thin/reproduce.py
```

Outputs default to `build/cfet_thin/<cell name>/`: `solution.json`,
`cpcell.gds` and `cpcell.cdl`, plus `report.json` (status and input hashes;
verification is `not_run` here). The default is the cell with 31 nm and with
13 nm sheets (`n31p31_lvt`, `n13p13_lvt`). `--flavors n31p13_svt` selects
flavors `n<top>p<bottom>_<vt>` with 13 or 31 nm sheets per tier. Each solve is
OPTIMAL in well under a second.

## DRC, LVS and arrays

Verification belongs to `chipforge_cfet`, whose array compiler tiles the
generated cell in place of its hand-drawn one:

```bash
cd ../chipforge_cfet
uv run cfet-sram-compiler --architecture thin --rows 16 --columns 8 --verify \
  --bitcells ../CPCellUCSD/build/cfet_thin/cfet_sram_6t_thin_n31p31_lvt/cpcell.gds
```

LVS compares against that project's hand-written schematic, not the CDL
written here, with the bitcell flattened into the array: its diffusions run
into its neighbours, so its devices only exist in the array. That project's
`tests/test_cpcell_bitcells.py` runs this example and checks the cells and
mirrored arrays of four flavors; all arrays are DRC clean
(apart from the two outer gate edges the deck reports for any finite layout)
and LVS matched. A lone cell also reports its bands ending on its own edges.
These are the speculative decks of that project, not foundry signoff, and
nothing here extracts parasitics or simulates the generated layout.

The solver lands on the hand-drawn routing: its cells differ from
`chipforge_cfet.cells.sram_6t_thin` only in M0 strap ends 1 nm longer. The
grid leaves little else: the ports fix the wordline's M1 track and the
bitlines' M0 tracks, and the cheapest cross-coupling is one M0 strap per
storage node in the gap.

## The two-band model

- **Gate cuts.** A gate is one conductor through both tiers of a band, so
  stacked devices must share their gate net. Slot 0's gate is cut just above
  band 0 and slot 1's just below band 1 wherever the two bands put different
  nets on it: 10 nm clear of the sheets, 10 nm high. A gate is also cut at the
  top or bottom edge unless its net is a cell I/O, which the mirrored
  neighbour shares. The routable gate conductors are what the cuts leave, and
  a gate contact keeps 1 nm off a cut and 6 nm off the sheets.
- **Tier-aware contacts.** A top-tier bar takes a VSD. A bottom-tier bar takes
  a VSDB, a deep via 6 nm clear of the top sheets and 4 nm clear of the top
  bars. Stacked bars on one signal net are joined by a VMERGE and contacted
  once. The bar of a storage node runs into the gap between the bands to
  reach its strap track. A tier with one device in a band ends under the
  other gate inside a tier dummy (DUMMY_B or DUMMY_T).
- **Supplies.** VSS and VDD never route. A top bar drops to a backside VSS
  rail on the cell edge. VDD rises from a bottom bar through a VSDB and V0 to
  M1 on the shared edge column. That is fixed metal: candidates that would
  violate spacing to it are removed, which leaves the routes the M1 track at
  x=42 nm. The height is set by the bands (each ends 26 nm plus the wider
  sheet from its edge) and an 86 nm gap between them for the two cuts, the
  two strap tracks and the 20 nm between their contact bars. A backside VDD
  rail through the middle is not offered: rails need 120 nm between them,
  which would make the cell 240 nm high whatever the sheets are.
- **Abutment.** The cell tiles mirrored in both directions. A routing node on
  the left or right edge belongs to the net with a port at that node, one on
  the bottom or top edge to a net with a port on that edge, and a signal on a
  shared edge contact must be a cell I/O.

`export_thin` in `cpcell/gds/gds_CFET_thin.py` rebuilds the problem from the
solution, validates connectivity and spacing, and only then writes the GDS
(also `python -m cpcell.gds.gds_CFET_thin --result-file ... --gds-file ...`).

## Minimum height

`reproduce.py` routes a frame it derives by formula: rails on the cell edges,
bands 26 nm inside them, cuts just past the bands, straps just past the cuts.
`minimize.py` solves the frame as well, with the height as the objective:

```bash
.venv/bin/python examples/cfet_thin/minimize.py
```

| Cell | Fixed frame | Minimum | Saved |
| --- | --- | --- | --- |
| Thin, 31 nm sheets (either tier) | 84 × 200 nm | 84 × 170 nm | 15% |
| Thin, 13 nm sheets in both tiers | 84 × 164 nm | 84 × 134 nm | 18% |

Outputs go to `build/cfet_thin_area/<cell name>/` (`solution.json`,
`cpcell.gds`, `cpcell.cdl`) with a `report.json` that records the cell and
what every placement came to. `--edge-rails` keeps the rails on the cell
edges. Each solve is OPTIMAL in a second or two.

`cpcell.tech.cfet_thin_area.CfetThinAreaProblem` keeps the cell two gate
pitches wide on the same gate and contact columns and makes every height a
CP-SAT variable:

- the cell height and where the two bands sit;
- the buried rails (bottom edge, top edge, inside the cell, any combination
  the rail pitch allows) and the rail each VSS contact drops to;
- where each gate is cut between the bands;
- how far each contact bar runs past its sheets;
- the M0 straps: which exist, on what track, and which contacts (VG, VSD, the
  deep VSDB, V0) each takes.

The rules are `chipforge_cfet`'s deck, by name in `RULES`. Each applies to
every pair of shapes it relates and to their mirror images in the eight
neighbouring cells. `placements()` lists every legal seating of the devices
on the 2 × 2 stacked sites, and `minimize.py` solves each. There are two, up
to mirror images; the one with both access devices on one gate is infeasible,
because the storage nodes' contact bars would have to pass each other on the
centre column. OPTIMAL for every placement is a proof that no cell in this
space is shorter.

Where the 30 nm come from:

- **One VSS rail through the middle, 22 nm.** A rail on each edge holds the
  bands 26 nm off the edges (half a rail and 10 nm to the sheets). The gap
  between the bands has room for a rail, the VSS bars can reach it, and
  without edge rails the bands move to 15 nm off the edges.
- **Storage nodes strapped from different tiers, 8 nm.** The fixed frame
  takes both storage nodes off their top contact bars, which then need 20 nm
  between them on the centre column: strap tracks 32 nm apart. With one node
  on its bottom bar through a deep VSDB the two long bars are on different
  layers and the tracks one pitch (24 nm) apart.

Pinned to the fixed frame's choices (edge rails, top bars) the model returns
that frame's height, 200 and 164 nm; with either choice freed, 178/142 and
192/156.

What holds the minimum, rule by rule:

```
H = 2 × 15 + 2 × sheet width + 2 × (GCUT.ACT.1 + GCUT.1 + VG.3 + M0.1) + M0.3
  = 108 + 2 × sheet width
```

In the gap, each gate's cut keeps 10 nm from the sheets, a gate contact sits
just past it under its strap, and the two straps are a track apart. The 15 nm
to each edge is held four ways at once: the sheets' 30 nm to their mirror
image (ACT.3), the edge cut and its 10 nm to the sheets, the deep VDD via on
the edge with 4 nm to the top bar and the bar's 5 nm past the sheets, and the
contact bars' 20 nm to their mirror images.

What the proof covers, and what it does not:

- **The space.** Two gate pitches wide, two bands of stacked devices, one
  finger each, on the contact and gate columns above. The wordline and the
  VDD columns take M1 up the whole cell, which at 28 nm pitch leaves no room
  for another M1 line, so signals cross-couple on M0; bitlines are M0 wires
  across the cell; VSS is on buried rails. A wider cell, another metal for
  the cross-coupling or other rules are other problems.
- **The rules.** The model's rules are checked against the deck in both
  directions by `chipforge_cfet`'s `tests/test_cpcell_bitcells.py`: the cells
  and mirrored arrays of four flavors are DRC clean and LVS matched, and each
  rule in the formula, relaxed by 1 nm in the model, gives a shorter cell
  that the deck rejects under that rule. Two things are stricter here than in
  the deck and cost no height: a rail contact lands whole on its rail, and
  M0.5 is applied corner to corner as worded.
- **The grid.** Heights are whole nanometres; on the layout's 0.5 nm grid the
  model proves the same minimum. VG.3, a gate contact's clearance to a cut,
  is the 1 nm `chipforge_cfet` draws with (`tech.VG_GCUT_SPACE`); its deck
  rejects only touching.
- **Electrically, nothing.** The minimum cell is not its own half turn: one
  storage node has a deep via in its path and the other does not, and the VSS
  rail sits under the gap rather than the edges. No parasitics are extracted.

`export_thin_area` rebuilds the model from the solution and checks the layout
against it before writing (`python -m cpcell.gds.gds_CFET_thin` takes either
kind of solution).

## Limits

Each device is one unit-width finger, with the NMOS tier on VSS and the PMOS
tier on VDD and a device at both gates of each band; the routing model takes
the placement as given. Beyond the 6T, a variant with PMOS access devices was
solved on both models and verified in arrays to exercise the opposite split
gate and the deep bitline vias; other circuits are untested. VDD reaches each pull-up through a single deep via
onto a minimum-width M1 line; its resistance is not evaluated.
