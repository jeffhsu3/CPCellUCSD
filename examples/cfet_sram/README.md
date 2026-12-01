# Place and route the CFET 6T bitcell with CPCell

This example generates the **210 × 120 nm** CFET 6T of `chipforge_cfet`
(`cfet_sram_6t_<flavor>` and its dummy variant) with the `cfet_sram` layout
profile. The CFET stacks the NMOS tier over the PMOS tier under shared gates in
one 120 nm row. CP-SAT routes the cell; no reference polygons or routes are
injected. The solver cross-couples the storage nodes on M0 alone, where the
hand-drawn cell hops over M1.

| Tier | Gate x=42 nm | Gate x=84 nm | Gate x=126 nm | Gate x=168 nm |
| --- | --- | --- | --- | --- |
| Top (NMOS) | PGL: BL–Q, gate WL | PDL: Q–VSS, gate QB | PDR: VSS–QB, gate Q | PGR: QB–BLN, gate WL |
| Bottom (PMOS) | Empty (split gate) | PUL: Q–VDD, gate QB | PUR: VDD–QB, gate Q | Empty (split gate) |

WL crosses the cell on M0 track A (y=14 nm); BL and BLN cross it on M1 at
x=21 and 189 nm. `constraints.json` fixes this placement and the six ports.
`--free-placement` drops the placement and the solver finds the same five-CPP
arrangement unaided.

## Generate

From the CPCellUCSD repository root:

```bash
.venv/bin/python examples/cfet_sram/reproduce.py
```

Outputs default to `build/cfet_sram/`:

- `config/SRAM6T_CFET.json`, `result/SRAM6T_CFET.res`, `solve.log`: the solve
  (OPTIMAL in a few seconds).
- `<flavor>/cpcell.gds`: the bitcell and the dummy bitcell (wordline strapped
  to VSS, no WL pin) under the names `chipforge_cfet` gives its own.
- `<flavor>/cpcell.cdl`: physically sized schematics of both.
- `report.json`: status and input hashes; verification is `not_run` here.

`--flavors n31p31_lvt n31p13_svt` selects flavors `n<top>p<bottom>_<vt>` with
13 or 31 nm sheets per tier. One solution is exported for all of them: the
input netlist uses CPCell's abstract two-fin width to get one solver finger per
device.

## DRC, LVS and arrays

Verification belongs to `chipforge_cfet`, whose array compiler tiles the
generated cells in place of its hand-drawn ones:

```bash
cd ../chipforge_cfet
uv run cfet-sram-compiler --rows 16 --columns 8 --verify \
  --bitcells ../CPCellUCSD/build/cfet_sram/n31p31_lvt/cpcell.gds
```

LVS compares against that project's hand-written schematic, not the CDL
written here. Its `tests/test_cpcell_bitcells.py` runs this example and checks
the cells and mirrored arrays of three flavors; all are DRC clean (apart from
the two outer gate edges the deck reports for any finite layout) and LVS
matched. These are the speculative decks of that project, not foundry signoff,
and nothing here extracts parasitics or simulates the generated layout.

## The `cfet_sram` profile

CPCell's single-height model has an NMOS band on PC rows 0–1 and a PMOS band
on rows 2–3. The profile keeps that bookkeeping and reads the bands as tiers
over the same four M0 tracks A–D at 14, 42, 72 and 96 nm
(`cpcell/tech/cfet_sram.py`):

- **Tier-aware contacts.** A top-tier source/drain reaches M0 on track B only
  (VSD); a bottom-tier one on C or D only (VSDB, a deep via beside the top
  tier, under a bottom contact bar extended to that track). A PC edge between
  rows 1 and 2 of a source/drain column is a VMERGE and needs the net in both
  tiers there. VSS and VDD never route: top contacts drop to the lower rail,
  bottom contacts rise to the upper one.
- **Per-tier split gates.** A gate is one conductor through both tiers. There
  is no gate cut, so stacked devices must share their gate net. A gate with a
  device in one tier only is still contacted on any legal track, and the other
  tier's sheets end in a tier dummy (DUMMY_B or DUMMY_T). Gate contacts use
  tracks A, C and D; B lies over the sheets.
- **Row tracks.** `reference.layer` gives the explicit M0 tracks and puts M1
  on the source/drain columns. Routing is limited to M0 and M1.
- **Array abutment.** The cell tiles mirrored in both directions. Landings and
  wire ends of different nets keep the drawn end spacing, including via-only
  landings the end-of-line rule cannot see. M0 stays off the edge gates and M1
  off track A unless it is a boundary port, and a net with ports on opposite
  edges runs straight through on one track.

Generate a configuration with
`generate_config(4, "FinFET", "SH", names, output, layout_profile="cfet_sram")`.
The core enforces the physical subset whatever the JSON says: illegal contact
rows, routing above M1, diffusion alignment, via-only M1 and devices tied to
the wrong rail are rejected before the model is built.

`CFETLayout` in `cpcell/gds/gds_CFET_SH.py` writes the geometry (also
`python -m cpcell.gds.gds_CFET_SH --result_file ... --subckt_name ...
--gds_file ... [--top_sheet 13] [--bottom_sheet 13] [--vt svt] [--tie WL]
[--cdl_file ...]`). It checks inter-net shorts, edge clearances and via rules
before writing and refuses results it cannot draw.

## Limits

The profile models one unit-width finger per device in a single row, with the
NMOS tier on VSS and the PMOS tier on VDD. Devices of both polarities in one
tier, multi-row cells, M2 routing and sheet-width-dependent rules are outside
it. Beyond the 6T, a variant with PMOS access devices was solved and verified
to exercise the opposite split gate; other circuits are untested.
