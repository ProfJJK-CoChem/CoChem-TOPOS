"""Loader, strict validator, and 6D PES active-learning tier export helper for tier_matrix_v6.json."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

from cochem_topos.adaptive_pes_hierarchy import (
    COCHEM_GCP_COMPUTE_FROZEN,
    MATRIX_VERSION_ID,
    ORCA_ENGINE_LABEL,
    ORCA_VERSION,
    TIER_1_ID,
    TIER_2_ID,
    TIER_3_ID,
    TIER_4_ID,
    TIER4_CANONICAL_BF_THRESHOLD,
    check_tier1_element_coverage,
    route_tier4_anchor,
)

TIER_MATRIX_V6_SCHEMA = "cochem-topos-tier-matrix-v6/1"
DEFAULT_TIER_MATRIX_V6_PATH = Path(__file__).resolve().with_name("tier_matrix_v6.json")
ALLOWED_6D_PATHWAYS: frozenset[str] = frozenset({"PW-04", "PW-06"})
REQUIRED_TIER_KEYS: tuple[str, ...] = (TIER_1_ID, TIER_2_ID, TIER_3_ID, TIER_4_ID)


def load_tier_matrix_v6(path: str | Path | None = None) -> dict[str, Any]:
    """Load and validate ``tier_matrix_v6.json`` from disk."""
    target = Path(path) if path is not None else DEFAULT_TIER_MATRIX_V6_PATH
    if not target.is_file():
        raise FileNotFoundError(f"Tier matrix JSON not found: {target}")
    raw = target.read_bytes()
    if b"\r" in raw:
        raise ValueError(f"Tier matrix JSON must use pure LF line endings (CR byte detected in {target}).")
    data = json.loads(raw.decode("utf-8"))
    validated = validate_tier_matrix_v6(data)
    validated["_source_sha256"] = hashlib.sha256(raw).hexdigest()
    return validated


def validate_tier_matrix_v6(matrix: Mapping[str, Any]) -> dict[str, Any]:
    """Validate all Pipeline 6.0.0, ORCA 7.0.0, PZ81, EXIT 408, and PW-04/PW-06 invariants."""
    if not isinstance(matrix, Mapping):
        raise ValueError("tier_matrix_v6 payload must be a JSON object.")
    if matrix.get("schema") != TIER_MATRIX_V6_SCHEMA:
        raise ValueError(
            f"Invalid schema {matrix.get('schema')!r}; expected {TIER_MATRIX_V6_SCHEMA!r}."
        )
    if matrix.get("matrix_version_id") != MATRIX_VERSION_ID:
        raise ValueError(
            f"Invalid matrix_version_id {matrix.get('matrix_version_id')!r}; expected {MATRIX_VERSION_ID!r}."
        )
    if int(matrix.get("cochem_gcp_compute_frozen", 0)) != COCHEM_GCP_COMPUTE_FROZEN:
        raise ValueError("COCHEM_GCP_COMPUTE_FROZEN must be locked to 1 ($0 GCP).")
    if matrix.get("orca_version") != ORCA_VERSION or matrix.get("orca_engine_label") != ORCA_ENGINE_LABEL:
        raise ValueError(f"Tier matrix must target ORCA {ORCA_VERSION} ({ORCA_ENGINE_LABEL}).")

    pz81_note = str(matrix.get("orca_pz81_parity_note") or "")
    if "PZ81" not in pz81_note:
        raise ValueError("orca_pz81_parity_note must explicitly document ORCA 7.0.0 PZ81 parity.")

    dlpno = matrix.get("dlpno_exit_408_policy")
    if not isinstance(dlpno, Mapping):
        raise ValueError("Missing dlpno_exit_408_policy mapping.")
    if int(dlpno.get("exit_code", 0)) != 408 or dlpno.get("ban_dlpno_on_vdw_dimers") is not True:
        raise ValueError("dlpno_exit_408_policy must lock exit_code=408 and ban_dlpno_on_vdw_dimers=True.")
    if int(dlpno.get("canonical_max_basis_functions", 0)) != TIER4_CANONICAL_BF_THRESHOLD:
        raise ValueError(f"canonical_max_basis_functions must equal {TIER4_CANONICAL_BF_THRESHOLD}.")

    gpu_ban = matrix.get("orca_gpu_exit_409_policy")
    if gpu_ban is not None:
        if not isinstance(gpu_ban, Mapping):
            raise ValueError("orca_gpu_exit_409_policy must be a mapping when provided.")
        if int(gpu_ban.get("exit_code", 0)) != 409 or gpu_ban.get("code_name") != "EXIT_409_GPU_BANNED_KEYWORD":
            raise ValueError(
                "orca_gpu_exit_409_policy must lock exit_code=409 and code_name='EXIT_409_GPU_BANNED_KEYWORD'."
            )

    tiers = matrix.get("tiers")
    if not isinstance(tiers, Mapping):
        raise ValueError("Missing tiers mapping in tier_matrix_v6.")
    for tid in REQUIRED_TIER_KEYS:
        if tid not in tiers or not isinstance(tiers[tid], Mapping):
            raise ValueError(f"Missing required tier definition {tid!r}.")

    t1 = tiers[TIER_1_ID]
    required_t1 = {"MACE-OMol25", "MACE-OFF-24M", "OrbMol-v2"}
    if not required_t1.issubset(set(t1.get("primary_models") or ())):
        raise ValueError(f"Tier 1 primary_models must include {sorted(required_t1)}.")

    t2 = tiers[TIER_2_ID]
    if t2.get("engine") != "GPU4PySCF" or t2.get("method") != "wB97X-V":
        raise ValueError("Tier 2 must specify GPU4PySCF + wB97X-V.")

    t3 = tiers[TIER_3_ID]
    if t3.get("engine") != ORCA_ENGINE_LABEL or t3.get("method") != "revDSD-PBEP86-D4/2021":
        raise ValueError("Tier 3 must specify ORCA 7.0.0 + revDSD-PBEP86-D4/2021.")
    if set(t3.get("cp5_legs") or ()) != {"AB", "A", "B", "A_ghB", "ghA_B"}:
        raise ValueError("Tier 3 must declare the exact 5-leg CP set {AB, A, B, A_ghB, ghA_B}.")

    t4 = tiers[TIER_4_ID]
    if t4.get("engine") != ORCA_ENGINE_LABEL or int(t4.get("canonical_max_bf", 0)) != 600:
        raise ValueError("Tier 4 must specify ORCA 7.0.0 and canonical_max_bf=600.")
    if t4.get("use_gpu") is not False:
        raise ValueError("Tier 4 CCSD(T)-F12/CBS must be CPU-only (use_gpu=False).")

    export_cfg = matrix.get("active_learning_6d_export")
    if not isinstance(export_cfg, Mapping):
        raise ValueError("Missing active_learning_6d_export block.")
    if export_cfg.get("requires_owner_approval") is not True or export_cfg.get("auto_launch_colab") is not False:
        raise ValueError(
            "active_learning_6d_export must enforce requires_owner_approval=True and auto_launch_colab=False."
        )
    pw_map = export_cfg.get("pathways")
    if not isinstance(pw_map, Mapping) or not ALLOWED_6D_PATHWAYS.issubset(set(pw_map.keys())):
        raise ValueError("active_learning_6d_export.pathways must declare both PW-04 and PW-06.")
    if pw_map["PW-04"].get("auto_launch_colab") is not False:
        raise ValueError("PW-04 must lock auto_launch_colab=False.")

    return json.loads(json.dumps(matrix))


def build_6d_pes_tier_export_metadata(
    *,
    target_id: str,
    pathway_id: str,
    tier_id: str,
    grid_dim: int,
    elements: Sequence[str],
    n_basis_functions: int,
    charge: int = 0,
    mlff_model: str = "MACE-OMol25",
    matrix: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build validated 6D PES active-learning tier export metadata for PW-04 or PW-06."""
    if not target_id or not target_id.strip():
        raise ValueError("target_id must be a non-empty string.")
    if pathway_id not in ALLOWED_6D_PATHWAYS:
        raise ValueError(
            f"Unsupported compute pathway {pathway_id!r}; expected one of {sorted(ALLOWED_6D_PATHWAYS)}."
        )
    if grid_dim not in (4, 5, 6):
        raise ValueError(f"Unsupported 6D PES grid_dim={grid_dim!r}; expected 4, 5, or 6.")

    mat = validate_tier_matrix_v6(matrix) if matrix is not None else load_tier_matrix_v6()
    if tier_id not in mat["tiers"]:
        raise ValueError(f"Unknown tier_id {tier_id!r}; expected one of {REQUIRED_TIER_KEYS}.")

    pw_cfg = mat["active_learning_6d_export"]["pathways"][pathway_id]
    if tier_id not in pw_cfg["allowed_tiers"]:
        raise ValueError(
            f"Tier {tier_id!r} is not allowed on pathway {pathway_id!r} "
            f"(allowed: {pw_cfg['allowed_tiers']})."
        )

    tier_cfg = mat["tiers"][tier_id]
    checks: dict[str, Any] = {}
    if tier_id == TIER_1_ID:
        checks["tier1_coverage"] = check_tier1_element_coverage(elements, mlff_model, charge=charge)
    elif tier_id == TIER_4_ID:
        checks["tier4_routing"] = route_tier4_anchor(n_basis_functions)

    return {
        "schema": "cochem-topos-6d-tier-export/1",
        "matrix_version_id": mat["matrix_version_id"],
        "cochem_gcp_compute_frozen": mat["cochem_gcp_compute_frozen"],
        "orca_version": mat["orca_version"],
        "orca_pz81_parity_note": mat["orca_pz81_parity_note"],
        "target_id": target_id.strip(),
        "pathway_id": pathway_id,
        "tier_id": tier_id,
        "grid_dim": int(grid_dim),
        "elements": [e.strip().capitalize() for e in elements],
        "charge": int(charge),
        "n_basis_functions": int(n_basis_functions),
        "engine": tier_cfg["engine"],
        "method": mlff_model if tier_id == TIER_1_ID else tier_cfg["method"],
        "requires_owner_approval": True,
        "auto_launch_colab": False,
        "staging_template": pw_cfg["staging_template"],
        "tier_spec": tier_cfg,
        "preflight_checks": checks,
    }


__all__ = [
    "ALLOWED_6D_PATHWAYS",
    "DEFAULT_TIER_MATRIX_V6_PATH",
    "REQUIRED_TIER_KEYS",
    "TIER_MATRIX_V6_SCHEMA",
    "build_6d_pes_tier_export_metadata",
    "load_tier_matrix_v6",
    "validate_tier_matrix_v6",
]
