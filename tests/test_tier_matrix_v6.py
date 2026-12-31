"""Zero-mock pytest suite for CoChem-TOPOS tier_matrix_v6.json and 6D PES tier export."""

from __future__ import annotations

import copy

import pytest

from cochem_topos.adaptive_pes_hierarchy import (
    COCHEM_GCP_COMPUTE_FROZEN,
    MATRIX_VERSION_ID,
    ORCA_VERSION,
    TIER_1_ID,
    TIER_2_ID,
    TIER_3_ID,
    TIER_4_ID,
)
from cochem_topos.tier_matrix_v6 import (
    DEFAULT_TIER_MATRIX_V6_PATH,
    TIER_MATRIX_V6_SCHEMA,
    build_6d_pes_tier_export_metadata,
    load_tier_matrix_v6,
    validate_tier_matrix_v6,
)


def test_tier_matrix_v6_json_loads_with_pure_lf_and_v6_invariants() -> None:
    raw = DEFAULT_TIER_MATRIX_V6_PATH.read_bytes()
    assert b"\r" not in raw

    mat = load_tier_matrix_v6()
    assert mat["schema"] == TIER_MATRIX_V6_SCHEMA
    assert mat["matrix_version_id"] == MATRIX_VERSION_ID == "2026.12.21-v6.0.0-plus-invariant"
    assert mat["cochem_gcp_compute_frozen"] == COCHEM_GCP_COMPUTE_FROZEN == 1
    assert mat["orca_version"] == ORCA_VERSION == "7.0.0"
    assert mat["orca_engine_label"] == "ORCA 7.0.0"
    assert "PZ81" in mat["orca_pz81_parity_note"]
    assert mat["dlpno_exit_408_policy"]["exit_code"] == 408
    assert mat["dlpno_exit_408_policy"]["canonical_max_basis_functions"] == 600
    assert mat["dlpno_exit_408_policy"]["ban_dlpno_on_vdw_dimers"] is True
    assert mat["orca_gpu_exit_409_policy"]["exit_code"] == 409
    assert mat["orca_gpu_exit_409_policy"]["code_name"] == "EXIT_409_GPU_BANNED_KEYWORD"
    assert {"wB97X-V", "wB97M-V", "r2SCAN-3c", "RIJCOSX", "NumFreq", "CCSD(T)"}.issubset(
        set(mat["orca_gpu_exit_409_policy"]["banned_keywords"])
    )

    # Verify all 4 tiers match Pipeline 6.0.0 specifications
    t1 = mat["tiers"][TIER_1_ID]
    assert set(t1["primary_models"]) == {"MACE-OMol25", "MACE-OFF-24M", "OrbMol-v2"}

    t2 = mat["tiers"][TIER_2_ID]
    assert t2["engine"] == "GPU4PySCF"
    assert t2["method"] == "wB97X-V"

    t3 = mat["tiers"][TIER_3_ID]
    assert t3["engine"] == "ORCA 7.0.0"
    assert t3["method"] == "revDSD-PBEP86-D4/2021"
    assert t3["cp5_legs"] == ["AB", "A", "B", "A_ghB", "ghA_B"]

    t4 = mat["tiers"][TIER_4_ID]
    assert t4["engine"] == "ORCA 7.0.0"
    assert t4["method"] == "CCSD(T)-F12/RI"
    assert t4["canonical_max_bf"] == 600
    assert t4["use_gpu"] is False

    al = mat["active_learning_6d_export"]
    assert al["requires_owner_approval"] is True
    assert al["auto_launch_colab"] is False
    assert set(al["pathways"].keys()) == {"PW-04", "PW-06"}


def test_validate_tier_matrix_v6_rejects_drift_and_unsafe_flags() -> None:
    base = load_tier_matrix_v6()

    bad_mat = copy.deepcopy(base)
    bad_mat["matrix_version_id"] = "2026.12.6-v6.0.0-plus-invariant"
    with pytest.raises(ValueError, match="matrix_version_id"):
        validate_tier_matrix_v6(bad_mat)

    bad_gcp = copy.deepcopy(base)
    bad_gcp["cochem_gcp_compute_frozen"] = 0
    with pytest.raises(ValueError, match="COCHEM_GCP_COMPUTE_FROZEN"):
        validate_tier_matrix_v6(bad_gcp)

    bad_orca = copy.deepcopy(base)
    bad_orca["orca_version"] = "6.1.1"
    with pytest.raises(ValueError, match="ORCA 7.0.0"):
        validate_tier_matrix_v6(bad_orca)

    bad_auto = copy.deepcopy(base)
    bad_auto["active_learning_6d_export"]["auto_launch_colab"] = True
    with pytest.raises(ValueError, match="auto_launch_colab"):
        validate_tier_matrix_v6(bad_auto)


def test_6d_pes_tier_export_metadata_routing_for_pw04_and_pw06() -> None:
    # S01 H2...OCS Tier 1 on PW-04
    t1_meta = build_6d_pes_tier_export_metadata(
        target_id="S01_H2_OCS",
        pathway_id="PW-04",
        tier_id=TIER_1_ID,
        grid_dim=4,
        elements=["H", "H", "O", "C", "S"],
        n_basis_functions=210,
        mlff_model="MACE-OMol25",
    )
    assert t1_meta["pathway_id"] == "PW-04"
    assert t1_meta["auto_launch_colab"] is False
    assert t1_meta["requires_owner_approval"] is True
    assert t1_meta["preflight_checks"]["tier1_coverage"]["allowed"] is True

    # S02 HCOOH...OCS Tier 3 revDSD 5-leg CP on PW-04
    t3_meta = build_6d_pes_tier_export_metadata(
        target_id="S02_HCOOH_OCS",
        pathway_id="PW-04",
        tier_id=TIER_3_ID,
        grid_dim=5,
        elements=["C", "O", "O", "H", "H", "O", "C", "S"],
        n_basis_functions=410,
    )
    assert t3_meta["engine"] == "ORCA 7.0.0"
    assert t3_meta["method"] == "revDSD-PBEP86-D4/2021"
    assert "PZ81" in t3_meta["orca_pz81_parity_note"]

    # Tier 4 CCSD(T)-F12 canonical <=600 bf on PW-06
    t4_meta = build_6d_pes_tier_export_metadata(
        target_id="S01_H2_OCS",
        pathway_id="PW-06",
        tier_id=TIER_4_ID,
        grid_dim=4,
        elements=["H", "H", "O", "C", "S"],
        n_basis_functions=290,
    )
    assert t4_meta["preflight_checks"]["tier4_routing"]["dlpno_allowed"] is False

    # Tier 4 MUST be rejected on PW-04 Colab GPU
    with pytest.raises(ValueError, match="not allowed on pathway"):
        build_6d_pes_tier_export_metadata(
            target_id="S01_H2_OCS",
            pathway_id="PW-04",
            tier_id=TIER_4_ID,
            grid_dim=4,
            elements=["H", "H", "O", "C", "S"],
            n_basis_functions=290,
        )

    # PW-01 compute pathway MUST be rejected
    with pytest.raises(ValueError, match="Unsupported compute pathway"):
        build_6d_pes_tier_export_metadata(
            target_id="S01_H2_OCS",
            pathway_id="PW-01",
            tier_id=TIER_2_ID,
            grid_dim=4,
            elements=["H", "H", "O", "C", "S"],
            n_basis_functions=290,
        )
