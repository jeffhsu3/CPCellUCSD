"""Physical contract for the CFET bitcell solver profile (``cfet_sram``).

CPCell's single-height model has an NMOS band on PC rows 0-1 and a PMOS band
on PC rows 2-3.  A CFET stacks the two bands in z instead of y: NMOS sheets
(top tier) over PMOS sheets (bottom tier), under the same gates and the same
four M0 tracks of one 120 nm row.  The profile keeps the two-band bookkeeping
and reinterprets it:

* **Tier-aware contacts.**  The M0 tracks are A, B, C, D at 14, 42, 72, 96 nm.
  A top-tier source/drain reaches M0 only on track B (VSD), a bottom-tier one
  only on tracks C and D (VSDB, its contact bar extended past the top tier).
  A PC edge between rows 1 and 2 of a source/drain column is a VMERGE; it
  exists only where both tiers carry the same net.
* **Per-tier split gates.**  A gate is one conductor through both tiers, so
  there is no gate cut: stacked devices must share their gate net, and a gate
  with a device in one tier only (the other tier's sheets end in a tier dummy)
  is still contacted on any legal track.  Gate contacts (VG) use A, C or D;
  track B lies over the sheets.
* **Array abutment.**  The cell tiles mirrored east/west and north/south.
  Metal that is not a boundary port keeps half the same-track spacing to the
  cell edges; M1 cannot land on track A, whose landing would face its own
  mirror image across the shared rail; a net with ports on opposite edges
  runs straight through on one track.

Solver coordinates and spacing settings are doubled nanometres.  The rules
supplement, and never relax, the caller's placement and routing constraints.
"""

from copy import deepcopy
import math

from cpcell.utility.entity import Model


ROW_HEIGHT_NM = 120
TRACKS_NM = (14, 42, 72, 96)  # M0 tracks A, B, C, D
TOP_TIER_ROWS = (0, 1)  # NMOS, PC row indices
BOTTOM_TIER_ROWS = (2, 3)  # PMOS
CONTACT_ROWS = {"gate": [0, 2, 3], "diffusion": [1, 2, 3]}
ROUTING_LAYERS = ("M0", "M1")
# Drawn half-extent of a wire end or via landing past its grid node, and the
# same-track spacing the drawn ends must keep (CFET rules M0.4 and M1.4).
END_EXTENSION_NM = {"M0": 12, "M1": 10}
END_SPACING_NM = {"M0": 17, "M1": 20}
MIN_LENGTH_NM = {"M0": 24, "M1": 28}
EOL_C2C = {
    layer: 2 * (2 * END_EXTENSION_NM[layer] + END_SPACING_NM[layer])
    for layer in ROUTING_LAYERS
}
EOL_C2C["M2"] = EOL_C2C["M0"]
# A one-node M0 landing is 24 nm long and legal; a one-node M1 would be 20.
MAR_C2C = {"M0": 0, "M1": 2 * (MIN_LENGTH_NM["M1"] - 2 * END_EXTENSION_NM["M1"]), "M2": 0}


def config_defaults():
    """Defaults for newly generated configs; ``prepare_config`` enforces the
    physical subset of these whatever the caller edits afterwards."""
    return {
        "layout_profile": "cfet_sram",
        "routing_layers": list(ROUTING_LAYERS),
        "allow_unequal_rows": True,
        "enforce_diffusion_alignment": False,
        "supervia": ["M0"],
        "MPO": 0,
        "routing_tolerance": False,
        "m0_pin_extension": False,
        "contact_rows": deepcopy(CONTACT_ROWS),
        "eol_c2c_rule": dict(EOL_C2C),
        "mar_c2c_rule": dict(MAR_C2C),
    }


