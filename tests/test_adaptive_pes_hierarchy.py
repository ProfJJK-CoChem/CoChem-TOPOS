"""Strict zero-fake pytest suite for adaptive_pes_hierarchy.py."""

from __future__ import annotations

import math

import numpy as np
import pytest

from cochem_topos.adaptive_pes_hierarchy import (
    APPROVED_MLFFS,
    CANONICAL_TIER_ORDER,
    CANONICAL_TIER_REGISTRY,
    COCHEM_GCP_COMPUTE_FROZEN,
    DEFAULT_CONVERGENCE_THRESHOLD_KCAL,
    MATRIX_VERSION_ID,
    ORCA_7_PZ81_PARITY_NOTE,
    ORCA_VERSION,
    TIER_1_ID,
    TIER_2_ID,
    TIER_3_ID,
    TIER_4_ID,
    AdaptivePESConverger,
    AnchorPoint,
    PESHierarchyState,
    TierEnergyRecord,
    build_gpu4pyscf_wb97xv_spec,
    circular_angle_diff,
    detect_periodic_features,
    extrapolate_helgaker_cbs,
    get_tier_spec,
    render_orca_dlpno_cbs_decks,
    render_orca_revdsd_deck,
    should_trigger_tier4,
    validate_mlff_name,
    validate_tier_config,
)

# ---------------------------------------------------------------------------
# 1. Canonical 4-Tier Registry & Validators
# ---------------------------------------------------------------------------


def test_canonical_tier_registry_values() -> None:
    assert CANONICAL_TIER_ORDER == (TIER_1_ID, TIER_2_ID, TIER_3_ID, TIER_4_ID)
    assert set(CANONICAL_TIER_REGISTRY.keys()) == set(CANONICAL_TIER_ORDER)

    t1 = get_tier_spec(TIER_1_ID)
    assert t1.engine == "mlff_ase"
    assert t1.basis == "N/A"
    assert t1.step_deg == 0.1
    assert set(("MACE-OFF-23L", "MACE-OFF-24M", "AIMNet2", "MACE-OMol25", "OrbMol-v2")).issubset(set(t1.approved_methods))

    t2 = get_tier_spec(TIER_2_ID)
    assert t2.method == "wB97X-V"
    assert t2.basis == "def2-TZVPP"
    assert t2.engine == "GPU4PySCF"
    assert t2.valley_step_deg == 1.0
    assert t2.grid_2d_step_deg == 5.0

    t3 = get_tier_spec(TIER_3_ID)
    assert t3.method == "revDSD-PBEP86-D4"
    assert t3.basis == "jun-cc-pV(T+d)Z"
    assert t3.engine == "ORCA 7.0.0"
    assert "PZ81" in t3.notes
    assert set(t3.anchor_targets) == {"MIN", "TS", "HIGH_CURVATURE"}

    t4 = get_tier_spec(TIER_4_ID)
    assert t4.method == "CCSD(T)"
    assert t4.basis == "CBS(aTZ,aQZ)"
    assert t4.engine == "ORCA 7.0.0"
    assert "EXIT 408" in t4.notes
    assert set(t4.anchor_targets) == {"MIN", "TS"}
    assert MATRIX_VERSION_ID == "2026.12.21-v6.0.0-plus-invariant"
    assert COCHEM_GCP_COMPUTE_FROZEN == 1
    assert ORCA_VERSION == "7.0.0"
    assert "PZ81" in ORCA_7_PZ81_PARITY_NOTE


@pytest.mark.parametrize("mlff", APPROVED_MLFFS)
def test_approved_mlffs_accepted(mlff: str) -> None:
    assert validate_mlff_name(mlff) == mlff
    spec = validate_tier_config(
        TIER_1_ID, method=mlff, engine="mlff_ase", basis="N/A", step_deg=0.1
    )
    assert spec.method == mlff
    assert spec.step_deg == 0.1


