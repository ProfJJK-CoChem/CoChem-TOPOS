"""Canonical 4-tier adaptive PES hierarchy for CoChem-TOPOS.

Implements:
- Canonical 4-tier PES registry and strict validators (Tier 1 MLFF through Tier 4 DLPNO-CCSD(T1)/CBS).
- Periodic 1D valley stationary-point (MIN/TS) and high-curvature detector on [0, 360).
- Iterative periodic delta-refiner (AdaptivePESConverger) targeting < 0.05 kcal/mol convergence.
- Helgaker two-point CBS(aTZ, aQZ) extrapolation (X=3, 4) and barrier-sensitivity triggering.
- Real ORCA 7.0.0 (revDSD-PBEP86-D4/2021, canonical CCSD(T)-F12/CBS <=600 bf, DLPNO-CCSD(T1) >600 bf) and GPU4PySCF (wB97X-V) job generators.
- Pipeline 6.0.0 invariants: COCHEM_GCP_COMPUTE_FROZEN=1, MATRIX_VERSION_ID="2026.12.21-v6.0.0-plus-invariant", ORCA 7.0.0 PZ81 parity note, EXIT 408 DLPNO ban on VdW dimers, EXIT 409 ORCA GPU keyword ban guard.
- Strict PENDING / NaN preservation for uncomputed tiers (zero fabricated energies).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
from typing import Any, Literal, Mapping, Sequence

import numpy as np
from scipy.interpolate import CubicSpline

# ---------------------------------------------------------------------------
# Constants & Canonical Registry
# ---------------------------------------------------------------------------

MATRIX_VERSION_ID: str = "2026.12.21-v6.0.0-plus-invariant"
COCHEM_GCP_COMPUTE_FROZEN: int = 1
ORCA_VERSION: str = "7.0.0"
ORCA_ENGINE_LABEL: str = "ORCA 7.0.0"
ORCA_7_PZ81_PARITY_NOTE: str = (
    "ORCA 7.0.0 switched default LDA correlation from VWN5 to PZ81; never mix "
    "ORCA 6.1.1 and ORCA 7.0.0 energies on the same potential energy surface."
)

APPROVED_MLFFS: tuple[str, ...] = (
    "MACE-OFF-23L",
    "MACE-OFF-24M",
    "AIMNet2",
    "AIMNet2-2025",
    "MACE-OMol25",
    "OrbMol-v2",
)

RARE_GAS_ELEMENTS: frozenset[str] = frozenset({"He", "Ne", "Ar", "Kr", "Xe"})
MACE_OFF_ELEMENTS: frozenset[str] = frozenset({"H", "C", "N", "O", "F", "P", "S", "Cl", "Br", "I"})
AIMNET2_ELEMENTS: frozenset[str] = frozenset(
    {"H", "B", "C", "N", "O", "F", "Si", "P", "S", "Cl", "As", "Se", "Br", "I"}
)
UNIVERSAL_MLFF_MODELS: frozenset[str] = frozenset({"MACE-OMol25", "OrbMol-v2"})

BANNED_TIER2_GPUS: frozenset[str] = frozenset({"T4", "NVIDIA T4", "Tesla T4"})
ALLOWED_TIER2_GPUS: frozenset[str] = frozenset({"A100", "L4", "H100", "RTX_3090", "RTX 3090"})

EXIT_409_GPU_BANNED_KEYWORD: str = "EXIT_409_GPU_BANNED_KEYWORD"
ORCA_GPU_BANNED_KEYWORDS: frozenset[str] = frozenset(
    {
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
        "CCSD(T)-F12/RI",
        "DLPNO-CCSD(T)",
        "DLPNO-CCSD(T1)",
        "MP2",
        "RI-MP2",
        "DLPNO-MP2",
        "OO-RI-MP2",
        "NEB-TS",
    }
)

TIER1_FP64_FMAX_EV_PER_A: float = 0.002
TIER4_CANONICAL_BF_THRESHOLD: int = 600

TIER_1_ID = "TIER_1_MLFF"
TIER_2_ID = "TIER_2_DFT"
TIER_3_ID = "TIER_3_DH_DFT"
TIER_4_ID = "TIER_4_CCSD_T"
TIER_4A_ID = "TIER_4A_CANONICAL_CCSD_T"
TIER_4B_ID = "TIER_4B_DLPNO_CCSD_T1"

CANONICAL_TIER_ORDER: tuple[str, ...] = (
    TIER_1_ID,
    TIER_2_ID,
    TIER_3_ID,
    TIER_4_ID,
)

DEFAULT_CONVERGENCE_THRESHOLD_KCAL: float = 0.05
HARTREE_TO_KCAL_MOL: float = 627.5094740631
DEFAULT_SCF_ALPHA_ATZ_AQZ: float = 5.79

AnchorClass = Literal["MIN", "TS", "HIGH_CURVATURE", "GAP_FILL"]
ComputeStatus = Literal["PENDING", "COMPUTED"]
SCFExtrapolationMode = Literal["exponential", "aqz"]


@dataclass(frozen=True)
class TierSpec:
    """Immutable specification of a single PES hierarchy tier."""

    tier_id: str
    rank: int
    engine: str
    method: str
    basis: str
    step_deg: float | None = None
    valley_step_deg: float | None = None
    grid_2d_step_deg: float | None = None
    approved_methods: tuple[str, ...] = ()
    anchor_targets: tuple[str, ...] = ()
    notes: str = ""


CANONICAL_TIER_REGISTRY: Mapping[str, TierSpec] = {
    TIER_1_ID: TierSpec(
        tier_id=TIER_1_ID,
        rank=1,
        engine="mlff_ase",
        method="MACE-OFF-23L",
        basis="N/A",
        step_deg=0.1,
        approved_methods=APPROVED_MLFFS,
        anchor_targets=("FULL_SCAN",),
        notes="Dense 0.1 deg MLFF baseline restricted strictly to approved MLFFs.",
    ),
    TIER_2_ID: TierSpec(
        tier_id=TIER_2_ID,
        rank=2,
        engine="GPU4PySCF",
        method="wB97X-V",
        basis="def2-TZVPP",
        valley_step_deg=1.0,
        grid_2d_step_deg=5.0,
        approved_methods=("wB97X-V",),
        anchor_targets=("VALLEY_1D", "GRID_2D"),
        notes="Range-separated hybrid meta-GGA with VV10; 5.0 deg 2D grid replaces legacy 15.0 deg.",
    ),
    TIER_3_ID: TierSpec(
        tier_id=TIER_3_ID,
        rank=3,
        engine=ORCA_ENGINE_LABEL,
        method="revDSD-PBEP86-D4",
        basis="jun-cc-pV(T+d)Z",
        approved_methods=("revDSD-PBEP86-D4", "revDSD-PBEP86-D4/2021"),
        anchor_targets=("MIN", "TS", "HIGH_CURVATURE"),
        notes=(
            "Double-hybrid DFT anchoring all stationary minima, NEB-TS transition states, and "
            "high-curvature regions via ORCA 7.0.0 5-leg CP (PZ81 parity locked; never mix with ORCA 6.1.1)."
        ),
    ),
    TIER_4_ID: TierSpec(
        tier_id=TIER_4_ID,
        rank=4,
        engine=ORCA_ENGINE_LABEL,
        method="CCSD(T)",
        basis="CBS(aTZ,aQZ)",
        approved_methods=(
            "CCSD(T)",
            "CCSD(T)-F12/RI",
            "DLPNO-CCSD(T1)/VeryTightPNO/CPS(7/8)",
        ),
        anchor_targets=("MIN", "TS"),
        notes=(
            "OWN-319 T-C04 / EXIT 408 DLPNO ban on VdW dimers (<=600 bf): Tier 4A canonical "
            "CCSD(T)/CBS(aTZ,aQZ) or CCSD(T)-F12/RI (FrozenCore, ORCA 7.0.0 PZ81 parity); "
            "Tier 4B (>600 bf) DLPNO-CCSD(T1)/VeryTightPNO/CPS(7/8)."
        ),
    ),
}


def get_tier_spec(tier_id: str) -> TierSpec:
    """Return the canonical TierSpec for a valid tier_id."""
    if tier_id not in CANONICAL_TIER_REGISTRY:
        raise ValueError(
            f"Unknown tier_id {tier_id!r}; expected one of {CANONICAL_TIER_ORDER}."
        )
    return CANONICAL_TIER_REGISTRY[tier_id]


def validate_mlff_name(mlff_name: str) -> str:
    """Validate that an MLFF name belongs strictly to APPROVED_MLFFS."""
    if not isinstance(mlff_name, str) or mlff_name not in APPROVED_MLFFS:
        raise ValueError(
            f"Unapproved MLFF {mlff_name!r}. Approved Tier 1 MLFFs are strictly: {APPROVED_MLFFS}."
        )
    return mlff_name


def check_tier1_element_coverage(
    elements: Sequence[str],
    mlff_name: str,
    *,
    charge: int = 0,
) -> dict[str, Any]:
    """OWN-319 T-C01 / GAP-05 element-coverage preflight for Tier 1 MLFFs.

    Blocks Ar/He rare-gas atoms on MACE-OFF-23L/24M and AIMNet2/AIMNet2-2025,
    and blocks charged species on neutral-only MACE-OFF models, returning an
    explicit auto-bypass directive to MACE-OMol25 / OrbMol-v2 or direct QM.
    """
    validate_mlff_name(mlff_name)
    unique_elems = frozenset(e.strip().capitalize() for e in elements if e and e.strip())
    if not unique_elems:
        raise ValueError("elements must contain at least one chemical symbol.")

    rare_gases = sorted(unique_elems & RARE_GAS_ELEMENTS)
    if mlff_name in ("MACE-OFF-23L", "MACE-OFF-24M"):
        if charge != 0:
            return {
                "allowed": False,
                "bypass_tier1": True,
                "mlff_name": mlff_name,
                "reason": f"GAP-05: {mlff_name} supports neutral closed-shell species only (charge={charge}).",
                "recommended_fallback": "AIMNet2-2025_or_MACE-OMol25_or_direct_QM",
            }
        unsupported = sorted(unique_elems - MACE_OFF_ELEMENTS)
        if unsupported:
            return {
                "allowed": False,
                "bypass_tier1": True,
                "mlff_name": mlff_name,
                "unsupported_elements": unsupported,
                "reason": f"GAP-05: {mlff_name} lacks element coverage for {unsupported}.",
                "recommended_fallback": "MACE-OMol25_or_OrbMol-v2_or_direct_QM",
            }
    elif mlff_name in ("AIMNet2", "AIMNet2-2025"):
        unsupported = sorted(unique_elems - AIMNET2_ELEMENTS)
        if rare_gases or unsupported:
            return {
                "allowed": False,
                "bypass_tier1": True,
                "mlff_name": mlff_name,
                "unsupported_elements": unsupported,
                "reason": f"GAP-05: {mlff_name} excludes {unsupported} (rare-gas guard).",
                "recommended_fallback": "MACE-OMol25_or_OrbMol-v2_or_direct_QM",
            }

    return {
        "allowed": True,
        "bypass_tier1": False,
        "mlff_name": mlff_name,
        "dtype": "float64",
        "fmax_ev_per_a": TIER1_FP64_FMAX_EV_PER_A,
        "reason": "OK",
        "recommended_fallback": None,
    }


def route_tier4_anchor(
    n_basis: int,
    *,
    led_fixed_geometry: bool = False,
) -> dict[str, Any]:
    """OWN-319 T-C04 router splitting Tier 4 at 600 basis functions.

    - <= 600 bf: Tier 4A canonical CCSD(T)/CBS(aTZ,aQZ) or CCSD(T)-F12/RI (FrozenCore).
    - > 600 bf:  Tier 4B DLPNO-CCSD(T1)/VeryTightPNO/CPS(7/8) (FrozenCore).
    - led_fixed_geometry=True: Fixed-geometry DLPNO-LED (TightPNO, DoLED true) only.
    """
    if n_basis <= 0:
        raise ValueError(f"n_basis must be a positive integer, got {n_basis!r}.")
    if led_fixed_geometry:
        return {
            "sub_tier": "DLPNO_LED_DECOMPOSITION",
            "method": "DLPNO-CCSD(T1)/TightPNO",
            "do_led": True,
            "frozen_core": True,
            "pes_anchor_allowed": False,
            "notes": "TightPNO reserved strictly for fixed-geometry DLPNO-LED (DoLED true).",
        }
    if n_basis <= TIER4_CANONICAL_BF_THRESHOLD:
        return {
            "sub_tier": TIER_4A_ID,
            "method": "CCSD(T)",
            "alternative_method": "CCSD(T)-F12/RI",
            "basis": "CBS(aTZ,aQZ)",
            "frozen_core": True,
            "use_kc_aoblas": n_basis > 300,
            "dlpno_allowed": False,
            "t1_threshold": 0.02,
            "d1_threshold": 0.05,
        }
    return {
        "sub_tier": TIER_4B_ID,
        "method": "DLPNO-CCSD(T1)/VeryTightPNO/CPS(7/8)",
        "basis": "CBS(aTZ,aQZ)",
        "frozen_core": True,
        "pno_extrapolation": "CPS(7/8)",
        "dlpno_allowed": True,
    }


def validate_tier_config(
    tier_id: str,
    *,
    method: str | None = None,
    engine: str | None = None,
    basis: str | None = None,
    step_deg: float | None = None,
    valley_step_deg: float | None = None,
    grid_2d_step_deg: float | None = None,
) -> TierSpec:
    """Validate runtime tier configuration against canonical CoChem-TOPOS rules."""
    canonical = get_tier_spec(tier_id)

    if tier_id == TIER_1_ID:
        chosen_method = method if method is not None else canonical.method
        validate_mlff_name(chosen_method)
        if engine is not None and engine != "mlff_ase":
            raise ValueError(f"TIER_1_MLFF requires engine='mlff_ase', got {engine!r}.")
        if basis is not None and basis != "N/A":
            raise ValueError(f"TIER_1_MLFF requires basis='N/A', got {basis!r}.")
        if step_deg is not None and not math.isclose(step_deg, 0.1, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(f"TIER_1_MLFF requires step_deg=0.1, got {step_deg!r}.")
        return TierSpec(
            tier_id=canonical.tier_id,
            rank=canonical.rank,
            engine="mlff_ase",
            method=chosen_method,
            basis="N/A",
            step_deg=0.1,
            approved_methods=canonical.approved_methods,
            anchor_targets=canonical.anchor_targets,
            notes=canonical.notes,
        )

    if method is not None and method not in canonical.approved_methods:
        raise ValueError(
            f"{tier_id} requires method in {canonical.approved_methods!r}, got {method!r}."
        )
    if engine is not None and engine != canonical.engine:
        raise ValueError(
            f"{tier_id} requires engine={canonical.engine!r}, got {engine!r}."
        )
    if basis is not None and basis != canonical.basis:
        raise ValueError(
            f"{tier_id} requires basis={canonical.basis!r}, got {basis!r}."
        )

    if tier_id == TIER_2_ID:
        if valley_step_deg is not None and not math.isclose(
            valley_step_deg, 1.0, rel_tol=0.0, abs_tol=1e-9
        ):
            raise ValueError(
                f"TIER_2_DFT requires valley_step_deg=1.0, got {valley_step_deg!r}."
            )
        if grid_2d_step_deg is not None and not math.isclose(
            grid_2d_step_deg, 5.0, rel_tol=0.0, abs_tol=1e-9
        ):
            raise ValueError(
                f"TIER_2_DFT requires grid_2d_step_deg=5.0 (legacy 15.0 deg retired), got {grid_2d_step_deg!r}."
            )

    return canonical


# ---------------------------------------------------------------------------
# Tier State & Strict PENDING / NaN Preservation
# ---------------------------------------------------------------------------


def _is_computed_energy(value: float | None) -> bool:
    """Return True iff value is a finite real float (not None and not NaN/Inf)."""
    if value is None:
        return False
    return isinstance(value, (int, float, np.floating)) and math.isfinite(float(value))


@dataclass
class TierEnergyRecord:
    """Tracks a single tier's energy state without fabricating uncomputed values."""

    tier_id: str
    energy_kcal: float | None = None
    status: ComputeStatus = "PENDING"
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        get_tier_spec(self.tier_id)
        if _is_computed_energy(self.energy_kcal):
            self.energy_kcal = float(self.energy_kcal)  # type: ignore[arg-type]
            self.status = "COMPUTED"
        else:
            if self.energy_kcal is not None and math.isnan(float(self.energy_kcal)):
                self.energy_kcal = math.nan
            else:
                self.energy_kcal = None
            self.status = "PENDING"