def prepare_config(settings, technology, circuit):
    """Return a private configuration with the mandatory CFET rules applied.

    Contact rows default to the legal sites and explicit lists must be
    nonempty subsets of them.  Spacing settings are lower bounds combined with
    the physical minima by ``max``.  Options the stacked device cannot honour
    are rejected rather than silently changed.
    """
    _validate_technology(technology)
    if technology.enforce_diffusion_alignment:
        raise ValueError(
            "cfet_sram places the tiers independently; "
            "set enforce_diffusion_alignment.value=false"
        )
    if any(t.get_width() != technology.unit_width for t in circuit.transistors.values()):
        raise ValueError("cfet_sram requires one abstract unit-width finger per device")
    for net in circuit.get_power_ground_nets():
        for name, _ in net.connected_transistors:
            model = circuit.transistors[name].model
            rail = "VSS" if model == Model.NMOS else "VDD"
            if net.name.upper() != rail:
                raise ValueError(
                    f"cfet_sram ties the {model.value} tier to {rail} only; "
                    f"{name} connects to {net.name}"
                )

    result = deepcopy(settings)
    layers = result.setdefault("routing_layers", {"value": list(ROUTING_LAYERS)})["value"]
    if not isinstance(layers, list) or not layers or set(layers) - set(ROUTING_LAYERS):
        raise ValueError("cfet_sram routes on M0 and M1 only")
    rows = result.setdefault("contact_rows", {"value": {}})["value"]
    if not isinstance(rows, dict) or rows.keys() - CONTACT_ROWS.keys():
        raise ValueError("cfet_sram contact_rows accepts gate and diffusion lists")
    for kind, legal in CONTACT_ROWS.items():
        if kind not in rows:
            rows[kind] = list(legal)
        if (
            not isinstance(rows[kind], list)
            or not rows[kind]
            or any(type(i) is not int or i not in legal for i in rows[kind])
        ):
            raise ValueError(
                f"cfet_sram {kind} contact_rows must be a nonempty subset of {legal}"
            )
    for option, minima in (("eol_c2c_rule", EOL_C2C), ("mar_c2c_rule", MAR_C2C)):
        values = result.setdefault(option, {"value": {}})["value"]
        if not isinstance(values, dict):
            raise ValueError(f"cfet_sram {option}.value must be an object")
        for layer, minimum in minima.items():
            value = values.get(layer, minimum)
            if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                raise ValueError(f"cfet_sram {option}.{layer} must be finite and nonnegative")
            values[layer] = max(value, minimum)
    if "M1" in result.get("supervia", {"value": []})["value"]:
        raise ValueError("cfet_sram does not allow via-only M1 landings (supervia M1)")
    return result


def _validate_technology(technology):
    if (technology.height_config, technology.num_rt_track) != ("SH", 4):
        raise ValueError("cfet_sram requires the single-height four-track placement model")
    expected = {
        "PC": ("V", 0, 42, 14, None),
        "M0": ("H", 0, 24, 12, list(TRACKS_NM)),
        "M1": ("V", 21, 42, 14, None),
        "M2": ("H", 0, 24, 12, list(TRACKS_NM)),
    }
    layers = technology.layer_stack.metal_layers
    if [layer.layer_name for layer in layers] != list(expected):
        raise ValueError("cfet_sram requires the PC/M0/M1/M2 stack")
    for layer in layers:
        actual = (layer.direction, layer.offset, layer.pitch, layer.width, layer.tracks)
        if actual != expected[layer.layer_name]:
            raise ValueError(
                f"cfet_sram requires the {layer.layer_name} grid of examples/cfet_sram/reference.layer"
            )


def bind_gate_columns(cell):
    """One gate conductor per column: there is no cut between the tiers.

    Replaces the planar gate-sharing binding.  Every column counts as shared,
    so the one-contact-per-gate limit spans both tiers and no gate-cut window
    is ever opened; stacked devices must therefore agree on their gate net.
    """
    cell.opt.log_comment("CFET: binding one gate conductor per column ...")
    for ci in cell.plc_ci:
        col = cell.lgg.col_in_layer("PC", ci + 1)
        shared = cell.opt.NewBoolVar(f"gate_share_at_col_{col}")
        cell.opt.Add(shared == 1)
        cell.gate_share_at_col_vars[col] = shared
    transistors = list(cell.circuit.transistors.values())
    for top in transistors:
        for bottom in transistors:
            if (top.model, bottom.model) == (Model.NMOS, Model.PMOS) and top.gate != bottom.gate:
                cell.opt.Add(
                    cell.transistor_vars[top.name].x_var
                    != cell.transistor_vars[bottom.name].x_var
                )


def restrict_pc_to_device_terminals(cell):
    """A PC node carries a net only where a device terminal backs it.

    Source/drain nodes belong to their tier's contact: rows 0-1 need a
    top-tier terminal on that net in the column, rows 2-3 a bottom-tier one,
    so the row 1-2 edge (VMERGE) needs both.  A gate node is backed by a
    device in either tier, which lets a one-tier gate be contacted on any
    legal track.  A gate empty in both tiers has no backing at all; this
    replaces the planar rule that closes a band's gate beside its diffusion
    break.
    """
    tier_rows = {
        Model.NMOS: [cell.lgg.row_in_layer("PC", ri) for ri in cell.nmos_pin_access_ri],
        Model.PMOS: [cell.lgg.row_in_layer("PC", ri) for ri in cell.pmos_pin_access_ri],
    }
    support = {}
    for net in cell.circuit.get_nets(with_power_ground=False):
        for node in cell.lgg.nodes_in_layer("PC"):
            variables = []
            for tran in cell.circuit.transistors.values():
                tv = cell.transistor_vars[tran.name]
                variables.extend(tv.g_col_idx_var.get(net.name, {}).get(node[2], []))
                if node[1] in tier_rows[tran.model]:
                    for columns in (tv.s_col_idx_var, tv.d_col_idx_var):
                        variables.extend(columns.get(net.name, {}).get(node[2], []))
            support[net.name, node] = sum(variables)
    for (net, u, v), var in cell.net_arc_vars.items():
        for node in (u, v):
            if node[0] == 0:
                cell.opt.Add(var <= support[net, node])


