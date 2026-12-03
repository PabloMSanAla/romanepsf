"""
PyTorch-Accelerated 2D Extended PSF Synthesis and Multi-Tier Blending.

Constructs 2D tier-specific PSFs using robust outlier-clipped tensor stacking,
determines cross-tier flux normalization factors in unsaturated overlap annuli
via radial profiling (profile.py), and stitches Faint (core), Medium (transition),
and Bright (wings + 6-fold diffraction spikes) into a seamless 2D extended PSF.

STRICT SCIENTIFIC CONSTRAINT:
Preserves full 2D spatial structure and 2D diffraction spikes without radial
circularization or azimuthal averaging. 1D radial profiles are strictly reserved
for saturation plateau detection and cross-tier flux scaling factors.
"""

from typing import Dict, List, Tuple, Optional, Any, Union
from datetime import datetime, timezone
from pathlib import Path
import copy
import logging
import os
import numpy as np
import torch
from astropy.io import fits
from astropy.table import Table

logger = logging.getLogger("romanepsf.assembly")

from romanepsf import __version__
from romanepsf.masking import ROMAN_BASE_SPIKE_ANGLES_DEG, NOMINAL_DETECTOR_OFFSET_DEG
from romanepsf.stamps import StellarStamp
from romanepsf.profile import elliptical_profile, get_geometric_radial_bins
from romanepsf.config import resolve_device, AssemblySection, OverlapAnnulusConfig


# Conservative peak bytes per (stamp, pixel) inside a PyTorch stacking strip:
# float32 data (4B) + bool mask (1B) + diff (4B) + nanmedian sort scratch (8B)
# + outlier/keep masks (2B) + IVW w_masked/val_clean (8B) + overhead -> 32 bytes.
_BYTES_PER_STAMP_PIXEL: int = 32


def get_available_memory_bytes(
    device: Union[str, torch.device] = "cpu",
    memory_fraction: float = 0.70,
    max_memory_bytes: Optional[int] = None,
) -> int:
    """
    Query live free memory on the target compute device and return the usable
    stacking memory budget = available_bytes * memory_fraction.

    - CUDA: uses torch.cuda.mem_get_info(device)[0] (free VRAM).
    - CPU / MPS: uses psutil.virtual_memory().available (with os.sysconf fallback).
    - If max_memory_bytes is explicitly supplied, returns that cap directly.
    """
    if max_memory_bytes is not None and int(max_memory_bytes) > 0:
        return max(int(max_memory_bytes), 16 * 1024 * 1024)

    dev = resolve_device(device) if isinstance(device, str) else device
    frac = float(np.clip(memory_fraction, 0.10, 0.95))
    avail: Optional[int] = None

    if dev.type == "cuda" and torch.cuda.is_available():
        try:
            free_vram, _ = torch.cuda.mem_get_info(dev)
            avail = int(free_vram)
        except Exception:
            avail = None

    if avail is None:
        try:
            import psutil
            avail = int(psutil.virtual_memory().available)
        except Exception:
            try:
                avail = int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_AVPHYS_PAGES"))
            except Exception:
                avail = 8 * 1024 ** 3  # 8 GB conservative fallback

    return max(int(avail * frac), 64 * 1024 * 1024)