@pytest.mark.parametrize(
    "bad_mlff",
    ["ANI-2x", "MACE-MP-0", "Orb-v2", "GFN2-xTB", "UMA-S-1", "", "mace-off-23l"],
)
def test_unapproved_mlffs_rejected(bad_mlff: str) -> None:
    with pytest.raises(ValueError, match="Unapproved MLFF"):
        validate_mlff_name(bad_mlff)
    with pytest.raises(ValueError, match="Unapproved MLFF"):
        validate_tier_config(TIER_1_ID, method=bad_mlff)


def test_tier2_rejects_legacy_15deg_grid() -> None:
    with pytest.raises(ValueError, match="5.0"):
        validate_tier_config(TIER_2_ID, grid_2d_step_deg=15.0)
    with pytest.raises(ValueError, match="1.0"):
        validate_tier_config(TIER_2_ID, valley_step_deg=2.0)


def test_unknown_tier_rejected() -> None:
    with pytest.raises(ValueError, match="Unknown tier_id"):
        get_tier_spec("TIER_5_FANTASY")


# ---------------------------------------------------------------------------
# 2. Periodic 1D Stationary-Point & High-Curvature Detection
# ---------------------------------------------------------------------------


def _analytic_multiwell_pes(theta_deg: np.ndarray) -> np.ndarray:
    """Real analytic 3-well asymmetric periodic potential on [0, 360)."""
    rad = np.deg2rad(theta_deg)
    return 2.5 * (1.0 - np.cos(3.0 * rad)) + 0.9 * np.sin(rad) + 0.5 * np.cos(2.0 * rad)


def test_detect_periodic_min_ts_and_seam_wraparound() -> None:
    # Symmetric 3-fold potential with exact minima at 0, 120, 240 and TS at 60, 180, 300
    angles = np.arange(0.0, 360.0, 1.0)
    energies = 3.0 * (1.0 - np.cos(np.deg2rad(3.0 * angles)))

    features = detect_periodic_features(angles, energies, min_separation_deg=15.0)
    min_angles = sorted(f.angle_deg for f in features.minima)
    ts_angles = sorted(f.angle_deg for f in features.transition_states)

    assert min_angles == [0.0, 120.0, 240.0]
    assert ts_angles == [60.0, 180.0, 300.0]
    for f in features.minima:
        assert f.curvature_kcal_per_deg2 > 0.0
    for f in features.transition_states:
        assert f.curvature_kcal_per_deg2 < 0.0


def test_detect_asymmetric_multiwell_and_curvature_ranking() -> None:
    angles = np.arange(0.0, 360.0, 0.5)
    energies = _analytic_multiwell_pes(angles)

    min_sep = 12.0
    features = detect_periodic_features(
        angles,
        energies,
        min_separation_deg=min_sep,
        max_high_curvature=8,
        exclude_stationary_from_curvature=True,
    )

    assert len(features.minima) == 3
    assert len(features.transition_states) == 3
    assert len(features.high_curvature) == 8

    # High-curvature list must be strictly sorted by descending |d2E/dtheta2|
    abs_curvatures = [abs(f.curvature_kcal_per_deg2) for f in features.high_curvature]
    assert abs_curvatures == sorted(abs_curvatures, reverse=True)

    # Every pair among stationary + high_curvature must respect circular min_separation_deg
    all_hc_angles = [f.angle_deg for f in features.high_curvature]
    stationary_angles = [f.angle_deg for f in features.minima] + [
        f.angle_deg for f in features.transition_states
    ]
    for i, a in enumerate(all_hc_angles):
        for s in stationary_angles:
            assert circular_angle_diff(a, s) >= min_sep - 1e-9
        for b in all_hc_angles[i + 1 :]:
            assert circular_angle_diff(a, b) >= min_sep - 1e-9


# ---------------------------------------------------------------------------
# 3. Iterative AdaptivePESConverger (< 0.05 kcal/mol)
# ---------------------------------------------------------------------------