def _occupancy(cell, layers):
    """(net, node) -> indicator implied by any arc of that net at the node."""
    indices = {cell.lgg.layer_to_idx[layer] for layer in layers}
    occupied = {}
    for (net, u, v), var in cell.net_arc_vars.items():
        for node in (u, v):
            if node[0] not in indices:
                continue
            key = net, node
            if key not in occupied:
                occupied[key] = cell.opt.NewBoolVar(
                    f"cfet_occupied_{net}_L{node[0]}R{node[1]}C{node[2]}"
                )
            cell.opt.AddImplication(var, occupied[key])
    return occupied


def separate_landings(cell):
    """Keep drawn wire ends and via landings of different nets apart.

    The end-of-line rule sees wire ends only.  A via-only M0 landing and a
    port stub have none, yet are drawn with the same end extension, so two
    nets on one track need the full centre-to-centre distance between any of
    their occupied nodes.
    """
    cell.opt.log_comment("CFET: separating landings of different nets ...")
    layers = [layer for layer in ROUTING_LAYERS if layer in cell.routing_layers]
    occupied = _occupancy(cell, layers)
    nets = [net.name for net in cell.circuit.get_nets(with_power_ground=False)]
    for layer in layers:
        horizontal = cell.lgg.layer_to_direction[layer] == "H"
        neighbor = cell.lgg.get_right_neighbor if horizontal else cell.lgg.get_back_neighbor
        axis = 2 if horizontal else 1
        for u in cell.lgg.nodes_in_layer(layer):
            v = neighbor(u)
            while v is not None and v[axis] - u[axis] < EOL_C2C[layer]:
                for a in nets:
                    for b in nets:
                        if a != b and (a, u) in occupied and (b, v) in occupied:
                            cell.opt.AddAtMostOne([occupied[a, u], occupied[b, v]])
                v = neighbor(v)


def constrain_abutment(cell):
    """Rules that let the cell tile into a mirrored array.

    Left/right M0 is already kept off the edge gate unless it is a port.  The
    vertical counterpart is track A on M1: a landing there ends 4 nm from the
    shared rail, 8 nm from its mirror image, so only a through port may use
    it.  Ports of one net on opposite edges must share a track, making the
    net run straight through (and the cell tile by translation as well).
    """
    cell.opt.log_comment("CFET: array abutment ...")
    if "M1" in cell.routing_layers:
        m1 = cell.lgg.layer_to_idx["M1"]
        edge_row = min(cell.lgg.rows_in_layer("M1"))
        through = {}
        for net, ports in cell.boundary_ports.items():
            start = cell.circuit.nets[net].num_terminals()
            for i, port in enumerate(ports):
                if (port["layer"], port["side"]) == ("M1", "bottom"):
                    for node, var in cell.node_is_SON_vars[net][start + i].items():
                        through.setdefault((net, node[2]), []).append(var)
        for (net, u, v), var in cell.net_arc_vars.items():
            for node in (u, v):
                if node[0] == m1 and node[1] == edge_row:
                    cell.opt.Add(var <= sum(through.get((net, node[2]), [])))

    for net, ports in cell.boundary_ports.items():
        start = cell.circuit.nets[net].num_terminals()
        chosen = {}  # (layer, side) -> track coordinate -> port variables
        for i, port in enumerate(ports):
            axis = 1 if port["side"] in ("left", "right") else 2
            tracks = chosen.setdefault((port["layer"], port["side"]), {})
            for node, var in cell.node_is_SON_vars[net][start + i].items():
                tracks.setdefault(node[axis], []).append(var)
        for (layer, side), tracks in chosen.items():
            opposite = {"left": "right", "bottom": "top"}.get(side)
            if opposite is None or (layer, opposite) not in chosen:
                continue
            others = chosen[layer, opposite]
            for track in tracks.keys() | others.keys():
                cell.opt.Add(sum(tracks.get(track, [])) == sum(others.get(track, [])))
