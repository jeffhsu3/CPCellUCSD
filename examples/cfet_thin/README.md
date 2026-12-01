# Route the CFET thin 6T bitcell with CPCell

This example generates the **thin** CFET 6T of `chipforge_cfet`
(`cfet_sram_6t_thin_fs_<flavor>`): two gate pitches wide, two bands of stacked
devices high, each gate cut between the bands, VDD on M1. It is the CFET
counterpart of the [GT2N thin 6T](../gt2n_thin/README.md): stacking the PMOS
under the NMOS folds that cell's four bands into two.

| Cell | Footprint | Area | vs. row cell |
| --- | --- | --- | --- |
| Row 6T (`examples/cfet_sram`) | 210 × 120 nm | 0.0252 µm² | |
| Thin, 31 nm sheets | 84 × 200 nm | 0.0168 µm² | −33% |
| Thin, 13 nm sheets | 84 × 164 nm | 0.0138 µm² | −45% |
| Thin, backside VDD rail (`cfet_sram_6t_thin_<flavor>`) | 84 × 240 nm | 0.0202 µm² | −20% |

`cpcell.tech.cfet_thin.CfetThinProblem` builds the devices from the CDL and a
fixed placement, derives the gate cuts and the shared gate and contact
conductors, and hands `cpcell.core.band_router.BandRouter` the legal contact
sites; CP-SAT selects the contacts and the M0/M1 routes. No reference polygons
or routes are injected. This is **fixed placement with optimized routing**: it
does not search placements or cell dimensions.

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
verification is `not_run` here). The default is frontside VDD with 31 nm and
with 13 nm sheets (`n31p31_lvt`, `n13p13_lvt`). `--flavors n31p13_svt` selects
flavors `n<top>p<bottom>_<vt>` with 13 or 31 nm sheets per tier, and
`--supplies frontside backside` adds the backside-rail variant. Each solve is
OPTIMAL in well under a second.

## DRC, LVS and arrays

Verification belongs to `chipforge_cfet`, whose array compiler tiles the
generated cell in place of its hand-drawn one:

```bash
cd ../chipforge_cfet
uv run cfet-sram-compiler --architecture thin --rows 16 --columns 8 --verify \
  --bitcells ../CPCellUCSD/build/cfet_thin/cfet_sram_6t_thin_fs_n31p31_lvt/cpcell.gds
```

LVS compares against that project's hand-written schematic, not the CDL
written here, with the bitcell flattened into the array: its diffusions run
into its neighbours, so its devices only exist in the array. That project's
`tests/test_cpcell_bitcells.py` runs this example and checks the cells and
mirrored arrays of four flavors and both supplies; all arrays are DRC clean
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
- **Supplies.** VSS and VDD never route. A top bar drops to a rail on the cell
  edge. `supply="frontside"`, the default, takes VDD from a bottom bar
  through a VSDB and V0 to M1 on the shared edge column. That is fixed metal:
  candidates that would violate spacing to it are removed, which leaves the
  routes the M1 track at x=42 nm. The height is set by the bands (each ends
  26 nm plus the wider sheet from its edge) and an 86 nm gap between them for
  the two cuts, the two strap tracks and the 20 nm between their contact
  bars. `supply="backside"` instead raises the bottom bar to a VDD rail
  through the middle of the cell; three rails 120 nm apart fix the height at
  240 nm.
- **Abutment.** The cell tiles mirrored in both directions. A routing node on
  the left or right edge belongs to the net with a port at that node, one on
  the bottom or top edge to a net with a port on that edge, and a signal on a
  shared edge contact must be a cell I/O.

`export_thin` in `cpcell/gds/gds_CFET_thin.py` rebuilds the problem from the
solution, validates connectivity and spacing, and only then writes the GDS
(also `python -m cpcell.gds.gds_CFET_thin --result-file ... --gds-file ...`).

## Limits

The placement is fixed, one unit-width finger per device, with the NMOS tier
on VSS and the PMOS tier on VDD and a device at both gates of each band.
Beyond the 6T, a variant with PMOS access devices was solved and verified in
arrays to exercise the opposite split gate and the deep bitline vias; other
circuits are untested. Frontside VDD reaches each pull-up through a single
deep via onto a minimum-width M1 line; its resistance is not evaluated.