@dataclass
class PESHierarchyState:
    """Holds all four tier records for a geometry or PES point, preserving PENDING."""

    point_id: str
    angle_deg: float
    tiers: dict[str, TierEnergyRecord] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.angle_deg = float(self.angle_deg) % 360.0
        for tid in CANONICAL_TIER_ORDER:
            if tid not in self.tiers:
                self.tiers[tid] = TierEnergyRecord(tier_id=tid, energy_kcal=None, status="PENDING")

    def set_tier_energy(
        self,
        tier_id: str,
        energy_kcal: float | None,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Record a tier energy (or keep PENDING if None/NaN)."""
        self.tiers[tier_id] = TierEnergyRecord(
            tier_id=tier_id,
            energy_kcal=energy_kcal,
            metadata=dict(metadata) if metadata else {},
        )

    def highest_computed_tier(self) -> str | None:
        """Return the highest-rank tier_id with COMPUTED status, or None if all PENDING."""
        for tid in reversed(CANONICAL_TIER_ORDER):
            if self.tiers[tid].status == "COMPUTED":
                return tid
        return None


# ---------------------------------------------------------------------------
# Helgaker Two-Point CBS(aTZ, aQZ) Extrapolation & Tier 4 Triggering
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CBSExtrapolationResult:
    """Result of Helgaker two-point CBS(aTZ, aQZ) extrapolation."""

    status: ComputeStatus
    e_scf_cbs: float
    e_corr_cbs: float
    e_total_cbs: float
    scf_mode: SCFExtrapolationMode
    x1: int = 3
    x2: int = 4
    alpha: float = DEFAULT_SCF_ALPHA_ATZ_AQZ


def extrapolate_helgaker_cbs(
    e_scf_x1: float | None,
    e_corr_x1: float | None,
    e_scf_x2: float | None,
    e_corr_x2: float | None,
    *,
    x1: int = 3,
    x2: int = 4,
    scf_mode: SCFExtrapolationMode = "exponential",
    alpha: float = DEFAULT_SCF_ALPHA_ATZ_AQZ,
) -> CBSExtrapolationResult:
    """Compute Helgaker two-point CBS extrapolation (default X1=3 aTZ, X2=4 aQZ).

    Correlation energy uses Helgaker's X^-3 formula:
        E_corr^CBS = (X2^3 * E_corr(X2) - X1^3 * E_corr(X1)) / (X2^3 - X1^3)

    SCF energy uses either:
    - 'exponential': E_SCF(X) = E_SCF^CBS + A * exp(-alpha * sqrt(X))
      => E_SCF^CBS = (E_SCF(X2) - E_SCF(X1) * exp(-alpha * (sqrt(X2) - sqrt(X1))))
                     / (1 - exp(-alpha * (sqrt(X2) - sqrt(X1))))
    - 'aqz': E_SCF^CBS = E_SCF(X2) (uses larger basis SCF directly).

    If any input energy is None or NaN, returns PENDING with math.nan values.
    """
    if x1 <= 0 or x2 <= x1:
        raise ValueError(f"Cardinal numbers must satisfy 0 < x1 < x2; got x1={x1}, x2={x2}.")
    if scf_mode not in ("exponential", "aqz"):
        raise ValueError(f"Unsupported scf_mode {scf_mode!r}; expected 'exponential' or 'aqz'.")
    if scf_mode == "exponential" and alpha <= 0.0:
        raise ValueError(f"alpha must be positive for exponential SCF extrapolation; got {alpha}.")

    if not all(_is_computed_energy(v) for v in (e_scf_x1, e_corr_x1, e_scf_x2, e_corr_x2)):
        return CBSExtrapolationResult(
            status="PENDING",
            e_scf_cbs=math.nan,
            e_corr_cbs=math.nan,
            e_total_cbs=math.nan,
            scf_mode=scf_mode,
            x1=x1,
            x2=x2,
            alpha=alpha,
        )

    s1 = float(e_scf_x1)  # type: ignore[arg-type]
    c1 = float(e_corr_x1)  # type: ignore[arg-type]
    s2 = float(e_scf_x2)  # type: ignore[arg-type]
    c2 = float(e_corr_x2)  # type: ignore[arg-type]

    x1_cubed = float(x1**3)
    x2_cubed = float(x2**3)
    e_corr_cbs = (x2_cubed * c2 - x1_cubed * c1) / (x2_cubed - x1_cubed)

    if scf_mode == "aqz":
        e_scf_cbs = s2
    else:
        decay = math.exp(-alpha * (math.sqrt(x2) - math.sqrt(x1)))
        e_scf_cbs = (s2 - decay * s1) / (1.0 - decay)

    e_total_cbs = e_scf_cbs + e_corr_cbs
    return CBSExtrapolationResult(
        status="COMPUTED",
        e_scf_cbs=e_scf_cbs,
        e_corr_cbs=e_corr_cbs,
        e_total_cbs=e_total_cbs,
        scf_mode=scf_mode,
        x1=x1,
        x2=x2,
        alpha=alpha,
    )


def should_trigger_tier4(
    anchor_class: AnchorClass,
    barrier_kcal: float | None = None,
    tier2_tier3_delta_kcal: float | None = None,
    *,
    barrier_sensitivity_kcal: float = 0.5,
    min_relevant_barrier_kcal: float = 1.0,
) -> bool:
    """Decide whether a stationary point triggers Tier 4 DLPNO-CCSD(T1)/CBS anchoring.

    Tier 4 targets MIN and TS anchors only. Trigger conditions:
    - Non-stationary classes (HIGH_CURVATURE, GAP_FILL) never trigger Tier 4.
    - If `tier2_tier3_delta_kcal` is computed and |delta| >= `barrier_sensitivity_kcal`,
      trigger Tier 4 due to high method sensitivity.
    - If `barrier_kcal` is computed and barrier_kcal >= `min_relevant_barrier_kcal`
      for a TS/MIN pair with significant barrier, trigger Tier 4 when sensitivity is
      either above threshold or not yet ruled out (None).
    """
    if anchor_class not in ("MIN", "TS"):
        return False

    has_delta = _is_computed_energy(tier2_tier3_delta_kcal)
    has_barrier = _is_computed_energy(barrier_kcal)

    if has_delta and abs(float(tier2_tier3_delta_kcal)) >= barrier_sensitivity_kcal:  # type: ignore[arg-type]
        return True

    if has_barrier and float(barrier_kcal) >= min_relevant_barrier_kcal:  # type: ignore[arg-type]
        if not has_delta:
            return True

    return False


# ---------------------------------------------------------------------------
# Periodic 1D Stationary-Point & High-Curvature Detector
# ---------------------------------------------------------------------------


def circular_angle_diff(a_deg: float, b_deg: float) -> float:
    """Return shortest unsigned angular distance in [0, 180] degrees on a circle."""
    diff = abs((float(a_deg) - float(b_deg)) % 360.0)
    return min(diff, 360.0 - diff)


def _validate_periodic_profile(
    angles_deg: Sequence[float] | np.ndarray,
    energies_kcal: Sequence[float] | np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    """Validate and sort periodic 1D profile arrays on [0, 360)."""
    ang = np.asarray(angles_deg, dtype=float)
    eng = np.asarray(energies_kcal, dtype=float)
    if ang.ndim != 1 or eng.ndim != 1 or ang.size != eng.size:
        raise ValueError("angles_deg and energies_kcal must be 1D arrays of equal length.")
    if ang.size < 4:
        raise ValueError("Periodic profile requires at least 4 grid points.")
    if not (np.all(np.isfinite(ang)) and np.all(np.isfinite(eng))):
        raise ValueError("angles_deg and energies_kcal must contain only finite values.")

    wrapped = np.mod(ang, 360.0)
    order = np.argsort(wrapped)
    wrapped = wrapped[order]
    eng = eng[order]

    if np.any(np.diff(wrapped) <= 0.0):
        raise ValueError("angles_deg must be unique modulo 360 degrees.")
    return wrapped, eng


def _build_periodic_spline(angles_deg: np.ndarray, values: np.ndarray) -> CubicSpline:
    """Construct a C2 periodic cubic spline on [0, 360)."""
    x_ext = np.concatenate([angles_deg, [angles_deg[0] + 360.0]])
    y_ext = np.concatenate([values, [values[0]]])
    return CubicSpline(x_ext, y_ext, bc_type="periodic")


@dataclass(frozen=True)
class DetectedFeature:
    """A stationary point or high-curvature feature detected on a 1D periodic PES."""

    angle_deg: float
    energy_kcal: float
    curvature_kcal_per_deg2: float
    feature_class: Literal["MIN", "TS", "HIGH_CURVATURE"]


@dataclass(frozen=True)
class ProfileFeatures:
    """Collection of minima, TS candidates, and ranked high-curvature regions."""

    minima: tuple[DetectedFeature, ...]
    transition_states: tuple[DetectedFeature, ...]
    high_curvature: tuple[DetectedFeature, ...]


def detect_periodic_features(
    angles_deg: Sequence[float] | np.ndarray,
    energies_kcal: Sequence[float] | np.ndarray,
    *,
    min_separation_deg: float = 10.0,
    max_high_curvature: int = 12,
    exclude_stationary_from_curvature: bool = True,
) -> ProfileFeatures:
    """Detect all local minima (MIN), local maxima (TS), and ranked high-curvature regions.

    Operates circularly on [0, 360) so features at or across the 0/360 deg seam are
    detected identically to interior features.
    """
    if min_separation_deg < 0.0:
        raise ValueError("min_separation_deg must be non-negative.")

    ang, eng = _validate_periodic_profile(angles_deg, energies_kcal)
    spline = _build_periodic_spline(ang, eng)
    d2 = spline(ang, 2)

    prev_e = np.roll(eng, 1)
    next_e = np.roll(eng, -1)

    min_mask = (eng < prev_e) & (eng <= next_e)
    max_mask = (eng > prev_e) & (eng >= next_e)

    minima: list[DetectedFeature] = [
        DetectedFeature(
            angle_deg=float(ang[i]),
            energy_kcal=float(eng[i]),
            curvature_kcal_per_deg2=float(d2[i]),
            feature_class="MIN",
        )
        for i in np.flatnonzero(min_mask)
    ]
    transition_states: list[DetectedFeature] = [
        DetectedFeature(
            angle_deg=float(ang[i]),
            energy_kcal=float(eng[i]),
            curvature_kcal_per_deg2=float(d2[i]),
            feature_class="TS",
        )
        for i in np.flatnonzero(max_mask)
    ]

    ranked_indices = np.argsort(np.abs(d2))[::-1]
    selected_angles: list[float] = []
    if exclude_stationary_from_curvature:
        selected_angles.extend(f.angle_deg for f in minima)
        selected_angles.extend(f.angle_deg for f in transition_states)

    high_curv: list[DetectedFeature] = []
    for idx in ranked_indices:
        if len(high_curv) >= max_high_curvature:
            break
        candidate_angle = float(ang[idx])
        if any(
            circular_angle_diff(candidate_angle, existing) < min_separation_deg
            for existing in selected_angles
        ):
            continue
        selected_angles.append(candidate_angle)
        high_curv.append(
            DetectedFeature(
                angle_deg=candidate_angle,
                energy_kcal=float(eng[idx]),
                curvature_kcal_per_deg2=float(d2[idx]),
                feature_class="HIGH_CURVATURE",
            )
        )

    return ProfileFeatures(
        minima=tuple(minima),
        transition_states=tuple(transition_states),
        high_curvature=tuple(high_curv),
    )


# ---------------------------------------------------------------------------
# Iterative Adaptive PES Delta-Refiner
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class AnchorPoint:
    """A higher-tier anchor point on the periodic 1D PES."""

    angle_deg: float
    energy_kcal: float | None
    anchor_class: AnchorClass
    tier_id: str = TIER_3_ID

    @property
    def status(self) -> ComputeStatus:
        return "COMPUTED" if _is_computed_energy(self.energy_kcal) else "PENDING"


@dataclass(frozen=True)
class ConvergenceStep:
    """Record of one iterative delta-refinement evaluation."""

    iteration: int
    num_computed_anchors: int
    num_pending_anchors: int
    max_delta_kcal: float
    converged: bool
    status: ComputeStatus


class AdaptivePESConverger:
    """Iterative periodic delta-refiner for 1D valley PES profiles.

    Refines a dense lower-tier baseline E_base(theta) using an evolving set of
    higher-tier anchor points:
        Delta(theta_i) = E_high(theta_i) - E_base(theta_i)
        E^(k)_PES(theta) = E_base(theta) + Delta^(k)(theta)

    Convergence criterion:
        max_delta_kcal = max_theta |E^(k)(theta) - E^(k-1)(theta)| < threshold_kcal
    with default threshold_kcal = 0.05 kcal/mol.
    """

    def __init__(
        self,
        angles_deg: Sequence[float] | np.ndarray,
        base_energies_kcal: Sequence[float] | np.ndarray,
        *,
        threshold_kcal: float = DEFAULT_CONVERGENCE_THRESHOLD_KCAL,
        min_anchor_separation_deg: float = 2.0,
        target_tier_id: str = TIER_3_ID,
    ) -> None:
        if threshold_kcal <= 0.0:
            raise ValueError(f"threshold_kcal must be positive; got {threshold_kcal}.")
        if min_anchor_separation_deg <= 0.0:
            raise ValueError(
                f"min_anchor_separation_deg must be positive; got {min_anchor_separation_deg}."
            )
        get_tier_spec(target_tier_id)

        self.angles_deg, self.base_energies_kcal = _validate_periodic_profile(
            angles_deg, base_energies_kcal
        )
        self.threshold_kcal = float(threshold_kcal)
        self.min_anchor_separation_deg = float(min_anchor_separation_deg)
        self.target_tier_id = target_tier_id

        self._base_spline = _build_periodic_spline(self.angles_deg, self.base_energies_kcal)
        self._features = detect_periodic_features(
            self.angles_deg,
            self.base_energies_kcal,
            min_separation_deg=max(self.min_anchor_separation_deg, 5.0),
            max_high_curvature=36,
            exclude_stationary_from_curvature=True,
        )

        self._anchors: list[AnchorPoint] = []
        self._prev_pes: np.ndarray | None = None
        self._current_pes: np.ndarray | None = None
        self._history: list[ConvergenceStep] = []

    @property
    def features(self) -> ProfileFeatures:
        return self._features

    @property
    def anchors(self) -> tuple[AnchorPoint, ...]:
        return tuple(self._anchors)

    @property
    def history(self) -> tuple[ConvergenceStep, ...]:
        return tuple(self._history)

    @property
    def current_pes_kcal(self) -> np.ndarray | None:
        """Return current refined PES array, or None if no anchors are computed yet."""
        return None if self._current_pes is None else self._current_pes.copy()

    def _eval_base(self, angle_deg: float) -> float:
        x = float(angle_deg) % 360.0
        if x < self.angles_deg[0]:
            x += 360.0
        return float(self._base_spline(x))

    def _interpolate_periodic_delta(
        self, anchor_angles: np.ndarray, anchor_deltas: np.ndarray
    ) -> np.ndarray:
        """Interpolate periodic delta correction onto self.angles_deg.

        Uses:
        - constant shift for 1 anchor
        - periodic linear interpolation for 2 or 3 anchors
        - C2 periodic cubic spline for >= 4 anchors
        """
        n = anchor_angles.size
        if n == 1:
            return np.full_like(self.angles_deg, anchor_deltas[0], dtype=float)

        order = np.argsort(anchor_angles)
        x = anchor_angles[order]
        y = anchor_deltas[order]

        if n < 4:
            x_ext = np.concatenate([[x[-1] - 360.0], x, [x[0] + 360.0]])
            y_ext = np.concatenate([[y[-1]], y, [y[0]]])
            return np.interp(self.angles_deg, x_ext, y_ext)

        spline = _build_periodic_spline(x, y)
        eval_x = np.where(self.angles_deg < x[0], self.angles_deg + 360.0, self.angles_deg)
        return np.asarray(spline(eval_x), dtype=float)

    def add_anchors(self, anchors: Sequence[AnchorPoint]) -> ConvergenceStep:
        """Add or update anchor points and run one delta-refinement step.

        Anchors with None or NaN energy are stored strictly as PENDING and excluded
        from interpolation. If zero computed anchors exist, PES remains None/PENDING
        and max_delta_kcal is math.nan.
        """
        for incoming in anchors:
            norm_angle = float(incoming.angle_deg) % 360.0
            normalized = AnchorPoint(
                angle_deg=norm_angle,
                energy_kcal=(
                    float(incoming.energy_kcal)
                    if _is_computed_energy(incoming.energy_kcal)
                    else (
                        math.nan
                        if incoming.energy_kcal is not None
                        and math.isnan(float(incoming.energy_kcal))
                        else None
                    )
                ),
                anchor_class=incoming.anchor_class,
                tier_id=incoming.tier_id,
            )
            replaced = False
            for idx, existing in enumerate(self._anchors):
                if circular_angle_diff(existing.angle_deg, norm_angle) < 1e-6:
                    self._anchors[idx] = normalized
                    replaced = True
                    break
            if not replaced:
                self._anchors.append(normalized)

        computed = [a for a in self._anchors if a.status == "COMPUTED"]
        pending = [a for a in self._anchors if a.status == "PENDING"]

        iteration = len(self._history) + 1
        if not computed:
            step = ConvergenceStep(
                iteration=iteration,
                num_computed_anchors=0,
                num_pending_anchors=len(pending),
                max_delta_kcal=math.nan,
                converged=False,
                status="PENDING",
            )
            self._history.append(step)
            return step

        anchor_angles = np.array([a.angle_deg for a in computed], dtype=float)
        anchor_deltas = np.array(
            [float(a.energy_kcal) - self._eval_base(a.angle_deg) for a in computed],  # type: ignore[arg-type]
            dtype=float,
        )

        delta_grid = self._interpolate_periodic_delta(anchor_angles, anchor_deltas)
        new_pes = self.base_energies_kcal + delta_grid

        if self._current_pes is None:
            max_delta = math.nan
            converged = False
        else:
            max_delta = float(np.max(np.abs(new_pes - self._current_pes)))
            converged = max_delta < self.threshold_kcal and self._all_stationary_anchored()

        self._prev_pes = self._current_pes
        self._current_pes = new_pes

        step = ConvergenceStep(
            iteration=iteration,
            num_computed_anchors=len(computed),
            num_pending_anchors=len(pending),
            max_delta_kcal=max_delta,
            converged=converged,
            status="COMPUTED",
        )
        self._history.append(step)
        return step

    def _all_stationary_anchored(self) -> bool:
        computed_angles = [a.angle_deg for a in self._anchors if a.status == "COMPUTED"]
        if not computed_angles:
            return False
        stationary = list(self._features.minima) + list(self._features.transition_states)
        for feat in stationary:
            if not any(
                circular_angle_diff(feat.angle_deg, ca) <= self.min_anchor_separation_deg
                for ca in computed_angles
            ):
                return False
        return True

    def propose_next_anchors(self, batch_size: int = 1) -> list[tuple[float, AnchorClass]]:
        """Propose next anchor angles in priority order:

        1. Unanchored stationary minima (MIN) and transition states (TS).
        2. Curvature-and-gap-weighted high-curvature points (HIGH_CURVATURE),
           scoring by (|d2E/dtheta2| + eps) * dist_to_nearest_anchor^2 so new
           anchors target high-curvature interiors of unanchored intervals rather
           than clustering next to already-anchored stationary points.
        3. Largest circular angular-gap midpoints (GAP_FILL).
        """
        if batch_size <= 0:
            raise ValueError("batch_size must be positive.")

        occupied = [a.angle_deg for a in self._anchors]
        proposals: list[tuple[float, AnchorClass]] = []

        def _is_far_enough(angle: float) -> bool:
            return all(
                circular_angle_diff(angle, occ) >= self.min_anchor_separation_deg
                for occ in occupied
            )

        # Priority 1: Unanchored MIN then TS
        for feat in list(self._features.minima) + list(self._features.transition_states):
            if len(proposals) >= batch_size:
                return proposals
            if _is_far_enough(feat.angle_deg):
                occupied.append(feat.angle_deg)
                proposals.append((feat.angle_deg, feat.feature_class))

        # Priority 2: Curvature-weighted gap pick on current PES (or baseline if none yet)
        ref_energies = self._current_pes if self._current_pes is not None else self.base_energies_kcal
        curv_spline = _build_periodic_spline(self.angles_deg, ref_energies)
        abs_curv = np.abs(curv_spline(self.angles_deg, 2))
        eps = float(np.mean(abs_curv)) * 0.1 + 1e-6

        if occupied and len(proposals) < batch_size:
            occ_arr = np.asarray(occupied, dtype=float)
            diff_mat = np.abs((self.angles_deg[:, None] - occ_arr[None, :]) % 360.0)
            dist_mat = np.minimum(diff_mat, 360.0 - diff_mat)
            min_dist = np.min(dist_mat, axis=1)
            scores = (abs_curv + eps) * (min_dist**2)
            scores = np.where(min_dist >= self.min_anchor_separation_deg, scores, -1.0)
            best_idx = int(np.argmax(scores))
            if scores[best_idx] > 0.0:
                cand = float(self.angles_deg[best_idx])
                occupied.append(cand)
                proposals.append((cand, "HIGH_CURVATURE"))

        # Priority 3: Largest circular gap midpoints
        while len(proposals) < batch_size:
            if not occupied:
                cand = float(self.angles_deg[0])
                occupied.append(cand)
                proposals.append((cand, "GAP_FILL"))
                continue
            sorted_occ = sorted(occupied)
            gaps: list[tuple[float, float]] = []
            for i in range(len(sorted_occ)):
                a = sorted_occ[i]
                b = sorted_occ[(i + 1) % len(sorted_occ)]
                gap = (b - a) % 360.0
                if gap == 0.0:
                    gap = 360.0
                mid = (a + 0.5 * gap) % 360.0
                gaps.append((gap, mid))
            gaps.sort(key=lambda item: item[0], reverse=True)
            best_gap, best_mid = gaps[0]
            if best_gap < 2.0 * self.min_anchor_separation_deg:
                break
            occupied.append(best_mid)
            proposals.append((best_mid, "GAP_FILL"))

        return proposals


# ---------------------------------------------------------------------------
# Real Input-Deck & Job-Spec Generators
# ---------------------------------------------------------------------------


def _format_xyz_block(
    charge: int,
    multiplicity: int,
    xyz_coords: Sequence[tuple[str, float, float, float]] | None = None,
    xyz_file: str | None = None,
) -> str:
    """Format an ORCA * xyz ... * or * xyzfile ... block."""
    if xyz_coords is not None and xyz_file is not None:
        raise ValueError("Provide either xyz_coords or xyz_file, not both.")
    if xyz_coords is None and xyz_file is None:
        raise ValueError("Must provide either xyz_coords or xyz_file.")
    if xyz_file is not None:
        return f"* xyzfile {charge} {multiplicity} {xyz_file}"

    lines = [f"* xyz {charge} {multiplicity}"]
    for symbol, x, y, z in xyz_coords:  # type: ignore[union-attr]
        lines.append(f"  {symbol:<2s} {x:14.8f} {y:14.8f} {z:14.8f}")
    lines.append("*")
    return "\n".join(lines)


def validate_orca_gpu_keywords(
    keywords: Sequence[str],
    *,
    use_gpu: bool = True,
    engine: str = ORCA_ENGINE_LABEL,
) -> list[str]:
    """Deterministic fail-closed EXIT 409 guard for unsupported ORCA 7.0.0 GPU keywords.

    Rejects unsupported ORCA GPU keywords (e.g. NumFreq, CCSD(T), MP2, NEB-TS)
    when ``use_gpu=True`` and targeting ORCA, raising ValueError with
    ``EXIT 409`` / ``EXIT_409_GPU_BANNED_KEYWORD``.
    Valid CPU ORCA 7.0.0 runs (``use_gpu=False``) and non-ORCA engines
    (such as Tier-2 ``GPU4PySCF``) are unaffected.
    """
    tokens: list[str] = []
    for kw in keywords:
        if not isinstance(kw, str):
            continue
        for tok in kw.split():
            stripped = tok.strip()
            if stripped:
                tokens.append(stripped)

    if not use_gpu or "ORCA" not in engine.upper():
        return tokens

    banned_found: list[str] = []
    for tok in tokens:
        upper = tok.upper()
        if (
            upper in ORCA_GPU_BANNED_KEYWORDS
            or "CCSD(T)" in upper
            or upper == "MP2"
            or upper.endswith("-MP2")
        ):
            banned_found.append(tok)

    if banned_found:
        raise ValueError(
            f"EXIT 409 ({EXIT_409_GPU_BANNED_KEYWORD}): unsupported ORCA GPU keyword(s) "
            f"{banned_found!r} when targeting ORCA 7.0.0 GPU mode; run on CPU (use_gpu=False) "
            "or use supported ORCA GPU DFT/RI-JK keywords."
        )
    return tokens


def render_orca_revdsd_deck(
    *,
    job_type: Literal["opt_freq", "neb_ts"] = "opt_freq",
    charge: int = 0,
    multiplicity: int = 1,
    nprocs: int = 8,
    maxcore_mb: int = 4000,
    xyz_coords: Sequence[tuple[str, float, float, float]] | None = None,
    xyz_file: str | None = None,
    neb_end_xyz_file: str | None = None,
    neb_ts_guess_xyz_file: str | None = None,
    neb_nimages: int = 8,
    counterpoise_5leg: bool = True,
    use_gpu: bool = False,
    extra_keywords: Sequence[str] = (),
) -> str:
    """Render an ORCA 7.0.0 Tier 3 revDSD-PBEP86-D4/2021 jun-cc-pV(T+d)Z input deck (OWN-319 T-C03).

    Locks Stage 06/07 & Pipeline 6.0.0 invariants:
    - Exact header: revDSD-PBEP86-D4/2021 jun-cc-pV(T+d)Z aug-cc-pVTZ/C def2/J RIJCOSX
      DefGrid3 VeryTightSCF VeryTightOpt (or NEB-TS) FrozenCore NoUseSym Mass2016
    - Emits ORCA 7.0.0 PZ81 parity header (never mix with ORCA 6.1.1 VWN5 energies).
    - Bans duplicate D4 tokens, bans NoFrozenCore on valence basis (GAP-07),
      and bans nonexistent jun-cc-pVTZ/C (DRIFT-16).
    - Emits §4.4 %geom tolerances, %mp2 Density Relaxed end, and central-diff %freq.
    """
    if job_type not in ("opt_freq", "neb_ts"):
        raise ValueError(f"Unsupported job_type {job_type!r}; expected 'opt_freq' or 'neb_ts'.")
    if nprocs <= 0 or maxcore_mb <= 0:
        raise ValueError("nprocs and maxcore_mb must be positive integers.")
    if job_type == "neb_ts" and not neb_end_xyz_file:
        raise ValueError("neb_ts job_type requires neb_end_xyz_file.")

    sanitized_extra: list[str] = []
    for kw in extra_keywords:
        tok = kw.strip()
        if not tok:
            continue
        upper = tok.upper()
        if upper in ("D4", "-D4", "D3BJ", "D3ZERO"):
            raise ValueError(
                f"Forbidden duplicate/conflicting dispersion keyword {tok!r}; "
                "revDSD-PBEP86-D4/2021 already includes D4."
            )
        if upper == "NOFROZENCORE":
            raise ValueError(
                "GAP-07 violation: NoFrozenCore is forbidden on valence jun-cc-pV(T+d)Z basis."
            )
        if upper == "JUN-CC-PVTZ/C":
            raise ValueError(
                "DRIFT-16 violation: jun-cc-pVTZ/C does not exist in ORCA 7.0.0; use aug-cc-pVTZ/C."
            )
        sanitized_extra.append(tok)

    keywords = [
        "revDSD-PBEP86-D4/2021",
        "jun-cc-pV(T+d)Z",
        "aug-cc-pVTZ/C",
        "def2/J",
        "RIJCOSX",
        "DefGrid3",
        "VeryTightSCF",
    ]
    if job_type == "opt_freq":
        keywords.extend(["VeryTightOpt", "FrozenCore", "NoUseSym", "Mass2016", "NumFreq"])
    else:
        keywords.extend(["NEB-TS", "FrozenCore", "NoUseSym", "Mass2016", "NumFreq"])
    keywords.extend(sanitized_extra)
    if use_gpu:
        validate_orca_gpu_keywords(keywords, use_gpu=True, engine=ORCA_ENGINE_LABEL)

    lines = [
        "# CoChem-TOPOS Tier 3 (ORCA 7.0.0, OWN-319 Stage 06/07): revDSD-PBEP86-D4/2021 / jun-cc-pV(T+d)Z",
        f"# ORCA 7.0.0 PZ81 parity note: {ORCA_7_PZ81_PARITY_NOTE}",
        f"# Matrix: {MATRIX_VERSION_ID} | COCHEM_GCP_COMPUTE_FROZEN={COCHEM_GCP_COMPUTE_FROZEN}",
        f"# 5-leg vertical counterpoise protocol: {'ENABLED' if counterpoise_5leg else 'DISABLED'}",
        "! " + " ".join(keywords),
        "",
        "%pal",
        f"  nprocs {nprocs}",
        "end",
        f"%maxcore {maxcore_mb}",
        "",
        "%geom",
        "  TolE 1e-7",
        "  TolMaxG 1e-5",
        "end",
        "",
        "%mp2",
        "  Density Relaxed",
        "end",
        "",
        "%freq",
        "  CentralDiff true",
        "  Increment 0.005",
        "  Restart true",
        "end",
    ]

    if job_type == "neb_ts":
        lines.extend(
            [
                "",
                "%neb",
                f'  NEB_End_XYZFile "{neb_end_xyz_file}"',
                f"  NImages {neb_nimages}",
            ]
        )
        if neb_ts_guess_xyz_file:
            lines.append(f'  NEB_TS_XYZFile "{neb_ts_guess_xyz_file}"')
        lines.append("end")

    lines.extend(["", _format_xyz_block(charge, multiplicity, xyz_coords, xyz_file), ""])
    return "\n".join(lines)


def render_orca_tier4a_canonical_deck(
    *,
    mode: Literal["cbs_atz_aqz", "f12_ri"] = "cbs_atz_aqz",
    n_basis: int = 350,
    charge: int = 0,
    multiplicity: int = 1,
    nprocs: int = 16,
    maxcore_mb: int = 7000,
    xyz_coords: Sequence[tuple[str, float, float, float]] | None = None,
    xyz_file: str | None = None,
    use_gpu: bool = False,
    extra_keywords: Sequence[str] = (),
) -> dict[str, str]:
    """Render ORCA 7.0.0 Tier 4A canonical CCSD(T)/CBS(aTZ,aQZ) or CCSD(T)-F12/RI decks (<= 600 bf).

    Enforces OWN-319 Stage 08 DLPNOExclusionFirewall (EXIT 408), ORCA 7.0.0 PZ81 parity, and mandatory FrozenCore.
    """
    if nprocs <= 0 or maxcore_mb <= 0:
        raise ValueError("nprocs and maxcore_mb must be positive integers.")
    if n_basis <= 0 or n_basis > TIER4_CANONICAL_BF_THRESHOLD:
        raise ValueError(
            f"Tier 4A canonical CCSD(T) requires 1 <= n_basis <= {TIER4_CANONICAL_BF_THRESHOLD}, "
            f"got {n_basis}; route > {TIER4_CANONICAL_BF_THRESHOLD} bf to Tier 4B."
        )
    if mode not in ("cbs_atz_aqz", "f12_ri"):
        raise ValueError(f"Unsupported Tier 4A mode {mode!r}; expected 'cbs_atz_aqz' or 'f12_ri'.")

    sanitized_extra: list[str] = []
    for kw in extra_keywords:
        tok = kw.strip()
        if not tok:
            continue
        if "DLPNO" in tok.upper():
            raise ValueError(
                f"EXIT 408 (DLPNOExclusionFirewall): forbidden DLPNO token {tok!r} in Tier 4A canonical deck."
            )
        if tok.upper() == "NOFROZENCORE":
            raise ValueError("GAP-07 violation: FrozenCore is mandatory on valence basis sets.")
        sanitized_extra.append(tok)

    xyz_block = _format_xyz_block(charge, multiplicity, xyz_coords, xyz_file)

    if mode == "f12_ri":
        keywords = [
            "CCSD(T)-F12/RI",
            "cc-pVTZ-F12",
            "cc-pVTZ-F12-CABS",
            "aug-cc-pVTZ/C",
            "VeryTightSCF",
            "FrozenCore",
            "SP",
            "NoUseSym",
            "Mass2016",
            *sanitized_extra,
        ]
        if use_gpu:
            validate_orca_gpu_keywords(keywords, use_gpu=True, engine=ORCA_ENGINE_LABEL)
        lines = [
            "# CoChem-TOPOS Tier 4A (ORCA 7.0.0, <=600 bf): Canonical CCSD(T)-F12/RI",
            f"# ORCA 7.0.0 PZ81 parity note: {ORCA_7_PZ81_PARITY_NOTE}",
            "# Multireference diagnostics gate: T1 < 0.02, D1 < 0.05 | EXIT 408 canonical-only VdW firewall",
            "! " + " ".join(keywords),
            "",
            "%pal",
            f"  nprocs {nprocs}",
            "end",
            f"%maxcore {maxcore_mb}",
            "",
            xyz_block,
            "",
        ]
        return {"F12": "\n".join(lines)}

    basis_pairs = {
        "aTZ": "aug-cc-pV(T+d)Z",
        "aQZ": "aug-cc-pV(Q+d)Z",
    }
    decks: dict[str, str] = {}
    for label, basis in basis_pairs.items():
        keywords = [
            "CCSD(T)",
            basis,
            "VeryTightSCF",
            "FrozenCore",
            "SP",
            "NoUseSym",
            "Mass2016",
            *sanitized_extra,
        ]
        if use_gpu:
            validate_orca_gpu_keywords(keywords, use_gpu=True, engine=ORCA_ENGINE_LABEL)
        lines = [
            f"# CoChem-TOPOS Tier 4A (ORCA 7.0.0, <=600 bf): Canonical CCSD(T) {basis}",
            f"# ORCA 7.0.0 PZ81 parity note: {ORCA_7_PZ81_PARITY_NOTE}",
            "# External CBS(3,4): alpha_HF=5.46/5.79, beta_corr=3.0/3.05; Gate: T1 < 0.02, D1 < 0.05 | EXIT 408 canonical-only firewall",
            "! " + " ".join(keywords),
            "",
            "%pal",
            f"  nprocs {nprocs}",
            "end",
            f"%maxcore {maxcore_mb}",
        ]
        if n_basis > 300:
            lines.extend(["", "%mdci", "  KCOpt KC_AOBLAS", "end"])
        lines.extend(["", xyz_block, ""])
        decks[label] = "\n".join(lines)
    return decks


def render_orca_tier4b_dlpno_deck(
    *,
    n_basis: int = 750,
    charge: int = 0,
    multiplicity: int = 1,
    nprocs: int = 16,
    maxcore_mb: int = 7000,
    xyz_coords: Sequence[tuple[str, float, float, float]] | None = None,
    xyz_file: str | None = None,
    use_gpu: bool = False,
    extra_keywords: Sequence[str] = (),
) -> dict[str, str]:
    """Render ORCA 7.0.0 Tier 4B DLPNO-CCSD(T1)/VeryTightPNO/CPS(7/8) decks (> 600 bf clusters only).

    Raises EXIT 408 if n_basis <= 600 (small vdW dimers must use Tier 4A canonical CCSD(T)).
    """
    if nprocs <= 0 or maxcore_mb <= 0:
        raise ValueError("nprocs and maxcore_mb must be positive integers.")
    if n_basis <= TIER4_CANONICAL_BF_THRESHOLD:
        raise ValueError(
            f"EXIT 408 (DLPNOExclusionFirewall): n_basis={n_basis} <= {TIER4_CANONICAL_BF_THRESHOLD}; "
            "small noncovalent dimers MUST use Tier 4A canonical CCSD(T)/CBS or CCSD(T)-F12/RI."
        )

    xyz_block = _format_xyz_block(charge, multiplicity, xyz_coords, xyz_file)
    basis_pairs = {
        "aTZ": ("aug-cc-pVTZ", "aug-cc-pVTZ/C"),
        "aQZ": ("aug-cc-pVQZ", "aug-cc-pVQZ/C"),
    }
    pno_cutoffs = {"pno7": "1e-7", "pno8": "1e-8"}

    decks: dict[str, str] = {}
    for b_label, (basis, aux_c) in basis_pairs.items():
        for p_label, tcut in pno_cutoffs.items():
            keywords = [
                "DLPNO-CCSD(T1)",
                "VeryTightPNO",
                basis,
                aux_c,
                "VeryTightSCF",
                "FrozenCore",
                "SP",
                "NoUseSym",
                "Mass2016",
            ]
            keywords.extend(kw.strip() for kw in extra_keywords if kw.strip())
            if use_gpu:
                validate_orca_gpu_keywords(keywords, use_gpu=True, engine=ORCA_ENGINE_LABEL)
            lines = [
                f"# CoChem-TOPOS Tier 4B (ORCA 7.0.0, >600 bf): DLPNO-CCSD(T1)/VeryTightPNO CPS(7/8) {basis} ({p_label})",
                f"# ORCA 7.0.0 PZ81 parity note: {ORCA_7_PZ81_PARITY_NOTE}",
                "! " + " ".join(keywords),
                "",
                "%pal",
                f"  nprocs {nprocs}",
                "end",
                f"%maxcore {maxcore_mb}",
                "",
                "%mdci",
                f"  TCutPNO {tcut}",
                "end",
                "",
                xyz_block,
                "",
            ]
            decks[f"{b_label}_{p_label}"] = "\n".join(lines)
    return decks


def render_orca_dlpno_cbs_decks(
    *,
    n_basis: int = 750,
    charge: int = 0,
    multiplicity: int = 1,
    nprocs: int = 16,
    maxcore_mb: int = 7000,
    xyz_coords: Sequence[tuple[str, float, float, float]] | None = None,
    xyz_file: str | None = None,
    extra_keywords: Sequence[str] = (),
) -> dict[str, str]:
    """Backward-compatible alias delegating to Tier 4B (>600 bf) VeryTightPNO/CPS(7/8) decks."""
    return render_orca_tier4b_dlpno_deck(
        n_basis=n_basis,
        charge=charge,
        multiplicity=multiplicity,
        nprocs=nprocs,
        maxcore_mb=maxcore_mb,
        xyz_coords=xyz_coords,
        xyz_file=xyz_file,
        extra_keywords=extra_keywords,
    )


def build_gpu4pyscf_wb97xv_spec(
    *,
    molecule_id: str,
    scan_mode: Literal["valley_1d", "grid_2d"] = "valley_1d",
    angles_deg: Sequence[float] | None = None,
    charge: int = 0,
    multiplicity: int = 1,
    geometry_xyz: Sequence[tuple[str, float, float, float]] | None = None,
    elements: Sequence[str] | None = None,
    conv_tol: float = 1e-11,
    grids: tuple[int, int] = (99, 590),
    nlcgrids: tuple[int, int] = (75, 302),
    auxbasis: str = "def2-universal-jkfit",
    hess_auxbasis_response: int = 2,
    gpu_model: str = "A100",
    fp64_only: bool = True,
) -> dict[str, Any]:
    """Build a structured GPU4PySCF Tier 2 job specification for wB97X-V (OWN-319 Stage 04 / T-C02).

    Locks Stage 04 keywords: density_fit='def2-universal-jkfit', grids=(99,590),
    nlcgrids=(75,302), conv_tol<=1e-11, hess.auxbasis_response=2, FP64 GPUs only
    (banning Colab T4/FP32 with EXIT_405), def2-TZVPPD for anions (GAP-05), and
    automatic rare-gas bypass (Ar-SO2, He-SO2).
    """
    if not molecule_id or not molecule_id.strip():
        raise ValueError("molecule_id must be a non-empty string.")
    if scan_mode not in ("valley_1d", "grid_2d"):
        raise ValueError(f"Unsupported scan_mode {scan_mode!r}; expected 'valley_1d' or 'grid_2d'.")
    if not fp64_only or gpu_model.strip() in BANNED_TIER2_GPUS:
        raise ValueError(
            f"EXIT_405: Colab T4 / FP32 GPU execution is permanently banned for Tier 2 wB97X-V "
            f"(got gpu_model={gpu_model!r}, fp64_only={fp64_only!r}); use one of {sorted(ALLOWED_TIER2_GPUS)}."
        )
    if conv_tol > 1e-11:
        raise ValueError(f"OWN-319 Stage 04 requires conv_tol <= 1e-11, got {conv_tol!r}.")
    if hess_auxbasis_response != 2:
        raise ValueError(f"OWN-319 Stage 04 requires hess_auxbasis_response == 2, got {hess_auxbasis_response!r}.")

    tier2 = validate_tier_config(
        TIER_2_ID,
        method="wB97X-V",
        engine="GPU4PySCF",
        basis="def2-TZVPP",
        valley_step_deg=1.0,
        grid_2d_step_deg=5.0,
    )

    step = tier2.valley_step_deg if scan_mode == "valley_1d" else tier2.grid_2d_step_deg
    assert step is not None

    if angles_deg is None:
        resolved_angles = [float(a) for a in np.arange(0.0, 360.0, step)]
    else:
        resolved_angles = [float(a) % 360.0 for a in angles_deg]

    # GAP-05: Anion diffuse promotion & rare-gas bypass
    resolved_basis = "def2-TZVPPD" if int(charge) < 0 else tier2.basis
    inferred_elems = set(e.strip().capitalize() for e in (elements or ()) if e and e.strip())
    for sym, _, _, _ in (geometry_xyz or ()):
        inferred_elems.add(sym.strip().capitalize())
    rare_gases = sorted(inferred_elems & RARE_GAS_ELEMENTS)
    bypass_tier2 = bool(rare_gases)

    return {
        "schema": "cochem-topos-gpu4pyscf-job/2",
        "matrix_version_id": MATRIX_VERSION_ID,
        "cochem_gcp_compute_frozen": COCHEM_GCP_COMPUTE_FROZEN,
        "orca_version": ORCA_VERSION,
        "tier_id": tier2.tier_id,
        "engine": tier2.engine,
        "method": tier2.method,
        "xc": "wB97X-V",
        "nlc": "VV10",
        "basis": resolved_basis,
        "molecule_id": molecule_id.strip(),
        "scan_mode": scan_mode,
        "valley_step_deg": tier2.valley_step_deg,
        "grid_2d_step_deg": tier2.grid_2d_step_deg,
        "active_step_deg": step,
        "angles_deg": resolved_angles,
        "charge": int(charge),
        "multiplicity": int(multiplicity),
        "spin": int(multiplicity) - 1,
        "geometry_xyz": [
            {"symbol": sym, "x": float(x), "y": float(y), "z": float(z)}
            for sym, x, y, z in (geometry_xyz or ())
        ],
        "gpu_policy": {
            "gpu_model": gpu_model.strip(),
            "fp64_only": True,
            "banned_gpus": sorted(BANNED_TIER2_GPUS),
        },
        "scf": {
            "conv_tol": float(conv_tol),
            "grids": list(grids),
            "nlcgrids": list(nlcgrids),
            "density_fit": True,
            "auxbasis": auxbasis,
            "hess_auxbasis_response": int(hess_auxbasis_response),
        },
        "bypass_tier2": bypass_tier2,
        "bypass_reason": (
            f"GAP-05 rare-gas bypass ({rare_gases}): route directly to Tier 3/4A ab initio"
            if bypass_tier2
            else None
        ),
        "status": "BYPASSED" if bypass_tier2 else "PENDING",
        "energies_kcal": None,
    }