def test_adaptive_pes_converger_reaches_threshold_with_monotonic_tail() -> None:
    angles = np.arange(0.0, 360.0, 1.0)
    e_base = _analytic_multiwell_pes(angles)

    # Smooth periodic true delta correction between lower and higher tier
    def eval_true_high(theta_deg: float | np.ndarray) -> np.ndarray:
        rad = np.deg2rad(theta_deg)
        delta_true = (
            0.55 * np.cos(rad)
            - 0.35 * np.sin(2.0 * rad)
            + 0.22 * np.cos(3.0 * rad)
            - 0.08 * np.sin(4.0 * rad)
        )
        return _analytic_multiwell_pes(np.asarray(theta_deg, dtype=float)) + delta_true

    e_true_grid = eval_true_high(angles)

    converger = AdaptivePESConverger(
        angles,
        e_base,
        threshold_kcal=DEFAULT_CONVERGENCE_THRESHOLD_KCAL,
        min_anchor_separation_deg=3.0,
        target_tier_id=TIER_3_ID,
    )

    # First proposals must prioritize all stationary MIN and TS points
    first_batch = converger.propose_next_anchors(batch_size=6)
    first_classes = {cls for _, cls in first_batch}
    assert first_classes == {"MIN", "TS"}

    # Step through < 4 anchors first (1, 2, 3) to exercise periodic linear/constant branch
    step1 = converger.add_anchors(
        [AnchorPoint(first_batch[0][0], float(eval_true_high(first_batch[0][0])), first_batch[0][1])]
    )
    assert step1.status == "COMPUTED"
    assert math.isnan(step1.max_delta_kcal)
    assert not step1.converged

    step2 = converger.add_anchors(
        [AnchorPoint(first_batch[1][0], float(eval_true_high(first_batch[1][0])), first_batch[1][1])]
    )
    assert math.isfinite(step2.max_delta_kcal)
    assert not step2.converged

    step3 = converger.add_anchors(
        [AnchorPoint(first_batch[2][0], float(eval_true_high(first_batch[2][0])), first_batch[2][1])]
    )
    assert math.isfinite(step3.max_delta_kcal)

    # Add remaining stationary anchors (now >= 4 anchors -> periodic cubic spline)
    rem_anchors = [
        AnchorPoint(ang, float(eval_true_high(ang)), cls)
        for ang, cls in first_batch[3:]
    ]
    step_stat = converger.add_anchors(rem_anchors)
    assert step_stat.num_computed_anchors == 6

    # Iteratively add batches of 2 anchors until converged (< 0.05 kcal/mol)
    spline_residuals: list[float] = []
    converged = step_stat.converged
    for _ in range(25):
        if converged:
            break
        proposals = converger.propose_next_anchors(batch_size=2)
        assert proposals, "Expected additional anchor proposals before convergence."
        new_anchors = [
            AnchorPoint(ang, float(eval_true_high(ang)), cls) for ang, cls in proposals
        ]
        step = converger.add_anchors(new_anchors)
        spline_residuals.append(step.max_delta_kcal)
        converged = step.converged

    assert converged, f"Failed to converge below 0.05 kcal/mol; residuals={spline_residuals}"
    assert converger.history[-1].max_delta_kcal < DEFAULT_CONVERGENCE_THRESHOLD_KCAL
    assert spline_residuals[-1] < spline_residuals[0]

    # Verify true accuracy against exact high-tier surface
    final_pes = converger.current_pes_kcal
    assert final_pes is not None
    true_max_err = float(np.max(np.abs(final_pes - e_true_grid)))
    assert true_max_err < 0.05


# ---------------------------------------------------------------------------
# 4. Helgaker Two-Point CBS Extrapolation & Tier 4 Triggering
# ---------------------------------------------------------------------------