def plan_stacking_strips(
    stamp_bounds: List[Tuple[int, int, int, int]],
    max_sz: int,
    budget_bytes: int,
    bytes_per_stamp_pixel: int = _BYTES_PER_STAMP_PIXEL,
) -> List[Tuple[int, int, List[int], int, int]]:
    """
    Partition [0, max_sz) into horizontal row strips adapted to both:
    1. Variable stamp footprints (outer strips exclude small stamps that do not reach those rows).
    2. Live available RAM / VRAM budget (huge strips on 512 GB servers, compact strips on 16 GB laptops).

    Returns a list of (row0, row1, active_stamp_indices, col0, col1) tuples.
    """
    if not stamp_bounds or max_sz <= 0:
        return []

    # Step 1: Identify coarse footprint bands when stamp sizes vary substantially
    y_spans = [y1 - y0 for (y0, y1, _, _) in stamp_bounds]
    min_span = min(y_spans)
    bands: List[Tuple[int, int]] = []

    if min_span < int(0.85 * max_sz) and len(stamp_bounds) >= 2:
        # Collect unique footprint edges and coalesce narrow gaps (< 16 px)
        edges = sorted({0, max_sz} | {y0 for (y0, _, _, _) in stamp_bounds} | {y1 for (_, y1, _, _) in stamp_bounds})
        coalesced = [edges[0]]
        for e in edges[1:]:
            if e == max_sz or (e - coalesced[-1]) >= 16:
                coalesced.append(e)
        if coalesced[-1] != max_sz:
            coalesced[-1] = max_sz
        for a, b in zip(coalesced[:-1], coalesced[1:]):
            if b > a:
                bands.append((a, b))
    else:
        bands = [(0, max_sz)]

    # Step 2: Subdivide each band according to live memory budget & active stamps in that band
    strips: List[Tuple[int, int, List[int], int, int]] = []
    for b0, b1 in bands:
        active = [idx for idx, (y0, y1, _, _) in enumerate(stamp_bounds) if (y1 > b0 and y0 < b1)]
        if not active:
            continue
        col0 = min(stamp_bounds[i][2] for i in active)
        col1 = max(stamp_bounds[i][3] for i in active)
        active_w = max(col1 - col0, 1)
        bytes_per_row = max(len(active) * active_w * int(bytes_per_stamp_pixel), 1)
        max_rows = max(16, int(budget_bytes // bytes_per_row))

        r = b0
        while r < b1:
            r_end = min(b1, r + max_rows)
            # Re-check active stamps for sub-strip in case of partial overlap
            sub_active = [i for i in active if (stamp_bounds[i][1] > r and stamp_bounds[i][0] < r_end)]
            if sub_active:
                sc0 = min(stamp_bounds[i][2] for i in sub_active)
                sc1 = max(stamp_bounds[i][3] for i in sub_active)
                strips.append((r, r_end, sub_active, sc0, sc1))
            r = r_end

    return strips


def stack_tier_stamps_torch(
    stamp_list: List[StellarStamp],
    device: Union[str, torch.device] = "cpu",
    sigma_clip: float = 3.0,
    weighting: str = "unweighted",
    return_variance: bool = False,
    memory_fraction: float = 0.70,
    num_workers: Optional[int] = None,
    max_memory_bytes: Optional[int] = None,
    max_rel_weight: float = 1e4,
) -> Union[Tuple[np.ndarray, np.ndarray], Tuple[np.ndarray, np.ndarray, np.ndarray]]:
    """
    Stack aligned stamps within a tier using RAM- and CPU-adaptive PyTorch tensor stacking
    with outlier rejection and optional inverse-variance weighting.

    Automatically scales to available hardware:
    - Queries live available RAM (or CUDA VRAM) * memory_fraction to size horizontal strips.
    - Uses all requested CPU threads via PyTorch OpenMP (num_workers or os.cpu_count()) on CPU.
    - Excludes smaller stamps from outer strips they do not cover, eliminating NaN-padding bloat.
    - Produces mathematically identical results regardless of strip count.

    Supports both unweighted nanmedian stacking ('unweighted') and inverse-variance weighted
    stacking in normalized PSF space ('inverse_variance'), where each stamp i with photometric
    normalization factor k_i and background RMS bkg_rms_i receives weight:
        w_i = 1 / (k_i * bkg_rms_i)^2
    """
    if not stamp_list:
        raise ValueError("Cannot stack an empty stamp list.")

    if isinstance(device, str):
        dev = resolve_device(device)
    else:
        dev = device

    # Find the maximum size among stamps in the tier
    max_sz = max(s.data.shape[0] for s in stamp_list)
    if max_sz % 2 == 0:
        max_sz += 1
    half_max = (max_sz - 1) // 2

    # Precompute centered bounds and normalized noise estimates without copying pixel cubes yet
    stamp_bounds: List[Tuple[int, int, int, int]] = []
    sigma_norms: List[float] = []

    for s in stamp_list:
        sz_y, sz_x = s.data.shape[0], s.data.shape[1]
        half_y = (sz_y - 1) // 2
        half_x = (sz_x - 1) // 2
        y0 = half_max - half_y
        y1 = y0 + sz_y
        x0 = half_max - half_x
        x1 = x0 + sz_x
        stamp_bounds.append((y0, y1, x0, x1))

        k_i = float(getattr(s, "norm_factor", 1.0) or 1.0)
        rms_i = float(getattr(s, "bkg_rms", 0.0) or 0.0)
        sig_i = abs(k_i) * rms_i
        sigma_norms.append(sig_i if (np.isfinite(sig_i) and sig_i > 0.0) else np.nan)

    sig_arr = np.asarray(sigma_norms, dtype=np.float64)
    has_valid_sigmas = bool(np.any(np.isfinite(sig_arr) & (sig_arr > 0.0)))
    use_ivw = str(weighting).lower().strip() == "inverse_variance" and has_valid_sigmas

    med_sig: float = 1.0
    sig_filled = np.ones(len(stamp_list), dtype=np.float32)
    rel_w = np.ones(len(stamp_list), dtype=np.float32)
    if has_valid_sigmas:
        med_sig = float(np.nanmedian(sig_arr[np.isfinite(sig_arr) & (sig_arr > 0.0)]))
        sig_filled_64 = np.where(np.isfinite(sig_arr) & (sig_arr > 0.0), sig_arr, med_sig)
        sig_filled = sig_filled_64.astype(np.float32)
        w_cap = max(float(max_rel_weight), 1.0)
        rel_w = np.clip((med_sig / sig_filled_64) ** 2, 1.0 / w_cap, w_cap).astype(np.float32)

    # Plan memory-bounded strips across available RAM/VRAM
    budget_bytes = get_available_memory_bytes(
        device=dev,
        memory_fraction=memory_fraction,
        max_memory_bytes=max_memory_bytes,
    )
    strips = plan_stacking_strips(stamp_bounds, max_sz=max_sz, budget_bytes=budget_bytes)

    # Scale PyTorch CPU threads cleanly to available CPUs for stacking
    prev_threads: Optional[int] = None
    if dev.type == "cpu":
        n_cpus = os.cpu_count() or 1
        target_threads = min(int(num_workers), n_cpus) if (num_workers is not None and int(num_workers) > 0) else n_cpus
        target_threads = max(1, target_threads)
        try:
            prev_threads = torch.get_num_threads()
            if prev_threads != target_threads:
                torch.set_num_threads(target_threads)
        except Exception:
            prev_threads = None

    logger.debug(
        f"Stacking {len(stamp_list)} stamps ({max_sz}x{max_sz}) in {len(strips)} strip(s) "
        f"[device={dev}, budget={budget_bytes / (1024**3):.2f} GB, weighting={weighting}]"
    )

    stack_np = np.zeros((max_sz, max_sz), dtype=np.float32)
    cov_np = np.zeros((max_sz, max_sz), dtype=np.int64)
    var_np = np.full((max_sz, max_sz), np.nan, dtype=np.float32)

    try:
        for row0, row1, active_idx, col0, col1 in strips:
            strip_h = row1 - row0
            strip_w = col1 - col0
            n_act = len(active_idx)

            # Populate compact strip cube directly from active stamps (zero full-canvas NaN padding)
            strip_data = np.full((n_act, strip_h, strip_w), np.nan, dtype=np.float32)
            strip_valid = np.zeros((n_act, strip_h, strip_w), dtype=bool)

            for k_idx, s_idx in enumerate(active_idx):
                s = stamp_list[s_idx]
                y0, y1, x0, x1 = stamp_bounds[s_idx]
                oy0 = max(y0, row0)
                oy1 = min(y1, row1)
                sy0, sy1 = oy0 - y0, oy1 - y0
                dy0, dy1 = oy0 - row0, oy1 - row0
                dx0, dx1 = x0 - col0, x1 - col0

                sub_d = np.asarray(s.data[sy0:sy1, :], dtype=np.float32)
                if s.mask is not None:
                    sub_m = np.asarray(s.mask[sy0:sy1, :], dtype=bool)
                    val_mask = (~sub_m) & np.isfinite(sub_d)
                else:
                    val_mask = np.isfinite(sub_d)

                strip_data[k_idx, dy0:dy1, dx0:dx1] = np.where(val_mask, sub_d, np.nan)
                strip_valid[k_idx, dy0:dy1, dx0:dx1] = val_mask

            tensor_cube = torch.from_numpy(strip_data).to(device=dev)
            valid_cube = torch.from_numpy(strip_valid).to(device=dev)

            # 1. First-pass robust median along stack dimension (dim=0)
            med_2d = torch.nanmedian(tensor_cube, dim=0).values

            # 2. Outlier rejection pass (activated when N_active >= 3)
            if n_act >= 3:
                diff = torch.abs(tensor_cube - med_2d.unsqueeze(0))
                mad = torch.nanmedian(diff, dim=0).values * 1.4826
                mad = torch.nan_to_num(mad, nan=0.0)
                mad_clamped = torch.clamp(mad, min=1e-6)

                if use_ivw:
                    sig_t = torch.tensor(sig_filled[active_idx], dtype=torch.float32, device=dev).view(-1, 1, 1)
                    scale_eff = torch.maximum(sig_t, mad_clamped.unsqueeze(0))
                    outlier_mask = diff > (sigma_clip * scale_eff)
                else:
                    outlier_mask = diff > (sigma_clip * mad_clamped.unsqueeze(0))
                tensor_cube[outlier_mask] = float("nan")
            else:
                mad = torch.zeros((strip_h, strip_w), dtype=torch.float32, device=dev)
                outlier_mask = torch.zeros_like(valid_cube)

            keep_mask = valid_cube & (~outlier_mask)
            strip_cov = torch.sum(keep_mask, dim=0)

            # 3. Final combination + variance propagation
            if use_ivw:
                w_t = torch.tensor(rel_w[active_idx], dtype=torch.float32, device=dev).view(-1, 1, 1)
                w_masked = torch.where(keep_mask, w_t, torch.zeros_like(tensor_cube))
                val_clean = torch.where(keep_mask, tensor_cube, torch.zeros_like(tensor_cube))

                w_sum = torch.sum(w_masked, dim=0)
                strip_stack = torch.where(
                    w_sum > 0.0,
                    torch.sum(w_masked * val_clean, dim=0) / torch.clamp(w_sum, min=1e-30),
                    torch.zeros_like(w_sum),
                )
                strip_var = torch.where(
                    w_sum > 0.0,
                    (float(med_sig ** 2)) / torch.clamp(w_sum, min=1e-30),
                    torch.full_like(w_sum, float("nan")),
                )
            else:
                strip_stack = torch.nanmedian(tensor_cube, dim=0).values
                cov_f = torch.clamp(strip_cov.to(torch.float32), min=1.0)
                if has_valid_sigmas:
                    strip_var = torch.where(
                        strip_cov > 0,
                        (float(med_sig ** 2) * (np.pi / 2.0)) / cov_f,
                        torch.full_like(cov_f, float("nan")),
                    )
                else:
                    strip_var = torch.where(
                        strip_cov > 0,
                        (mad ** 2) / cov_f,
                        torch.full_like(cov_f, float("nan")),
                    )

            stack_np[row0:row1, col0:col1] = np.nan_to_num(strip_stack.cpu().numpy(), nan=0.0)
            cov_np[row0:row1, col0:col1] = strip_cov.cpu().numpy()
            var_np[row0:row1, col0:col1] = strip_var.cpu().numpy()

            del tensor_cube, valid_cube, med_2d, mad, outlier_mask, keep_mask, strip_cov, strip_stack, strip_var
    finally:
        if prev_threads is not None:
            try:
                torch.set_num_threads(prev_threads)
            except Exception:
                pass

    # Hollow core protection fallback: if central pixel was masked in all stamps,
    # recover center from median of immediate 3x3 valid neighborhood
    if stack_np[half_max, half_max] == 0.0:
        box = stack_np[max(0, half_max - 1) : half_max + 2, max(0, half_max - 1) : half_max + 2]
        pos_box = box[box > 0.0]
        if len(pos_box) > 0:
            stack_np[half_max, half_max] = float(np.median(pos_box))

    if return_variance:
        return stack_np, cov_np, var_np
    return stack_np, cov_np


def measure_radial_profile_1d(
    image: np.ndarray,
    mask: Optional[np.ndarray] = None,
    rmax: Optional[int] = None,
    device: Union[str, torch.device] = "cpu",
    growth_rate: float = 1.03,
    r_min: float = 0.5,
    bin_spacing: str = "geometric",
) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """
    Measure robust 1D radial surface brightness profile using profile.py.
    Supports logarithmic/geometric radial binning (growth_rate, default 1.03x).

    STRICT SCIENTIFIC CONSTRAINT:
    Outputs purely 1D radial vectors strictly for saturation boundary detection
    and cross-tier scalar scaling factors. Never circularizes the 2D image.

    Returns
    -------
    (radii_centers, flux_median, flux_err) : Tuple[np.ndarray, np.ndarray, np.ndarray]
    """
    ny, nx = image.shape
    cx, cy = (nx - 1) / 2.0, (ny - 1) / 2.0

    if rmax is None:
        rmax = int(min(cx, cy))

    if bin_spacing == "linear":
        rad_bins = np.arange(0.5, rmax + 1.0, 1.0)
        rad_centers = 0.5 * (rad_bins[:-1] + rad_bins[1:])
    else:
        effective_growth = float(growth_rate) if growth_rate and growth_rate > 1.0 else 1.03
        rad_bins = get_geometric_radial_bins(r_min=float(r_min), r_max=float(rmax), growth_rate=effective_growth)
        rad_centers = np.sqrt(rad_bins[:-1] * rad_bins[1:])

    data_input = np.ma.masked_array(image, mask=mask) if mask is not None else image
    flux, flux_err = elliptical_profile(
        data=data_input,
        rad=rad_bins,
        center=(cx, cy),
        pa=0.0,
        eps=0.0,
        device=device,
        sigma=3.0,
    )

    # Linearly interpolate over unpopulated discrete bins (e.g., between integer pixels)
    nan_mask = np.isnan(flux)
    if np.any(nan_mask) and not np.all(nan_mask):
        valid_idx = np.where(~nan_mask)[0]
        flux = np.interp(rad_centers, rad_centers[valid_idx], flux[valid_idx])
        if flux_err is not None:
            nan_err = np.isnan(flux_err)
            if np.any(nan_err) and not np.all(nan_err):
                v_err = np.where(~nan_err)[0]
                flux_err = np.interp(rad_centers, rad_centers[v_err], flux_err[v_err])

    return rad_centers, flux, flux_err


def determine_overlap_scale_factor_dual(
    prof_inner: np.ndarray,
    prof_outer: np.ndarray,
    r_inner: np.ndarray,
    r_outer: np.ndarray,
    r_min: float,
    r_max: float,
) -> float:
    """
    Compute robust scalar scale factor between two profiles across overlap range [r_min, r_max],
    taking independent radius vectors to eliminate shape mismatch IndexErrors.

    scale = median(prof_inner / prof_outer)

    Parameters
    ----------
    prof_inner : np.ndarray
        1D flux profile of the inner tier.
    prof_outer : np.ndarray
        1D flux profile of the outer tier.
    r_inner : np.ndarray
        Radius coordinates of prof_inner.
    r_outer : np.ndarray
        Radius coordinates of prof_outer.
    r_min : float
        Inner boundary of overlap annulus.
    r_max : float
        Outer boundary of overlap annulus.

    Returns
    -------
    scale : float
        Robust cross-tier flux scaling factor.
    """
    p_in = np.asarray(prof_inner, dtype=np.float64)
    p_out = np.asarray(prof_outer, dtype=np.float64)
    r_in = np.asarray(r_inner, dtype=np.float64)
    r_out = np.asarray(r_outer, dtype=np.float64)

    mask_in = (r_in >= r_min) & (r_in <= r_max)
    mask_out = (r_out >= r_min) & (r_out <= r_max)

    r_in_sel = r_in[mask_in]
    r_out_sel = r_out[mask_out]

    if len(r_in_sel) == 0 or len(r_out_sel) == 0:
        return 1.0

    # If identical coordinates in the overlap range
    if len(r_in_sel) == len(r_out_sel) and np.allclose(r_in_sel, r_out_sel, atol=1e-3):
        v_in = p_in[mask_in]
        v_out = p_out[mask_out]
    else:
        # Match common coordinates within 1e-3 tolerance
        common_r = np.intersect1d(np.round(r_in_sel, 3), np.round(r_out_sel, 3))
        matched = False
        if len(common_r) >= 1:
            idx_in = np.isin(np.round(r_in, 3), common_r)
            idx_out = np.isin(np.round(r_out, 3), common_r)
            v_in_cand = p_in[idx_in]
            v_out_cand = p_out[idx_out]
            if len(v_in_cand) == len(v_out_cand) and len(v_in_cand) >= 1:
                v_in = v_in_cand
                v_out = v_out_cand
                matched = True

        if not matched:
            # Fallback to linear interpolation of outer profile onto inner radii
            v_in = p_in[mask_in]
            v_out = np.interp(r_in_sel, r_out, p_out)

    valid = np.isfinite(v_in) & np.isfinite(v_out) & (v_in > 0.0) & (v_out > 0.0)
    if np.sum(valid) == 0:
        return 1.0

    ratios = v_in[valid] / v_out[valid]
    scale = float(np.median(ratios))
    return scale if (np.isfinite(scale) and scale > 0.0) else 1.0


def filter_faint_core_outliers(
    stamp_list: List[StellarStamp],
    min_core_ratio_to_locus: float = 0.25,
    max_core_ratio_to_locus: float = 4.0,
    min_core_to_ring: float = 1.5,
    normalized: bool = False,
) -> Tuple[List[StellarStamp], int]:
    """
    Reject flat-topped, saturated, nonlinear, ramp-clipped, off-center, or extended
    interlopers from the 'faint' (core) tier using empirical core sharpness and
    concentration relative to the sharp unsaturated point-source locus.

    Physics:
    - An unsaturated point source achieves the maximum physically possible central
      concentration (I_center / I_wing). Saturation, nonlinearity, bad centering,
      or extended morphology can only depress the core relative to the wings.
    - Comparing against the 80th percentile ('upper locus') is robust even when
      30-50% of candidate faint stamps are flat-topped/saturated interlopers, while
      remaining immune to a few upper hot-pixel outliers.

    Parameters
    ----------
    stamp_list : List[StellarStamp]
        Candidate faint-tier stamps.
    min_core_ratio_to_locus : float, default 0.25
        Minimum ratio to the 80th-percentile point-source concentration/core locus.
    max_core_ratio_to_locus : float, default 4.0
        Maximum ratio to the 80th-percentile normalized core locus (rejects central CR/hot pixels).
    min_core_to_ring : float, default 1.5
        Minimum I_center / I(2.5 <= r <= 4.5 px) required to reject flat/dipping cores.
    normalized : bool, default False
        If False (pre-normalization), filters on scale-free intrinsic concentration
        I_center / I_wing(4.5..10 px). If True (post-normalization), filters on
        normalized central flux I_center.

    Returns
    -------
    (kept_stamps, n_rejected) : Tuple[List[StellarStamp], int]
    """
    if not stamp_list or len(stamp_list) <= 2:
        return stamp_list, 0

    from romanepsf.stamps import measure_stamp_core_sharpness

    metrics = [
        measure_stamp_core_sharpness(s.data, s.mask, min_core_to_ring=min_core_to_ring)
        for s in stamp_list
    ]

    min_keep = min(3, len(stamp_list))

    # Stage 1: Reject flat-topped, dipping, or heavily masked cores
    stage1_idx = [i for i, m in enumerate(metrics) if not m["is_flat_or_dipping"]]
    if len(stage1_idx) < min_keep:
        # Safety fallback: never empty the tier if synthetic fixture is very broad
        stage1_idx = list(range(len(stamp_list)))

    # Stage 2: Population locus check (activates once >= 5 candidates exist)
    kept_idx = stage1_idx
    if len(stage1_idx) >= 5:
        if normalized:
            vals = np.array([metrics[i]["i_center"] for i in stage1_idx], dtype=np.float64)
            finite_pos = np.isfinite(vals) & (vals > 0.0)
            if int(np.sum(finite_pos)) >= 5:
                locus = float(np.percentile(vals[finite_pos], 80.0))
                lo = float(min_core_ratio_to_locus) * locus
                hi = float(max_core_ratio_to_locus) * locus
                cand_idx = [
                    idx for idx, v in zip(stage1_idx, vals)
                    if np.isfinite(v) and (v >= lo) and (v <= hi)
                ]
                if len(cand_idx) >= min_keep:
                    kept_idx = cand_idx
        else:
            # Scale-free intrinsic concentration: prefer core_to_wing, fall back to core_to_ring
            concs = []
            for i in stage1_idx:
                c_w = metrics[i]["core_to_wing"]
                c_r = metrics[i]["core_to_ring"]
                val = c_w if (np.isfinite(c_w) and c_w > 0.0) else c_r
                concs.append(val)
            conc_arr = np.array(concs, dtype=np.float64)
            finite_pos = np.isfinite(conc_arr) & (conc_arr > 0.0)
            if int(np.sum(finite_pos)) >= 5:
                locus = float(np.percentile(conc_arr[finite_pos], 80.0))
                lo = float(min_core_ratio_to_locus) * locus
                cand_idx = [
                    idx for idx, v in zip(stage1_idx, conc_arr)
                    if (not np.isfinite(v)) or (v >= lo)
                ]
                if len(cand_idx) >= min_keep:
                    kept_idx = cand_idx

    n_rejected = len(stamp_list) - len(kept_idx)
    kept_stamps = [stamp_list[i] for i in kept_idx]
    return kept_stamps, n_rejected


def normalize_stamps_within_tier(
    stamp_list: List[StellarStamp],
    tier_name: str = "medium",
    norm_depth: Union[Tuple[float, float], List[float]] = (20.0, 23.0),
    pixel_scale: float = 0.11,
    device: Union[str, torch.device] = "cpu",
    growth_rate: float = 1.03,
    random_seed: int = 42,
) -> List[StellarStamp]:
    """
    Normalize individual 2D stamps within a magnitude bin (tier) to a common reference star.

    1. Select a random star from the tier to serve as the reference.
    2. Extract the reference star's 1D radial profile on valid unmasked pixels.
    3. For each star s_i in the tier:
       a. Convert norm_depth into a radial range [r_min, r_max] using get_psf_extension_moffat
          and star s_i's magnitude.
       b. Extract star s_i's 1D radial profile.
       c. Compute normalization scale factor k_i = median(P_ref / P_i) across [r_min, r_max].
       d. Apply k_i to star s_i's 2D stamp data: s_i.data = s_i.data * k_i.
       e. Record s_i.norm_factor = k_i.

    Returns
    -------
    List[StellarStamp]
        Photometrically aligned stamps within the tier ready for stacking.
    """
    if not stamp_list or len(stamp_list) <= 1:
        return stamp_list

    # Filter candidates that have valid positive data
    cand_indices = [
        idx for idx, s in enumerate(stamp_list)
        if s.data is not None and np.any(np.isfinite(s.data) & (s.data > 0))
    ]
    if not cand_indices:
        return stamp_list

    # Deterministically select highest-SNR reference star near the tier's median magnitude
    cand_mags = np.array([
        float(stamp_list[i].mag) if (stamp_list[i].mag is not None and np.isfinite(stamp_list[i].mag)) else 15.0
        for i in cand_indices
    ], dtype=float)
    q25, q75 = np.percentile(cand_mags, [25, 75])
    central_cands = [i for i, m in zip(cand_indices, cand_mags) if (m >= q25 - 1e-6 and m <= q75 + 1e-6)]
    if not central_cands:
        central_cands = cand_indices

    def _ref_score(idx: int) -> float:
        st = stamp_list[idx]
        snr_b = float(getattr(st, "snr_blend", 0.0) or 0.0)
        if snr_b > 0.0 and np.isfinite(snr_b):
            return snr_b
        rms = float(getattr(st, "bkg_rms", 0.0) or 0.0)
        peak = float(np.nanmax(st.data)) if st.data is not None else 0.0
        return peak / max(rms, 1e-4)

    ref_idx = max(central_cands, key=_ref_score)
    ref_star = stamp_list[ref_idx]
    ref_mag = float(ref_star.mag) if (ref_star.mag is not None and np.isfinite(ref_star.mag)) else 15.0
    ref_r_sat = float(getattr(ref_star, "r_sat_px", 0.0) or 0.0)
    ref_max_r = float(ref_star.data.shape[0] - 1) / 2.0

    r_ref, p_ref = measure_radial_profile_1d(
        ref_star.data,
        mask=ref_star.mask,
        device=device,
        growth_rate=growth_rate,
    )[:2]

    from romanepsf.profile import get_psf_extension_moffat

    d_min = float(norm_depth[0]) if norm_depth else 20.0
    d_max = float(norm_depth[1]) if norm_depth and len(norm_depth) > 1 else 22.0
    if d_max <= d_min:
        d_max = d_min + 1.0

    normalized_stamps: List[StellarStamp] = []
    for idx, s in enumerate(stamp_list):
        if idx == ref_idx or s.data is None:
            s_copy = copy.copy(s)
            s_copy.norm_factor = 1.0
            normalized_stamps.append(s_copy)
            continue

        mag_val = float(s.mag) if (s.mag is not None and np.isfinite(s.mag)) else 15.0
        s_r_sat = float(getattr(s, "r_sat_px", 0.0) or 0.0)
        # Use the fainter star's norm_depth so both stars have high SNR in the overlap annulus,
        # while staying safely outside both stars' saturated cores.
        overlap_mag = max(mag_val, ref_mag)
        r_min_arc = float(get_psf_extension_moffat(overlap_mag, depth=d_min))
        r_max_arc = float(get_psf_extension_moffat(overlap_mag, depth=d_max))
        r_min = max(r_min_arc / pixel_scale, max(ref_r_sat, s_r_sat) + 2.0)
        r_max = r_max_arc / pixel_scale

        max_stamp_r = min(float(s.data.shape[0] - 1) / 2.0, ref_max_r)
        r_min = max(1.0, min(r_min, max_stamp_r - 2.0))
        r_max = max(r_min + 1.5, min(r_max, max_stamp_r - 0.5))

        r_s, p_s = measure_radial_profile_1d(
            s.data,
            mask=s.mask,
            device=device,
            growth_rate=growth_rate,
        )[:2]

        scale = determine_overlap_scale_factor_dual(p_ref, p_s, r_ref, r_s, r_min=r_min, r_max=r_max)

        if not np.isfinite(scale) or scale <= 0.0:
            mask_ref = ref_star.mask if ref_star.mask is not None else np.zeros_like(ref_star.data, dtype=bool)
            mask_s = s.mask if s.mask is not None else np.zeros_like(s.data, dtype=bool)
            v_ref = ref_star.data[(~mask_ref) & np.isfinite(ref_star.data) & (ref_star.data > 0)]
            v_s = s.data[(~mask_s) & np.isfinite(s.data) & (s.data > 0)]
            if len(v_ref) > 0 and len(v_s) > 0:
                scale = float(np.median(v_ref) / np.median(v_s))
            else:
                scale = 1.0

        if not np.isfinite(scale) or scale <= 0.0:
            scale = 1.0

        s_norm = copy.copy(s)
        s_norm.data = (s.data * float(scale)).astype(s.data.dtype)
        s_norm.norm_factor = float(scale)
        normalized_stamps.append(s_norm)

    return normalized_stamps


def determine_overlap_scale_factor(
    prof_inner: np.ndarray,
    prof_outer: np.ndarray,
    radii: np.ndarray,
    r_min: float,
    r_max: float,
    r_outer: Optional[np.ndarray] = None,
) -> float:
    """
    Backward-compatible wrapper for determine_overlap_scale_factor_dual.

    If r_outer is not provided and prof_inner and prof_outer have differing shapes,
    constructs the appropriate outer radius vector based on radii step.
    """
    if r_outer is None:
        if len(radii) == len(prof_outer):
            r_outer = radii
        elif len(radii) == len(prof_inner):
            step = float(radii[1] - radii[0]) if len(radii) > 1 else 1.0
            r_outer = float(radii[0]) + np.arange(len(prof_outer), dtype=np.float64) * step
        else:
            r_outer = radii
    return determine_overlap_scale_factor_dual(prof_inner, prof_outer, radii, r_outer, r_min, r_max)


def blend_2d_annular_profiles(
    inner_image: np.ndarray,
    outer_image: np.ndarray,
    r_start: float,
    r_end: float,
) -> np.ndarray:
    """
    Blend two concentric 2D images across an annular transition zone [r_start, r_end]
    using a C^1 continuous smooth raised-cosine taper partition of unity.

    w(r) = 1.0                                                  for r <= r_start
    w(r) = 0.5 * (1 + cos(pi * (r - r_start) / (r_end - r_start))) for r in [r_start, r_end]
    w(r) = 0.0                                                  for r >= r_end

    Result = w(r) * inner_image + (1 - w(r)) * outer_image
    Partition of unity: w(r) + (1 - w(r)) == 1.0 everywhere.

    Parameters
    ----------
    inner_image : np.ndarray
        Higher-resolution / unsaturated inner 2D image.
    outer_image : np.ndarray
        Wider-field / scaled outer 2D image (defines output geometry).
    r_start : float
        Inner radius of blending annulus.
    r_end : float
        Outer radius of blending annulus.

    Returns
    -------
    blended : np.ndarray
        Seamlessly blended 2D image preserving non-circular structures and spikes.
    """
    ny, nx = outer_image.shape
    cx, cy = (nx - 1) / 2.0, (ny - 1) / 2.0
    grid_y, grid_x = np.ogrid[:ny, :nx]
    r = np.sqrt((grid_x - cx) ** 2 + (grid_y - cy) ** 2)

    ny_in, nx_in = inner_image.shape
    if (ny_in, nx_in) == (ny, nx):
        embedded_inner = inner_image
    else:
        embedded_inner = np.zeros((ny, nx), dtype=inner_image.dtype)
        half_in_y = (ny_in - 1) / 2.0
        half_in_x = (nx_in - 1) / 2.0

        y_min_in = max(0, int(round(half_in_y - cy)))
        y_max_in = min(ny_in, int(round(half_in_y + (ny - cy))))
        x_min_in = max(0, int(round(half_in_x - cx)))
        x_max_in = min(nx_in, int(round(half_in_x + (nx - cx))))

        y_min_out = max(0, int(round(cy - half_in_y)))
        y_max_out = y_min_out + (y_max_in - y_min_in)
        x_min_out = max(0, int(round(cx - half_in_x)))
        x_max_out = x_min_out + (x_max_in - x_min_in)

        embedded_inner[y_min_out:y_max_out, x_min_out:x_max_out] = inner_image[
            y_min_in:y_max_in, x_min_in:x_max_in
        ]

    # Compute raised-cosine weighting function
    w = np.zeros((ny, nx), dtype=np.float32)
    w[r <= r_start] = 1.0

    if r_end > r_start:
        transition_mask = (r > r_start) & (r < r_end)
        arg = np.pi * (r[transition_mask] - r_start) / (r_end - r_start)
        w[transition_mask] = 0.5 * (1.0 + np.cos(arg))

    blended = w * embedded_inner + (1.0 - w) * outer_image
    return blended


def _embed_or_crop_canvas(image: np.ndarray, target_sz: int) -> np.ndarray:
    """Helper to symmetrically center-align and embed or crop an image into target_sz canvas."""
    if target_sz % 2 == 0:
        target_sz += 1
    ny, nx = image.shape
    if (ny, nx) == (target_sz, target_sz):
        return image.copy()
    canvas = np.zeros((target_sz, target_sz), dtype=np.float32)
    cy, cx = (target_sz - 1) / 2.0, (target_sz - 1) / 2.0
    half_in_y, half_in_x = (ny - 1) / 2.0, (nx - 1) / 2.0

    y_min_in = max(0, int(round(half_in_y - cy)))
    y_max_in = min(ny, int(round(half_in_y + (target_sz - cy))))
    x_min_in = max(0, int(round(half_in_x - cx)))
    x_max_in = min(nx, int(round(half_in_x + (target_sz - cx))))

    y_min_out = max(0, int(round(cy - half_in_y)))
    y_max_out = y_min_out + (y_max_in - y_min_in)
    x_min_out = max(0, int(round(cx - half_in_x)))
    x_max_out = x_min_out + (x_max_in - x_min_in)

    canvas[y_min_out:y_max_out, x_min_out:x_max_out] = image[y_min_in:y_max_in, x_min_in:x_max_in]
    return canvas


def compute_tier_effective_mag(
    stamp_list: List[StellarStamp],
    fallback_mag: float = 15.0,
) -> float:
    """
    Compute the inverse-variance weighted effective magnitude of stars actually
    present in a tier, using w_i = 1 / (k_i * bkg_rms_i)^2 when available.
    """
    if not stamp_list:
        return float(fallback_mag)

    mags = []
    weights = []
    for s in stamp_list:
        m = getattr(s, "mag", None)
        if m is None or not np.isfinite(m):
            continue
        k_i = float(getattr(s, "norm_factor", 1.0) or 1.0)
        rms_i = float(getattr(s, "bkg_rms", 0.0) or 0.0)
        sig_i = abs(k_i) * rms_i
        w_i = (1.0 / (sig_i ** 2)) if (np.isfinite(sig_i) and sig_i > 0.0) else np.nan
        mags.append(float(m))
        weights.append(w_i)

    if not mags:
        return float(fallback_mag)

    mags_arr = np.asarray(mags, dtype=np.float64)
    w_arr = np.asarray(weights, dtype=np.float64)
    if np.all(np.isfinite(w_arr) & (w_arr > 0.0)):
        # Clip extreme single-star weight dominance to match stacking behavior
        med_w = float(np.median(w_arr))
        w_clipped = np.clip(w_arr / max(med_w, 1e-30), 1e-4, 1e4)
        return float(np.sum(mags_arr * w_clipped) / np.sum(w_clipped))

    return float(np.median(mags_arr))


def measure_tier_safe_and_snr_radii(
    psf_2d: np.ndarray,
    cov_2d: np.ndarray,
    var_2d: Optional[np.ndarray],
    r_prof: np.ndarray,
    prof_1d: np.ndarray,
    err_1d: Optional[np.ndarray] = None,
    min_snr: float = 5.0,
    min_cov_frac: float = 0.50,
    growth_rate: float = 1.03,
) -> Tuple[float, float]:
    """
    Measure two empirical radial limits on a stacked 2D tier PSF:
    1. r_safe_inner: smallest radius >= 1 px where azimuthal unmasked coverage >= min_cov_frac
       (keeps normalization outside a saturated core).
    2. r_snr_outer: largest radius where the 1D radial profile stays above min_snr
       using propagated 2D variance (or annular dispersion err_1d).
    """
    ny, nx = psf_2d.shape
    cx, cy = (nx - 1) / 2.0, (ny - 1) / 2.0
    max_r = float(min(cx, cy))

    yy, xx = np.indices((ny, nx))
    r_grid = np.hypot(xx - cx, yy - cy)

    # 1. Inner safe unsaturated radius from coverage map
    # Require pixels to be supported by at least 50% of the tier's peak coverage so a single
    # unsaturated outlier star does not mask the true core saturation radius of the tier.
    r_int = np.floor(r_grid + 0.5).astype(np.int32)
    max_r_int = int(max_r)
    r_safe_inner = 1.0
    if max_r_int >= 2:
        max_cov = int(np.max(cov_2d)) if cov_2d.size > 0 else 1
        min_star_cov = max(1, int(np.ceil(0.5 * max_cov)))
        valid_2d = (cov_2d >= min_star_cov) & np.isfinite(psf_2d)
        r_flat = r_int.ravel()
        in_bounds = r_flat <= max_r_int
        r_b = r_flat[in_bounds]
        tot_per_r = np.bincount(r_b, minlength=max_r_int + 1)
        val_per_r = np.bincount(r_b, weights=valid_2d.ravel()[in_bounds].astype(np.float64), minlength=max_r_int + 1)
        frac_per_r = np.divide(val_per_r, np.maximum(tot_per_r, 1), dtype=np.float64)
        # First radius >= 1 where well-supported unmasked azimuthal fraction >= min_cov_frac
        good_r = np.where((np.arange(max_r_int + 1) >= 1) & (frac_per_r >= min_cov_frac))[0]
        if len(good_r) > 0:
            r_safe_inner = float(good_r[0])

    # 2. Outer SNR limit radius from 1D profile and propagated variance
    r_snr_outer = max_r * 0.95
    if r_prof is None or prof_1d is None or len(r_prof) == 0:
        return r_safe_inner, r_snr_outer

    r_arr = np.asarray(r_prof, dtype=np.float64)
    p_arr = np.asarray(prof_1d, dtype=np.float64)

    # Estimate standard error of the radial profile mean in each radial bin
    bin_err = np.full_like(p_arr, np.nan)
    if var_2d is not None and var_2d.shape == psf_2d.shape:
        var_clean = np.where((cov_2d > 0) & np.isfinite(var_2d) & (var_2d > 0.0), var_2d, np.nan)
        for i, rv in enumerate(r_arr):
            dr = max(0.5, 0.5 * (growth_rate - 1.0) * rv)
            ring = (r_grid >= max(0.0, rv - dr)) & (r_grid <= rv + dr) & np.isfinite(var_clean)
            n_ring = int(np.sum(ring))
            if n_ring >= 3:
                # Variance of average of N independent pixels with variances v_j is mean(v_j) / N
                bin_err[i] = float(np.sqrt(np.mean(var_clean[ring]) / float(n_ring)))

    # Fallback to err_1d / sqrt(2 * pi * r * dr) where var_2d didn't produce positive bin_err
    if err_1d is not None and len(err_1d) == len(p_arr):
        e_arr = np.asarray(err_1d, dtype=np.float64)
        missing = (~np.isfinite(bin_err)) | (bin_err <= 0.0)
        dr_arr = np.maximum(1.0, (growth_rate - 1.0) * r_arr)
        n_est = np.maximum(2.0 * np.pi * np.maximum(r_arr, 0.5) * dr_arr, 1.0)
        fb_err = e_arr / np.sqrt(n_est)
        bin_err = np.where(missing, fb_err, bin_err)

    valid_snr = np.isfinite(p_arr) & np.isfinite(bin_err) & (bin_err > 0.0)
    if np.any(valid_snr):
        snr_prof = np.where(valid_snr, p_arr / np.maximum(bin_err, 1e-30), 0.0)
        # Walk outward starting from the peak-SNR bin at or outside r_safe_inner
        eligible = np.where((r_arr >= max(r_safe_inner, 1.0)) & (snr_prof >= float(min_snr)))[0]
        if len(eligible) > 0:
            peak_pos = eligible[int(np.argmax(snr_prof[eligible]))]
            tail = eligible[eligible >= peak_pos]
            last_good = tail[0]
            for idx in tail[1:]:
                if idx - last_good <= 3:
                    last_good = idx
                else:
                    break
            r_snr_outer = float(min(r_arr[last_good], max_r * 0.95))
        else:
            r_snr_outer = float(min(max(r_safe_inner + 4.0, 6.0), max_r * 0.95))

    return float(r_safe_inner), float(max(r_snr_outer, r_safe_inner + 2.0))


def resolve_adaptive_cross_tier_radii(
    m_eff_in: float,
    r_snr_in: float,
    max_r_in: float,
    r_safe_out: float,
    norm_depth: Tuple[float, float] = (20.0, 22.0),
    blend_depth: Tuple[float, float] = (24.0, 25.0),
    pixel_scale: float = 0.11,
) -> Tuple[float, float, float, float]:
    """
    Dynamically derive cross-tier (r_min, r_max, blend_start, blend_end) pixel radii
    for an adjacent inner -> outer tier pair strictly from (norm_depth, blend_depth),
    the inner tier's effective magnitude m_eff_in and empirical SNR limit r_snr_in,
    and the outer tier's unsaturated safe radius r_safe_out.
    """
    from romanepsf.profile import get_psf_extension_moffat

    d_n1, d_n2 = float(min(norm_depth[0], norm_depth[1])), float(max(norm_depth[0], norm_depth[1]))
    d_b1, d_b2 = float(min(blend_depth[0], blend_depth[1])), float(max(blend_depth[0], blend_depth[1]))

    r_n1 = float(get_psf_extension_moffat(m_eff_in, depth=d_n1)) / float(pixel_scale)
    r_n2 = float(get_psf_extension_moffat(m_eff_in, depth=d_n2)) / float(pixel_scale)
    r_b1 = float(get_psf_extension_moffat(m_eff_in, depth=d_b1)) / float(pixel_scale)
    r_b2 = float(get_psf_extension_moffat(m_eff_in, depth=d_b2)) / float(pixel_scale)

    # Hard outer cap: stay inside both inner stamp bounds and inner tier SNR floor
    cap = float(min(max_r_in * 0.95, r_snr_in))
    floor_r = float(max(r_safe_out, 2.0))
    if cap <= floor_r + 3.0:
        cap = float(min(max_r_in * 0.95, max(floor_r + 4.0, r_snr_in)))

    # Raised-cosine blend annulus: [r(m_eff_in, mu_b1), min(r(m_eff_in, mu_b2), cap)]
    blend_end = float(min(r_b2, cap))
    min_blend_width = max(2.0, min(8.0, 0.20 * max(blend_end - floor_r, 4.0)))
    blend_start = float(min(r_b1, blend_end - min_blend_width))
    blend_start = max(floor_r, blend_start)
    if blend_end <= blend_start + 1.0:
        blend_end = min(max_r_in * 0.95, blend_start + max(2.0, min_blend_width))

    # Cross-tier normalization annulus: mutual high-SNR linear zone outside outer saturation
    r_min = max(floor_r, r_n2)
    r_max = min(r_b1, cap)
    if r_min >= r_max - 1.5:
        r_min = max(floor_r, r_n1)
        r_max = min(blend_end, cap)
    if r_max <= r_min + 1.0:
        r_min = max(1.0, floor_r)
        r_max = max(r_min + 2.0, blend_end)

    return float(r_min), float(r_max), float(blend_start), float(blend_end)


def assemble_composite_extended_psf(
    tier_stamps: Dict[str, List[StellarStamp]],
    output_size: Optional[int] = None,
    cfg: Optional[Any] = None,
    device: Union[str, torch.device] = "cpu",
) -> Tuple[np.ndarray, Dict[str, Any]]:
    """
    Build complete 2D composite extended PSF combining Faint, Medium, and Bright tiers.

    Integrates:
    1. Multi-tier outlier-clipped (inverse-variance or unweighted) tensor stacking.
    2. Adaptive surface-brightness & SNR-clamped overlap scale factor calibration.
    3. C^1 smooth raised-cosine annular partition-of-unity stitching.
    4. Non-negative clipping and global unit flux normalization.

    Parameters
    ----------
    tier_stamps : dict of list of StellarStamp
        Processed stamps keyed by 'bright', 'medium', 'faint'.
    output_size : int, optional
        Final canvas dimension (e.g. 501, 1025, 2049). Defaults to cfg or stacked bright PSF.
    cfg : AssemblySection, dict, or None
        Configuration parameters for overlap ranges, surface-brightness depths, and normalization.
    device : str or torch.device, default 'cpu'
        PyTorch device.

    Returns
    -------
    (extended_psf, diagnostics_dict) : Tuple[np.ndarray, Dict[str, Any]]
    """
    # Extract configuration parameters with robust fallbacks
    stack_sigma = 3.0
    r_fm_min, r_fm_max = 8.0, 16.0
    blend_fm_start, blend_fm_end = 10.0, 18.0
    r_mb_min, r_mb_max = 22.0, 45.0
    blend_mb_start, blend_mb_end = 30.0, 48.0
    normalize_flux = True
    default_canvas_size = 1025
    weighting = "unweighted"
    adaptive_radii = False
    unified_norm_depth: Optional[Tuple[float, float]] = None
    unified_blend_depth: Optional[Tuple[float, float]] = None
    min_snr_cfg: float = 5.0
    fm = None
    mb = None

    if cfg is not None:
        if hasattr(cfg, "canvas_size"):
            default_canvas_size = getattr(cfg, "canvas_size", default_canvas_size)
            stack_sigma = getattr(cfg, "stack_sigma_clip", stack_sigma)
            normalize_flux = getattr(cfg, "normalize_flux", normalize_flux)
            weighting = str(getattr(cfg, "weighting", "inverse_variance")).lower().strip()
            adaptive_radii = bool(getattr(cfg, "adaptive_radii", True))
            nd_top = getattr(cfg, "norm_depth", None)
            bd_top = getattr(cfg, "blend_depth", None)
            if nd_top is not None:
                unified_norm_depth = tuple(float(x) for x in nd_top)
            if bd_top is not None:
                unified_blend_depth = tuple(float(x) for x in bd_top)
            ms_top = getattr(cfg, "min_snr", None)
            if ms_top is not None and np.isfinite(ms_top):
                min_snr_cfg = float(ms_top)
            fm = getattr(cfg, "overlap_fm", None)
            if fm is not None:
                r_fm_min = getattr(fm, "r_min", r_fm_min)
                r_fm_max = getattr(fm, "r_max", r_fm_max)
                blend_fm_start = getattr(fm, "blend_start", blend_fm_start)
                blend_fm_end = getattr(fm, "blend_end", blend_fm_end)
            mb = getattr(cfg, "overlap_mb", None)
            if mb is not None:
                r_mb_min = getattr(mb, "r_min", r_mb_min)
                r_mb_max = getattr(mb, "r_max", r_mb_max)
                blend_mb_start = getattr(mb, "blend_start", blend_mb_start)
                blend_mb_end = getattr(mb, "blend_end", blend_mb_end)
            if (
                (fm is not None and str(getattr(fm, "mode", "auto")).lower() == "pixel")
                or (mb is not None and str(getattr(mb, "mode", "auto")).lower() == "pixel")
            ):
                adaptive_radii = False
        elif isinstance(cfg, dict):
            default_canvas_size = cfg.get("canvas_size", default_canvas_size)
            stack_sigma = cfg.get("stack_sigma_clip", stack_sigma)
            normalize_flux = cfg.get("normalize_flux", normalize_flux)
            weighting = str(cfg.get("weighting", "unweighted")).lower().strip()
            adaptive_radii = bool(cfg.get("adaptive_radii", "norm_depth" in cfg and "blend_depth" in cfg))
            if cfg.get("norm_depth") is not None:
                unified_norm_depth = tuple(float(x) for x in cfg["norm_depth"])
            if cfg.get("blend_depth") is not None:
                unified_blend_depth = tuple(float(x) for x in cfg["blend_depth"])
            if cfg.get("min_snr") is not None:
                min_snr_cfg = float(cfg["min_snr"])
            fm = cfg.get("overlap_fm", {})
            r_fm_min = fm.get("r_min", r_fm_min)
            r_fm_max = fm.get("r_max", r_fm_max)
            blend_fm_start = fm.get("blend_start", blend_fm_start)
            blend_fm_end = fm.get("blend_end", blend_fm_end)
            mb = cfg.get("overlap_mb", {})
            r_mb_min = mb.get("r_min", r_mb_min)
            r_mb_max = mb.get("r_max", r_mb_max)
            blend_mb_start = mb.get("blend_start", blend_mb_start)
            blend_mb_end = mb.get("blend_end", blend_mb_end)

    # 1. Determine which tiers are populated
    stamps_f = tier_stamps.get("faint", [])
    stamps_m = tier_stamps.get("medium", [])
    stamps_b = tier_stamps.get("bright", [])
    has_f = bool(stamps_f)
    has_m = bool(stamps_m)
    has_b = bool(stamps_b)

    if not (has_f or has_m or has_b):
        raise ValueError("Cannot assemble composite extended PSF: all tiers are empty.")

    profile_growth_rate = 1.03
    if cfg is not None:
        profile_growth_rate = getattr(cfg, "growth_rate", getattr(cfg, "profile_growth_rate", 1.03))

    faint_mag = float(getattr(cfg, "faint_limit", 19.0)) if cfg is not None else 19.0
    bright_mag = float(getattr(cfg, "bright_limit", 11.0)) if cfg is not None else 11.0
    pixel_scale = float(getattr(cfg, "pixel_scale", 0.11)) if cfg is not None else 0.11
    rand_seed = int(getattr(cfg, "random_seed", 42)) if cfg is not None else 42

    # 1.5. Normalize stamps within each tier to deterministic high-SNR reference star
    norm_depth_fm = unified_norm_depth
    if norm_depth_fm is None:
        norm_depth_fm = getattr(fm, "norm_depth", None) if fm is not None else None
        if norm_depth_fm is None and isinstance(fm, dict):
            norm_depth_fm = fm.get("norm_depth", None)
    if norm_depth_fm is None:
        norm_depth_fm = (20.0, 22.0)

    norm_depth_mb = unified_norm_depth
    if norm_depth_mb is None:
        norm_depth_mb = getattr(mb, "norm_depth", None) if mb is not None else None
        if norm_depth_mb is None and isinstance(mb, dict):
            norm_depth_mb = mb.get("norm_depth", None)
    if norm_depth_mb is None:
        norm_depth_mb = (20.0, 22.0)

    faint_core_rejected = 0
    if has_f:
        # Filter flat-topped/saturated/low-concentration interlopers BEFORE picking ref_star
        stamps_f, n_rej_pre = filter_faint_core_outliers(stamps_f, normalized=False)
        stamps_f = normalize_stamps_within_tier(
            stamps_f,
            tier_name="faint",
            norm_depth=norm_depth_fm,
            pixel_scale=pixel_scale,
            device=device,
            growth_rate=profile_growth_rate,
            random_seed=rand_seed,
        )
        # Second pass on normalized core flux to catch any remaining depressed cores or central CRs
        stamps_f, n_rej_post = filter_faint_core_outliers(stamps_f, normalized=True)
        faint_core_rejected = int(n_rej_pre + n_rej_post)
        if faint_core_rejected > 0:
            logger.info(
                f"Filtered {faint_core_rejected} flat-topped/saturated core interloper(s) from Faint tier "
                f"(pre-norm={n_rej_pre}, post-norm={n_rej_post}; keeping {len(stamps_f)} sharp unsaturated stars)."
            )
    if has_m:
        stamps_m = normalize_stamps_within_tier(
            stamps_m,
            tier_name="medium",
            norm_depth=norm_depth_mb,
            pixel_scale=pixel_scale,
            device=device,
            growth_rate=profile_growth_rate,
            random_seed=rand_seed + 1,
        )
    if has_b:
        stamps_b = normalize_stamps_within_tier(
            stamps_b,
            tier_name="bright",
            norm_depth=norm_depth_mb,
            pixel_scale=pixel_scale,
            device=device,
            growth_rate=profile_growth_rate,
            random_seed=rand_seed + 2,
        )

    # 2. Stack available tiers individually in 2D with RAM- and CPU-adaptive strip scheduling
    mem_frac = float(getattr(cfg, "memory_fraction", 0.70)) if (cfg is not None and not isinstance(cfg, dict)) else (
        float(cfg.get("memory_fraction", 0.70)) if isinstance(cfg, dict) else 0.70
    )
    n_workers_asm = getattr(cfg, "num_workers", None) if (cfg is not None and not isinstance(cfg, dict)) else (
        cfg.get("num_workers", None) if isinstance(cfg, dict) else None
    )

    psf_faint, cov_faint, var_faint = (
        stack_tier_stamps_torch(
            stamps_f, device=device, sigma_clip=stack_sigma, weighting=weighting,
            return_variance=True, memory_fraction=mem_frac, num_workers=n_workers_asm,
            max_rel_weight=25.0,
        )
        if has_f
        else (None, None, None)
    )
    psf_medium, cov_medium, var_medium = (
        stack_tier_stamps_torch(
            stamps_m, device=device, sigma_clip=stack_sigma, weighting=weighting,
            return_variance=True, memory_fraction=mem_frac, num_workers=n_workers_asm,
        )
        if has_m
        else (None, None, None)
    )
    psf_bright, cov_bright, var_bright = (
        stack_tier_stamps_torch(
            stamps_b, device=device, sigma_clip=stack_sigma, weighting=weighting,
            return_variance=True, memory_fraction=mem_frac, num_workers=n_workers_asm,
        )
        if has_b
        else (None, None, None)
    )

    # 3. Extract 1D radial profiles + errors strictly with coverage masks (Defect 1 fix)
    r_f, prof_f, err_f = (
        measure_radial_profile_1d(psf_faint, mask=(cov_faint == 0), device=device, growth_rate=profile_growth_rate)
        if has_f
        else (None, None, None)
    )
    r_m, prof_m, err_m = (
        measure_radial_profile_1d(psf_medium, mask=(cov_medium == 0), device=device, growth_rate=profile_growth_rate)
        if has_m
        else (None, None, None)
    )
    r_b, prof_b, err_b = (
        measure_radial_profile_1d(psf_bright, mask=(cov_bright == 0), device=device, growth_rate=profile_growth_rate)
        if has_b
        else (None, None, None)
    )

    max_faint_r = (psf_faint.shape[0] / 2.0) if psf_faint is not None else None
    max_medium_r = (psf_medium.shape[0] / 2.0) if psf_medium is not None else None

    m_eff_f = compute_tier_effective_mag(stamps_f, fallback_mag=faint_mag) if has_f else faint_mag
    m_eff_m = compute_tier_effective_mag(stamps_m, fallback_mag=0.5 * (faint_mag + bright_mag)) if has_m else 0.5 * (faint_mag + bright_mag)
    m_eff_b = compute_tier_effective_mag(stamps_b, fallback_mag=bright_mag) if has_b else bright_mag

    r_safe_f, r_snr_f = (
        measure_tier_safe_and_snr_radii(psf_faint, cov_faint, var_faint, r_f, prof_f, err_f, min_snr=min_snr_cfg, growth_rate=profile_growth_rate)
        if has_f
        else (1.0, 25.0)
    )
    r_safe_m, r_snr_m = (
        measure_tier_safe_and_snr_radii(psf_medium, cov_medium, var_medium, r_m, prof_m, err_m, min_snr=min_snr_cfg, growth_rate=profile_growth_rate)
        if has_m
        else (1.0, 80.0)
    )
    r_safe_b, r_snr_b = (
        measure_tier_safe_and_snr_radii(psf_bright, cov_bright, var_bright, r_b, prof_b, err_b, min_snr=min_snr_cfg, growth_rate=profile_growth_rate)
        if has_b
        else (1.0, 200.0)
    )

    if adaptive_radii and unified_norm_depth is not None and unified_blend_depth is not None:
        if has_f and has_m and max_faint_r is not None:
            r_fm_min, r_fm_max, blend_fm_start, blend_fm_end = resolve_adaptive_cross_tier_radii(
                m_eff_in=m_eff_f,
                r_snr_in=r_snr_f,
                max_r_in=max_faint_r,
                r_safe_out=r_safe_m,
                norm_depth=unified_norm_depth,
                blend_depth=unified_blend_depth,
                pixel_scale=pixel_scale,
            )
        if has_m and has_b and max_medium_r is not None:
            r_mb_min, r_mb_max, blend_mb_start, blend_mb_end = resolve_adaptive_cross_tier_radii(
                m_eff_in=m_eff_m,
                r_snr_in=r_snr_m,
                max_r_in=max_medium_r,
                r_safe_out=r_safe_b,
                norm_depth=unified_norm_depth,
                blend_depth=unified_blend_depth,
                pixel_scale=pixel_scale,
            )
    else:
        if hasattr(fm, "resolve_radii"):
            r_fm_min, r_fm_max, blend_fm_start, blend_fm_end = fm.resolve_radii(
                mag=m_eff_f, pixel_scale=pixel_scale, max_stamp_radius=max_faint_r
            )
        elif isinstance(fm, dict) and ("norm_depth" in fm or "blend_depth" in fm):
            from romanepsf.config import OverlapAnnulusConfig
            r_fm_min, r_fm_max, blend_fm_start, blend_fm_end = OverlapAnnulusConfig(**fm).resolve_radii(
                mag=m_eff_f, pixel_scale=pixel_scale, max_stamp_radius=max_faint_r
            )

        if hasattr(mb, "resolve_radii"):
            r_mb_min, r_mb_max, blend_mb_start, blend_mb_end = mb.resolve_radii(
                mag=m_eff_m, pixel_scale=pixel_scale, max_stamp_radius=max_medium_r
            )
        elif isinstance(mb, dict) and ("norm_depth" in mb or "blend_depth" in mb):
            from romanepsf.config import OverlapAnnulusConfig
            r_mb_min, r_mb_max, blend_mb_start, blend_mb_end = OverlapAnnulusConfig(**mb).resolve_radii(
                mag=m_eff_m, pixel_scale=pixel_scale, max_stamp_radius=max_medium_r
            )

    # Determine final canvas target dimension
    max_avail_sz = max([p.shape[0] for p in [psf_faint, psf_medium, psf_bright] if p is not None])
    target_sz = output_size if output_size is not None else max(max_avail_sz, default_canvas_size)
    if target_sz % 2 == 0:
        target_sz += 1

    k_fm: Optional[float] = None
    k_mb: Optional[float] = None
    psf_medium_scaled = None
    psf_bright_scaled = None
    prof_m_scaled = None

    # 4. Graceful tier synthesis matrix (Defect 3 fix)
    if has_f and has_m and has_b:
        # Full 3-tier synthesis
        k_fm = determine_overlap_scale_factor_dual(prof_f, prof_m, r_f, r_m, r_min=r_fm_min, r_max=r_fm_max)
        psf_medium_scaled = psf_medium * k_fm
        prof_m_scaled = prof_m * k_fm

        k_mb = determine_overlap_scale_factor_dual(prof_m_scaled, prof_b, r_m, r_b, r_min=r_mb_min, r_max=r_mb_max)
        psf_bright_scaled = psf_bright * k_mb

        psf_fm_blend = blend_2d_annular_profiles(
            inner_image=psf_faint,
            outer_image=psf_medium_scaled,
            r_start=blend_fm_start,
            r_end=blend_fm_end,
        )
        bright_canvas = _embed_or_crop_canvas(psf_bright_scaled, target_sz)
        composite_psf_raw = blend_2d_annular_profiles(
            inner_image=psf_fm_blend,
            outer_image=bright_canvas,
            r_start=blend_mb_start,
            r_end=blend_mb_end,
        )

    elif has_f and has_m:
        # 2-tier synthesis (Faint + Medium, e.g. WFI02)
        k_fm = determine_overlap_scale_factor_dual(prof_f, prof_m, r_f, r_m, r_min=r_fm_min, r_max=r_fm_max)
        psf_medium_scaled = psf_medium * k_fm
        prof_m_scaled = prof_m * k_fm

        psf_fm_blend = blend_2d_annular_profiles(
            inner_image=psf_faint,
            outer_image=psf_medium_scaled,
            r_start=blend_fm_start,
            r_end=blend_fm_end,
        )
        composite_psf_raw = _embed_or_crop_canvas(psf_fm_blend, target_sz)

    elif has_m and has_b:
        # 2-tier synthesis (Medium + Bright)
        k_mb = determine_overlap_scale_factor_dual(prof_m, prof_b, r_m, r_b, r_min=r_mb_min, r_max=r_mb_max)
        psf_bright_scaled = psf_bright * k_mb
        prof_m_scaled = prof_m
        bright_canvas = _embed_or_crop_canvas(psf_bright_scaled, target_sz)
        composite_psf_raw = blend_2d_annular_profiles(
            inner_image=psf_medium,
            outer_image=bright_canvas,
            r_start=blend_mb_start,
            r_end=blend_mb_end,
        )

    elif has_f and has_b:
        # 2-tier synthesis (Faint + Bright direct)
        if adaptive_radii and unified_norm_depth is not None and unified_blend_depth is not None and max_faint_r is not None:
            r_fb_min, r_fb_max, b_fb_start, b_fb_end = resolve_adaptive_cross_tier_radii(
                m_eff_in=m_eff_f,
                r_snr_in=r_snr_f,
                max_r_in=max_faint_r,
                r_safe_out=r_safe_b,
                norm_depth=unified_norm_depth,
                blend_depth=unified_blend_depth,
                pixel_scale=pixel_scale,
            )
            r_mb_min, r_mb_max, blend_mb_start, blend_mb_end = r_fb_min, r_fb_max, b_fb_start, b_fb_end
        else:
            r_fb_min, r_fb_max, b_fb_start, b_fb_end = 10.0, 20.0, 12.0, 22.0
        k_fb = determine_overlap_scale_factor_dual(prof_f, prof_b, r_f, r_b, r_min=r_fb_min, r_max=r_fb_max)
        psf_bright_scaled = psf_bright * k_fb
        k_mb = k_fb
        bright_canvas = _embed_or_crop_canvas(psf_bright_scaled, target_sz)
        composite_psf_raw = blend_2d_annular_profiles(
            inner_image=psf_faint,
            outer_image=bright_canvas,
            r_start=b_fb_start,
            r_end=b_fb_end,
        )

    elif has_f:
        composite_psf_raw = _embed_or_crop_canvas(psf_faint, target_sz)
    elif has_m:
        composite_psf_raw = _embed_or_crop_canvas(psf_medium, target_sz)
    else:
        composite_psf_raw = _embed_or_crop_canvas(psf_bright, target_sz)

    # 5. Clean non-finite and negative noise artifacts
    composite_clean = np.where(np.isfinite(composite_psf_raw), composite_psf_raw, 0.0)
    composite_clean = np.maximum(composite_clean, 0.0)

    # 6. Normalize integrated total flux to unity
    total_flux = float(np.sum(composite_clean))
    if normalize_flux and total_flux > 0.0:
        extended_psf = composite_clean / total_flux
    else:
        extended_psf = composite_clean

    diagnostics = {
        "k_fm": k_fm,
        "k_mb": k_mb,
        "total_flux_raw": total_flux,
        "blend_fm_start": blend_fm_start,
        "blend_fm_end": blend_fm_end,
        "blend_mb_start": blend_mb_start,
        "blend_mb_end": blend_mb_end,
        "r_fm_min": r_fm_min,
        "r_fm_max": r_fm_max,
        "r_mb_min": r_mb_min,
        "r_mb_max": r_mb_max,
        "norm_depth": unified_norm_depth,
        "blend_depth": unified_blend_depth,
        "min_snr": min_snr_cfg,
        "weighting": weighting,
        "adaptive_radii": adaptive_radii,
        "m_eff_f": m_eff_f if has_f else None,
        "m_eff_m": m_eff_m if has_m else None,
        "m_eff_b": m_eff_b if has_b else None,
        "r_safe_f": r_safe_f if has_f else None,
        "r_safe_m": r_safe_m if has_m else None,
        "r_safe_b": r_safe_b if has_b else None,
        "r_snr_f": r_snr_f if has_f else None,
        "r_snr_m": r_snr_m if has_m else None,
        "r_snr_b": r_snr_b if has_b else None,
        "norm_depth_fm": unified_norm_depth or (getattr(fm, "norm_depth", None) if fm else None),
        "blend_depth_fm": unified_blend_depth or (getattr(fm, "blend_depth", None) if fm else None),
        "norm_depth_mb": unified_norm_depth or (getattr(mb, "norm_depth", None) if mb else None),
        "blend_depth_mb": unified_blend_depth or (getattr(mb, "blend_depth", None) if mb else None),
        "psf_faint": psf_faint,
        "psf_medium": psf_medium,
        "psf_bright": psf_bright,
        "psf_medium_scaled": psf_medium_scaled,
        "psf_bright_scaled": psf_bright_scaled,
        "cov_faint": cov_faint,
        "cov_medium": cov_medium,
        "cov_bright": cov_bright,
        "var_faint": var_faint,
        "var_medium": var_medium,
        "var_bright": var_bright,
        "r_f": r_f,
        "prof_f": prof_f,
        "r_m": r_m,
        "prof_m_scaled": prof_m_scaled,
        "r_b": r_b,
        "prof_b": prof_b,
        "faint_core_rejected": faint_core_rejected,
        "faint_stamps_used": stamps_f if has_f else [],
    }

    return extended_psf, diagnostics


def serialize_composite_epsf_fits(
    composite_epsf: np.ndarray,
    diagnostics: Dict[str, Any],
    detector_summaries: List[Dict[str, Any]],
    output_fits_path: Union[str, Path],
    filter_name: str = "F146",
    pixel_scale: float = 0.11,
) -> Path:
    """
    Serialize 2D composite ePSF and diagnostics into standard multi-extension FITS format.

    Extensions:
    - Primary HDU: 2D composite extended PSF canvas (float32, unit sum = 1.0).
    - HDU 1 ('COVERAGE'): 2D integer map of valid unmasked stellar coverage per pixel.
    - HDU 2 ('RADIAL_PROFILES'): 1D radial surface brightness profiles per tier and composite.
    - HDU 3 ('DETECTOR_SUMMARY'): Tabular summary of contributing detectors and star counts.
    """
    target_path = Path(output_fits_path)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    S = int(composite_epsf.shape[0])

    # 1. Primary HDU
    primary_hdu = fits.PrimaryHDU(data=composite_epsf.astype(np.float32))
    hdr = primary_hdu.header
    hdr["EXTNAME"] = ("EPSF", "Composite 2D Extended Point Spread Function")
    hdr["TELESCOP"] = ("ROMAN", "Roman Space Telescope")
    hdr["INSTRUME"] = ("WFI", "Wide Field Instrument")

    n_det = len(detector_summaries)
    if n_det > 1:
        det_name = "ALL18" if n_det == 18 else "COMPOSITE"
    elif n_det == 1:
        det_name = detector_summaries[0].get("detector", "UNKNOWN").upper()
    else:
        det_name = "COMPOSITE"
    hdr["DETECTOR"] = (det_name, "Sensor Chip Assembly")

    hdr["FILTER"] = (str(filter_name), "WFI filter passband")
    hdr["PIXSCALE"] = (float(pixel_scale), "Pixel scale in arcsec/pixel")
    hdr["PIXUNIT"] = ("FLUX_FRACTION", "Unit-normalized integrated surface flux")
    hdr["CANVAS_S"] = (int(S), "Canvas dimension (SxS pixels)")

    # WCS Coordinate metadata (Linear detector frame relative to center)
    cx = (S - 1) / 2.0 + 1.0  # 1-indexed FITS convention
    cy = (S - 1) / 2.0 + 1.0
    hdr["CRPIX1"] = (cx, "X pixel coordinate of center")
    hdr["CRPIX2"] = (cy, "Y pixel coordinate of center")
    hdr["CRVAL1"] = (0.0, "Center X offset (arcsec)")
    hdr["CRVAL2"] = (0.0, "Center Y offset (arcsec)")
    hdr["CDELT1"] = (float(pixel_scale) / 3600.0, "[deg/pix] Axis 1 coordinate increment")
    hdr["CDELT2"] = (float(pixel_scale) / 3600.0, "[deg/pix] Axis 2 coordinate increment")
    hdr["CTYPE1"] = ("LINEAR", "Linear coordinate system")
    hdr["CTYPE2"] = ("LINEAR", "Linear coordinate system")
    hdr["CUNIT1"] = ("deg", "Coordinate units")
    hdr["CUNIT2"] = ("deg", "Coordinate units")

    # Contributing detectors and star counts
    hdr["NDET"] = (n_det, "Number of contributing detectors")
    if detector_summaries:
        det_list_str = ",".join([str(d.get("detector", "")) for d in detector_summaries])
        if len(det_list_str) > 68:
            det_list_str = f"{detector_summaries[0].get('detector', '')}..{detector_summaries[-1].get('detector', '')}"
    else:
        det_list_str = "NONE"
    hdr["DETLIST"] = (det_list_str, "Contributing detectors")

    n_f = sum(d.get("faint", 0) for d in detector_summaries)
    n_m = sum(d.get("medium", 0) for d in detector_summaries)
    n_b = sum(d.get("bright", 0) for d in detector_summaries)
    n_tot = n_f + n_m + n_b
    hdr["NSTARS"] = (int(n_tot), "Total stars pooled across all tiers")
    hdr["NSTAR_F"] = (int(n_f), "Stars in faint tier")
    hdr["NSTAR_M"] = (int(n_m), "Stars in medium tier")
    hdr["NSTAR_B"] = (int(n_b), "Stars in bright tier")
    hdr["N_BRIGHT"] = (int(n_b), "Count of bright stars used")
    hdr["N_MEDIUM"] = (int(n_m), "Count of medium stars used")
    hdr["N_FAINT"] = (int(n_f), "Count of faint stars used")
    hdr["N_TOTAL"] = (int(n_tot), "Total count of stars used")

    # Scale factors
    k_fm = diagnostics.get("k_fm")
    k_mb = diagnostics.get("k_mb")
    hdr["SCALE_FM"] = (float(k_fm) if k_fm is not None else 1.0, "Faint-to-Medium scale factor k_FM")
    hdr["SCALE_MB"] = (float(k_mb) if k_mb is not None else 1.0, "Medium-to-Bright scale factor k_MB")
    hdr["K_FM"] = (float(k_fm) if k_fm is not None else -1.0, "Faint-to-Medium scale factor")
    hdr["K_MB"] = (float(k_mb) if k_mb is not None else -1.0, "Medium-to-Bright scale factor")

    # Spike angles and orientation
    base_ang_str = ",".join(f"{a:.2f}" for a in ROMAN_BASE_SPIKE_ANGLES_DEG)
    hdr["BASE_ANG"] = (base_ang_str, "Base spike angles (deg)")
    hdr["DET_OFF"] = (float(NOMINAL_DETECTOR_OFFSET_DEG), "Detector alignment clocking offset (deg)")

    if detector_summaries:
        mean_pa = float(np.mean([d.get("pa_aperture", -110.0) for d in detector_summaries]))
    else:
        mean_pa = -110.0
    hdr["PA_APER"] = (mean_pa, "Mean aperture position angle (deg)")
    net_rot = (mean_pa + NOMINAL_DETECTOR_OFFSET_DEG) % 360.0
    hdr["NET_ROT"] = (float(net_rot), "Net spike rotation angle (deg)")

    # Diagnostics & Provenance
    tot_flux = diagnostics.get("total_flux_raw", 1.0)
    hdr["TOTALFLX"] = (float(tot_flux), "Pre-normalization integrated total flux")
    hdr["SUM_FLUX"] = (float(np.sum(composite_epsf)), "Integrated canvas flux")
    hdr["PEAKFLUX"] = (float(np.max(composite_epsf)), "Peak pixel flux in normalized canvas")
    hdr["NORM"] = ("UNIT_FLUX", "Flux normalization status")
    hdr["PROV_VER"] = (str(__version__), "Roman ePSF pipeline version")
    hdr["DATE_UTC"] = (datetime.now(timezone.utc).isoformat(), "FITS creation UTC timestamp")

    # 2. Secondary HDU: COVERAGE Map
    cf = diagnostics.get("cov_faint")
    cm = diagnostics.get("cov_medium")
    cb = diagnostics.get("cov_bright")
    cov_canvas = np.zeros((S, S), dtype=np.int32)
    if cf is not None:
        cov_canvas += _embed_or_crop_canvas(cf, S).astype(np.int32)
    if cm is not None:
        cov_canvas += _embed_or_crop_canvas(cm, S).astype(np.int32)
    if cb is not None:
        cov_canvas += _embed_or_crop_canvas(cb, S).astype(np.int32)

    cov_hdu = fits.ImageHDU(data=cov_canvas, name="COVERAGE")
    cov_hdu.header["BUNIT"] = ("STAR_COUNT", "Number of valid stars per pixel")

    # 3. Secondary HDU: RADIAL_PROFILES
    r_max = int((S - 1) // 2)
    max_profile_r = min(r_max, 500)
    radii = np.arange(1.0, max(max_profile_r, 1) + 1.0, 1.0)
    r_c, prof_c = measure_radial_profile_1d(composite_epsf, rmax=int(radii[-1]), growth_rate=1.03)[:2]

    if len(r_c) > 0:
        interp_c = np.interp(radii, r_c, prof_c, right=0.0)
    else:
        interp_c = np.zeros_like(radii)

    prof_dict = {
        "RADIUS_PX": radii,
        "RADIUS_ARCSEC": radii * float(pixel_scale),
        "FLUX_COMPOSITE": interp_c,
    }
    rf = diagnostics.get("r_f")
    pf = diagnostics.get("prof_f")
    if rf is not None and pf is not None and len(rf) > 0 and len(pf) > 0:
        prof_dict["FLUX_FAINT"] = np.interp(radii, rf, pf, right=np.nan)
    rm = diagnostics.get("r_m")
    pm = diagnostics.get("prof_m_scaled")
    if rm is not None and pm is not None and len(rm) > 0 and len(pm) > 0:
        prof_dict["FLUX_MED_SCALED"] = np.interp(radii, rm, pm, right=np.nan)
    rb = diagnostics.get("r_b")
    pb = diagnostics.get("prof_b")
    if rb is not None and pb is not None and len(rb) > 0 and len(pb) > 0:
        k_mb_val = k_mb if k_mb is not None else 1.0
        prof_dict["FLUX_BRIGHT_SCALED"] = np.interp(radii, rb, pb * k_mb_val, right=np.nan)

    prof_table = Table(prof_dict)
    prof_hdu = fits.BinTableHDU(prof_table, name="RADIAL_PROFILES")

    # 4. Secondary HDU: DETECTOR_SUMMARY
    if detector_summaries:
        det_rows = {
            "DETECTOR": [str(d.get("detector", "")) for d in detector_summaries],
            "N_FAINT": [int(d.get("faint", 0)) for d in detector_summaries],
            "N_MEDIUM": [int(d.get("medium", 0)) for d in detector_summaries],
            "N_BRIGHT": [int(d.get("bright", 0)) for d in detector_summaries],
            "N_TOTAL": [int(d.get("total", 0)) for d in detector_summaries],
            "PA_APER_DEG": [float(d.get("pa_aperture", 0.0)) for d in detector_summaries],
            "PIXSCALE": [float(d.get("pixel_scale", pixel_scale)) for d in detector_summaries],
            "TIME_SEC": [float(d.get("time_s", 0.0)) for d in detector_summaries],
            "STATUS": [str(d.get("status", "SUCCESS")) for d in detector_summaries],
        }
    else:
        det_rows = {
            "DETECTOR": np.array([], dtype=str),
            "N_FAINT": np.array([], dtype=int),
            "N_MEDIUM": np.array([], dtype=int),
            "N_BRIGHT": np.array([], dtype=int),
            "N_TOTAL": np.array([], dtype=int),
            "PA_APER_DEG": np.array([], dtype=float),
            "PIXSCALE": np.array([], dtype=float),
            "TIME_SEC": np.array([], dtype=float),
            "STATUS": np.array([], dtype=str),
        }
    det_table = Table(det_rows)
    det_hdu = fits.BinTableHDU(det_table, name="DETECTOR_SUMMARY")

    hdul = fits.HDUList([primary_hdu, cov_hdu, prof_hdu, det_hdu])
    hdul.writeto(target_path, overwrite=True)
    return target_path


__all__ = [
    "stack_tier_stamps_torch",
    "measure_radial_profile_1d",
    "determine_overlap_scale_factor_dual",
    "determine_overlap_scale_factor",
    "normalize_stamps_within_tier",
    "blend_2d_annular_profiles",
    "_embed_or_crop_canvas",
    "assemble_composite_extended_psf",
    "serialize_composite_epsf_fits",
]