def test_helgaker_cbs_exact_recovery_exponential_and_aqz() -> None:
    e_scf_inf = -230.451234
    a_scf = 0.085
    alpha = 5.79

    e_corr_inf = -0.912345
    b_corr = 1.45

    s3 = e_scf_inf + a_scf * math.exp(-alpha * math.sqrt(3.0))
    s4 = e_scf_inf + a_scf * math.exp(-alpha * math.sqrt(4.0))
    c3 = e_corr_inf + b_corr / (3.0**3)
    c4 = e_corr_inf + b_corr / (4.0**3)

    res_exp = extrapolate_helgaker_cbs(s3, c3, s4, c4, x1=3, x2=4, scf_mode="exponential", alpha=alpha)
    assert res_exp.status == "COMPUTED"
    assert math.isclose(res_exp.e_scf_cbs, e_scf_inf, rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(res_exp.e_corr_cbs, e_corr_inf, rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(res_exp.e_total_cbs, e_scf_inf + e_corr_inf, rel_tol=0.0, abs_tol=1e-12)

    res_aqz = extrapolate_helgaker_cbs(s3, c3, s4, c4, x1=3, x2=4, scf_mode="aqz")
    assert res_aqz.status == "COMPUTED"
    assert math.isclose(res_aqz.e_scf_cbs, s4, rel_tol=0.0, abs_tol=1e-12)
    assert math.isclose(res_aqz.e_corr_cbs, (64.0 * c4 - 27.0 * c3) / 37.0, rel_tol=0.0, abs_tol=1e-12)


def test_helgaker_cbs_preserves_pending_on_missing_or_nan() -> None:
    res_none = extrapolate_helgaker_cbs(-100.0, -0.5, None, -0.55)
    assert res_none.status == "PENDING"
    assert math.isnan(res_none.e_scf_cbs)
    assert math.isnan(res_none.e_corr_cbs)
    assert math.isnan(res_none.e_total_cbs)

    res_nan = extrapolate_helgaker_cbs(-100.0, math.nan, -100.01, -0.55)
    assert res_nan.status == "PENDING"
    assert math.isnan(res_nan.e_total_cbs)


def test_tier4_barrier_sensitivity_triggering() -> None:
    assert should_trigger_tier4("TS", barrier_kcal=4.2, tier2_tier3_delta_kcal=0.75) is True
    assert should_trigger_tier4("MIN", barrier_kcal=2.0, tier2_tier3_delta_kcal=0.60) is True
    assert should_trigger_tier4("TS", barrier_kcal=3.0, tier2_tier3_delta_kcal=0.10) is False
    assert should_trigger_tier4("TS", barrier_kcal=3.0, tier2_tier3_delta_kcal=None) is True
    assert should_trigger_tier4("HIGH_CURVATURE", barrier_kcal=10.0, tier2_tier3_delta_kcal=2.0) is False
    assert should_trigger_tier4("GAP_FILL", barrier_kcal=10.0, tier2_tier3_delta_kcal=2.0) is False


# ---------------------------------------------------------------------------
# 5. Strict PENDING / NaN Preservation (Zero Fabricated Energies)
# ---------------------------------------------------------------------------


def test_pending_and_nan_preserved_across_hierarchy_and_converger() -> None:
    state = PESHierarchyState(point_id="conf_001", angle_deg=375.0)
    assert state.angle_deg == 15.0
    assert state.highest_computed_tier() is None
    for tid in CANONICAL_TIER_ORDER:
        assert state.tiers[tid].status == "PENDING"
        assert state.tiers[tid].energy_kcal is None

    state.set_tier_energy(TIER_1_ID, 0.0)
    state.set_tier_energy(TIER_2_ID, math.nan)
    assert state.tiers[TIER_1_ID].status == "COMPUTED"
    assert state.tiers[TIER_2_ID].status == "PENDING"
    assert math.isnan(state.tiers[TIER_2_ID].energy_kcal)  # type: ignore[arg-type]
    assert state.highest_computed_tier() == TIER_1_ID

    rec_nan = TierEnergyRecord(tier_id=TIER_4_ID, energy_kcal=math.nan)
    assert rec_nan.status == "PENDING"
    assert math.isnan(rec_nan.energy_kcal)  # type: ignore[arg-type]

    angles = np.arange(0.0, 360.0, 5.0)
    converger = AdaptivePESConverger(angles, _analytic_multiwell_pes(angles))
    step = converger.add_anchors(
        [
            AnchorPoint(0.0, None, "MIN"),
            AnchorPoint(60.0, math.nan, "TS"),
        ]
    )
    assert step.status == "PENDING"
    assert step.num_computed_anchors == 0
    assert step.num_pending_anchors == 2
    assert math.isnan(step.max_delta_kcal)
    assert converger.current_pes_kcal is None


# ---------------------------------------------------------------------------
# 6. ORCA 7.0.0 & GPU4PySCF Deck / Job-Spec Generators
# ---------------------------------------------------------------------------


def test_orca_revdsd_opt_freq_and_neb_ts_decks_no_duplicate_d4() -> None:
    water = [
        ("O", 0.000000, 0.000000, 0.117300),
        ("H", 0.000000, 0.757200, -0.469200),
        ("H", 0.000000, -0.757200, -0.469200),
    ]
    opt_deck = render_orca_revdsd_deck(
        job_type="opt_freq",
        charge=0,
        multiplicity=1,
        nprocs=16,
        maxcore_mb=4000,
        xyz_coords=water,
    )
    bang_lines = [ln for ln in opt_deck.splitlines() if ln.startswith("! ")]
    assert len(bang_lines) == 1
    tokens = bang_lines[0].split()[1:]
    assert "revDSD-PBEP86-D4/2021" in tokens
    assert "jun-cc-pV(T+d)Z" in tokens
    assert "VeryTightOpt" in tokens and "NumFreq" in tokens
    # Verify NO standalone or duplicate D4 token
    assert sum(1 for tok in tokens if "D4" in tok.upper()) == 1
    assert "D4" not in [tok.upper() for tok in tokens]

    neb_deck = render_orca_revdsd_deck(
        job_type="neb_ts",
        xyz_file="reactant.xyz",
        neb_end_xyz_file="product.xyz",
        neb_ts_guess_xyz_file="ts_guess.xyz",
        neb_nimages=10,
    )
    assert "NEB-TS" in neb_deck
    assert '%neb' in neb_deck
    assert 'NEB_End_XYZFile "product.xyz"' in neb_deck
    assert 'NEB_TS_XYZFile "ts_guess.xyz"' in neb_deck
    assert "* xyzfile 0 1 reactant.xyz" in neb_deck

    with pytest.raises(ValueError, match="dispersion"):
        render_orca_revdsd_deck(
            job_type="opt_freq",
            xyz_file="geom.xyz",
            extra_keywords=["D4"],
        )


def test_orca_dlpno_cbs_decks() -> None:
    decks = render_orca_dlpno_cbs_decks(
        charge=0,
        multiplicity=1,
        nprocs=12,
        maxcore_mb=6000,
        xyz_file="min_001.xyz",
    )
    assert set(decks.keys()) == {"aTZ_pno7", "aTZ_pno8", "aQZ_pno7", "aQZ_pno8"}
    assert "! DLPNO-CCSD(T1) VeryTightPNO aug-cc-pVTZ aug-cc-pVTZ/C VeryTightSCF FrozenCore SP NoUseSym Mass2016" in decks["aTZ_pno7"]
    assert "! DLPNO-CCSD(T1) VeryTightPNO aug-cc-pVQZ aug-cc-pVQZ/C VeryTightSCF FrozenCore SP NoUseSym Mass2016" in decks["aQZ_pno8"]
    assert "* xyzfile 0 1 min_001.xyz" in decks["aTZ_pno7"]
    assert "* xyzfile 0 1 min_001.xyz" in decks["aQZ_pno8"]


def test_gpu4pyscf_wb97xv_spec() -> None:
    spec_1d = build_gpu4pyscf_wb97xv_spec(molecule_id="butane_torsion", scan_mode="valley_1d")
    assert spec_1d["tier_id"] == TIER_2_ID
    assert spec_1d["engine"] == "GPU4PySCF"
    assert spec_1d["method"] == "wB97X-V"
    assert spec_1d["basis"] == "def2-TZVPP"
    assert spec_1d["valley_step_deg"] == 1.0
    assert spec_1d["grid_2d_step_deg"] == 5.0
    assert spec_1d["active_step_deg"] == 1.0
    assert len(spec_1d["angles_deg"]) == 360
    assert spec_1d["status"] == "PENDING"
    assert spec_1d["energies_kcal"] is None

    spec_2d = build_gpu4pyscf_wb97xv_spec(molecule_id="butane_2d", scan_mode="grid_2d")
    assert spec_2d["active_step_deg"] == 5.0
    assert len(spec_2d["angles_deg"]) == 72
# ---------------------------------------------------------------------------
# OWN-319 v1.1.0 Ratified Option A Tests (T-C01..T-C04)
# ---------------------------------------------------------------------------


def test_tc01_tier1_gap05_element_coverage_and_universal_mlffs() -> None:
    from cochem_topos.adaptive_pes_hierarchy import (
        APPROVED_MLFFS,
        check_tier1_element_coverage,
    )

    assert "MACE-OMol25" in APPROVED_MLFFS
    assert "OrbMol-v2" in APPROVED_MLFFS

    ok_hcooh_h2s = check_tier1_element_coverage(["C", "O", "H", "S"], "MACE-OFF-24M")
    assert ok_hcooh_h2s["allowed"] is True
    assert ok_hcooh_h2s["bypass_tier1"] is False
    assert ok_hcooh_h2s["dtype"] == "float64"

    blocked_ar_mace = check_tier1_element_coverage(["Ar", "S", "O"], "MACE-OFF-23L")
    assert blocked_ar_mace["allowed"] is False
    assert blocked_ar_mace["bypass_tier1"] is True

    blocked_he_aimnet = check_tier1_element_coverage(["He", "S", "O"], "AIMNet2")
    assert blocked_he_aimnet["allowed"] is False
    assert blocked_he_aimnet["bypass_tier1"] is True

    ok_ar_omol = check_tier1_element_coverage(["Ar", "S", "O"], "MACE-OMol25")
    assert ok_ar_omol["allowed"] is True


def test_tc02_tier2_gpu4pyscf_stage04_locks_t4_ban_and_gap05_bypass() -> None:
    spec = build_gpu4pyscf_wb97xv_spec(
        molecule_id="hcooh-hsh",
        scan_mode="grid_2d",
        elements=["C", "O", "H", "S"],
        gpu_model="A100",
    )
    assert spec["scf"]["auxbasis"] == "def2-universal-jkfit"
    assert spec["scf"]["grids"] == [99, 590]
    assert spec["scf"]["nlcgrids"] == [75, 302]
    assert spec["scf"]["conv_tol"] == 1e-11
    assert spec["scf"]["hess_auxbasis_response"] == 2
    assert spec["basis"] == "def2-TZVPP"
    assert spec["bypass_tier2"] is False

    anion_spec = build_gpu4pyscf_wb97xv_spec(
        molecule_id="hcoo-h2s-anion", charge=-1, elements=["C", "O", "H", "S"]
    )
    assert anion_spec["basis"] == "def2-TZVPPD"

    rg_spec = build_gpu4pyscf_wb97xv_spec(
        molecule_id="ar-so2", elements=["Ar", "S", "O"]
    )
    assert rg_spec["bypass_tier2"] is True
    assert rg_spec["status"] == "BYPASSED"

    with pytest.raises(ValueError, match="EXIT_405"):
        build_gpu4pyscf_wb97xv_spec(molecule_id="hcooh-hsh", gpu_model="T4")


def test_tc03_tier3_orca_revdsd_stage06_locks_and_bans() -> None:
    deck = render_orca_revdsd_deck(job_type="opt_freq", xyz_file="min00.xyz")
    assert "ORCA 7.0.0" in deck
    assert "PZ81" in deck
    assert "2026.12.21-v6.0.0-plus-invariant" in deck
    assert "COCHEM_GCP_COMPUTE_FROZEN=1" in deck
    assert "ORCA 6.1.1" not in deck.split("PZ81 parity note:", 1)[0]
    assert "revDSD-PBEP86-D4/2021 jun-cc-pV(T+d)Z aug-cc-pVTZ/C def2/J RIJCOSX DefGrid3 VeryTightSCF VeryTightOpt FrozenCore NoUseSym Mass2016" in deck
    assert "TolE 1e-7" in deck
    assert "TolMaxG 1e-5" in deck
    assert "Density Relaxed" in deck
    assert "CentralDiff true" in deck
    assert "Increment 0.005" in deck

    with pytest.raises(ValueError, match="GAP-07"):
        render_orca_revdsd_deck(xyz_file="min00.xyz", extra_keywords=("NoFrozenCore",))
    with pytest.raises(ValueError, match="DRIFT-16"):
        render_orca_revdsd_deck(xyz_file="min00.xyz", extra_keywords=("jun-cc-pVTZ/C",))


def test_tc04_tier4a_canonical_vs_tier4b_dlpno_600bf_split() -> None:
    from cochem_topos.adaptive_pes_hierarchy import (
        TIER_4A_ID,
        TIER_4B_ID,
        render_orca_tier4a_canonical_deck,
        render_orca_tier4b_dlpno_deck,
        route_tier4_anchor,
    )

    r_small = route_tier4_anchor(380)
    assert r_small["sub_tier"] == TIER_4A_ID
    assert r_small["dlpno_allowed"] is False
    assert r_small["use_kc_aoblas"] is True

    r_large = route_tier4_anchor(720)
    assert r_large["sub_tier"] == TIER_4B_ID
    assert r_large["method"] == "DLPNO-CCSD(T1)/VeryTightPNO/CPS(7/8)"

    r_led = route_tier4_anchor(380, led_fixed_geometry=True)
    assert r_led["do_led"] is True
    assert r_led["pes_anchor_allowed"] is False

    cbs_decks = render_orca_tier4a_canonical_deck(mode="cbs_atz_aqz", n_basis=380, xyz_file="min00.xyz")
    assert "! CCSD(T) aug-cc-pV(T+d)Z VeryTightSCF FrozenCore SP NoUseSym Mass2016" in cbs_decks["aTZ"]
    assert "KCOpt KC_AOBLAS" in cbs_decks["aTZ"]
    assert "DLPNO" not in cbs_decks["aTZ"]

    f12_decks = render_orca_tier4a_canonical_deck(mode="f12_ri", n_basis=280, xyz_file="min00.xyz")
    assert "! CCSD(T)-F12/RI cc-pVTZ-F12 cc-pVTZ-F12-CABS aug-cc-pVTZ/C VeryTightSCF FrozenCore SP NoUseSym Mass2016" in f12_decks["F12"]

    with pytest.raises(ValueError, match="EXIT 408"):
        render_orca_tier4b_dlpno_deck(n_basis=450, xyz_file="min00.xyz")
    with pytest.raises(ValueError, match="EXIT 408"):
        render_orca_tier4a_canonical_deck(n_basis=350, xyz_file="min00.xyz", extra_keywords=("DLPNO-CCSD(T1)",))


def test_exit_409_orca_gpu_keyword_ban_guard() -> None:
    from cochem_topos.adaptive_pes_hierarchy import (
        EXIT_409_GPU_BANNED_KEYWORD,
        ORCA_GPU_BANNED_KEYWORDS,
        render_orca_tier4a_canonical_deck,
        render_orca_tier4b_dlpno_deck,
        validate_orca_gpu_keywords,
    )

    assert EXIT_409_GPU_BANNED_KEYWORD == "EXIT_409_GPU_BANNED_KEYWORD"
    assert {
        "WB97X-V",
        "WB97M-V",
        "CAM-B3LYP",
        "R2SCAN-3C",
        "B97-3C",
        "HF-3C",
        "PBEH-3C",
        "RIJCOSX",
        "NUMFREQ",
        "CCSD(T)",
        "CCSD(T)-F12",
        "DLPNO-CCSD(T)",
        "DLPNO-CCSD(T1)",
        "NEB-TS",
    }.issubset(ORCA_GPU_BANNED_KEYWORDS)

    # Reject canonical banned ORCA GPU keywords in ORCA 7.0.0 GPU mode
    for bad_kw in (
        "wB97X-V",
        "wB97M-V",
        "CAM-B3LYP",
        "r2SCAN-3c",
        "B97-3c",
        "HF-3c",
        "PBEh-3c",
        "RIJCOSX",
        "NumFreq",
        "CCSD(T)",
        "CCSD(T)-F12",
        "CCSD(T)-F12/RI",
        "DLPNO-CCSD(T)",
        "DLPNO-CCSD(T1)",
        "MP2",
        "RI-MP2",
        "NEB-TS",
    ):
        with pytest.raises(ValueError, match=r"EXIT 409.*EXIT_409_GPU_BANNED_KEYWORD"):
            validate_orca_gpu_keywords([bad_kw, "def2-TZVPP"], use_gpu=True, engine="ORCA 7.0.0")

    # Deck renderers reject ORCA GPU mode when banned keywords are present
    with pytest.raises(ValueError, match="EXIT 409"):
        render_orca_revdsd_deck(job_type="opt_freq", xyz_file="min00.xyz", use_gpu=True)
    with pytest.raises(ValueError, match="EXIT 409"):
        render_orca_tier4a_canonical_deck(mode="cbs_atz_aqz", n_basis=350, xyz_file="min00.xyz", use_gpu=True)
    with pytest.raises(ValueError, match="EXIT 409"):
        render_orca_tier4b_dlpno_deck(n_basis=750, xyz_file="min00.xyz", use_gpu=True)

    # Allow valid ORCA 7.0.0 GPU revDSD-PBEP86-D4/2021 + RI-JK and PBE0 + RI-JK
    allowed_gpu_revdsd = validate_orca_gpu_keywords(
        ["revDSD-PBEP86-D4/2021", "RI-JK", "def2/JK", "VeryTightSCF", "SP"],
        use_gpu=True,
        engine="ORCA 7.0.0",
    )
    assert allowed_gpu_revdsd == ["revDSD-PBEP86-D4/2021", "RI-JK", "def2/JK", "VeryTightSCF", "SP"]
    allowed_gpu_pbe0 = validate_orca_gpu_keywords(
        ["PBE0", "RI-JK", "def2/JK", "TightSCF", "SP"],
        use_gpu=True,
        engine="ORCA 7.0.0",
    )
    assert allowed_gpu_pbe0 == ["PBE0", "RI-JK", "def2/JK", "TightSCF", "SP"]

    # Allow valid CPU ORCA 7.0.0 runs with r2SCAN-3c, wB97X-V, NumFreq, CCSD(T), MP2
    allowed_cpu = validate_orca_gpu_keywords(
        ["r2SCAN-3c", "wB97X-V", "CCSD(T)", "MP2", "NumFreq"],
        use_gpu=False,
        engine="ORCA 7.0.0",
    )
    assert allowed_cpu == ["r2SCAN-3c", "wB97X-V", "CCSD(T)", "MP2", "NumFreq"]

    # Allow Tier-2 GPU4PySCF runs with wB97X-V unaffected
    allowed_gpu4pyscf = validate_orca_gpu_keywords(
        ["wB97X-V", "def2-TZVPP"],
        use_gpu=True,
        engine="GPU4PySCF",
    )
    assert allowed_gpu4pyscf == ["wB97X-V", "def2-TZVPP"]
    t2_spec = build_gpu4pyscf_wb97xv_spec(molecule_id="h2o_dimer", gpu_model="A100")
    assert t2_spec["engine"] == "GPU4PySCF"
    assert t2_spec["gpu_policy"]["fp64_only"] is True
