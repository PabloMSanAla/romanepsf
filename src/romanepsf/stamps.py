"""
Postage Stamp Extraction, Adaptive Sizing, Subpixel Alignment, and Background Subtraction.

Milestone 2, Features 9, 10, 11:
1. Adaptive odd stamp sizing by stellar tier:
   - Faint (m >= 13.0): 81x81 pixels
   - Medium (11.0 <= m < 13.0): 201x201 pixels
   - Bright (m < 11.0): up to 1001x1001 pixels (dynamically scaled via Moffat extension)
2. Accurate cutout extraction with boundary padding and coordinate tracking.
3. Robust annular or percentile background estimation and subtraction per stamp.
4. Subpixel bicubic spline realignment to exact integer grid center ((S-1)/2, (S-1)/2)
   with NaN guarding and flux conservation.
5. Faint core DQ bit 1 (SATURATED) protection against zeroing valid positive core pixels.
6. Seamless integration with RomanL2Data and tiered catalog DataFrames.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union
import logging
import numpy as np
import pandas as pd
from scipy.ndimage import shift, map_coordinates, uniform_filter

from romanepsf.loader import (
    RomanL2Data,
    DQ_FLAGS,
    get_dq_mask,
    NOMINAL_PIXEL_SCALE,
    MJYSR_SB_ZP_AB,
    flux_to_surface_brightness_zp,
)
from romanepsf.catalog import get_psf_extension_moffat
from romanepsf.masking import mask_contaminants_with_spikes_protected

logger = logging.getLogger("romanepsf.stamps")


@dataclass
class StellarStamp:
    """Container for a single preprocessed, aligned, and background-subtracted stellar stamp."""
    source_id: Any
    tier: str
    mag: float
    data: np.ndarray            # Sub-pixel aligned flux image (float32)
    mask: np.ndarray            # Boolean mask (True = bad / contaminated / saturated)
    center_original: Tuple[float, float]
    size: int
    norm_factor: float = 1.0    # Photometric scale factor relative to reference tier
    bkg_value: float = 0.0      # Estimated local background subtracted from stamp
    bkg_rms: float = 0.0        # Background RMS uncertainty
    oversample: int = 1         # Subpixel oversampling factor (e.g. 4 for faint/medium)
    r_sat_px: float = 0.0       # Connected central core saturation radius (px) from DQ
    snr_blend: float = 0.0      # Empirical annular SNR measured in blend_depth annulus
    exposure_time: float = 0.0  # Exposure time of source frame (seconds)
    zp_sb: float = MJYSR_SB_ZP_AB  # Surface brightness AB zero-point of source frame
    debug_info: Optional[Dict[str, Any]] = None


# Alias for PROJECT.md contract compatibility
StampData = StellarStamp


def measure_stamp_blend_snr(
    data: np.ndarray,
    mask: Optional[np.ndarray],
    mag: float,
    bkg_rms: float,
    blend_depth: Tuple[float, float] = (24.0, 25.0),
    pixel_scale: float = NOMINAL_PIXEL_SCALE,
) -> float:
    """
    Measure the empirical annular SNR of a background-subtracted stellar stamp
    across the radial annulus corresponding to blend_depth = (mu_b1, mu_b2).

    SNR_meas = median(flux_valid_in_annulus) / (bkg_rms / sqrt(N_valid))
    """
    if data is None or data.size == 0 or not np.isfinite(bkg_rms) or bkg_rms <= 0.0:
        return 0.0

    ny, nx = data.shape
    cx, cy = (nx - 1) / 2.0, (ny - 1) / 2.0
    r_max = min(cx, cy)

    d1, d2 = float(min(blend_depth[0], blend_depth[1])), float(max(blend_depth[0], blend_depth[1]))
    mag_val = float(mag) if (mag is not None and np.isfinite(mag)) else 15.0

    r_in = float(get_psf_extension_moffat(mag_val, depth=d1)) / float(pixel_scale)
    r_out = float(get_psf_extension_moffat(mag_val, depth=d2)) / float(pixel_scale)

    r_in = max(1.0, min(r_in, r_max - 1.5))
    r_out = max(r_in + 1.0, min(r_out, r_max))

    yy, xx = np.indices((ny, nx))
    r = np.hypot(xx - cx, yy - cy)

    valid = np.isfinite(data) & (r >= r_in) & (r <= r_out)
    if mask is not None:
        valid &= (~mask)

    n_valid = int(np.sum(valid))
    if n_valid < 5:
        return 0.0

    med_flux = float(np.median(data[valid]))
    if not np.isfinite(med_flux) or med_flux <= 0.0:
        return 0.0

    snr = med_flux / (float(bkg_rms) / np.sqrt(float(n_valid)))
    return float(snr) if np.isfinite(snr) else 0.0


def measure_stamp_core_sharpness(
    data: np.ndarray,
    mask: Optional[np.ndarray] = None,
    min_core_to_ring: float = 1.5,
) -> Dict[str, Any]:
    """
    Measure empirical core sharpness and concentration of an aligned postage stamp
    to detect unflagged saturated, nonlinear, ramp-clipped, off-center, or extended
    interlopers that must not contaminate the unsaturated 'faint' core tier.

    Returns a dictionary containing:
    - core_valid_frac : fraction of finite unmasked pixels within r <= 1.5 px
    - i_center        : central flux (center pixel if valid, else max valid in r <= 1.05 px)
    - i_ring_mid      : median valid flux in 2.5 <= r <= 4.5 px
    - i_ring_out      : median valid flux in 4.5 <= r <= 10.0 px
    - core_to_ring    : i_center / i_ring_mid
    - core_to_wing    : i_center / i_ring_out
    - is_flat_or_dipping : True if core is masked, non-positive, flat-topped, or dipping
    """
    out: Dict[str, Any] = {
        "core_valid_frac": 0.0,
        "i_center": np.nan,
        "i_ring_mid": np.nan,
        "i_ring_out": np.nan,
        "core_to_ring": np.nan,
        "core_to_wing": np.nan,
        "is_flat_or_dipping": True,
    }
    if data is None or data.ndim != 2 or data.size == 0:
        return out

    ny, nx = data.shape
    cy, cx = (ny - 1) / 2.0, (nx - 1) / 2.0
    r_max = min(cx, cy)

    valid = np.isfinite(data)
    if mask is not None:
        valid &= (~np.asarray(mask, dtype=bool))

    yy, xx = np.indices((ny, nx))
    r = np.hypot(xx - cx, yy - cy)

    in_core_15 = r <= 1.5
    n_core_tot = int(np.sum(in_core_15))
    n_core_val = int(np.sum(valid & in_core_15))
    core_valid_frac = (n_core_val / float(n_core_tot)) if n_core_tot > 0 else 0.0
    out["core_valid_frac"] = float(core_valid_frac)

    iy0, ix0 = int(round(cy)), int(round(cx))
    if 0 <= iy0 < ny and 0 <= ix0 < nx and valid[iy0, ix0]:
        i_center = float(data[iy0, ix0])
    else:
        inner_vals = data[valid & (r <= 1.05)]
        i_center = float(np.max(inner_vals)) if inner_vals.size > 0 else np.nan
    out["i_center"] = i_center

    if r_max >= 5.0:
        mid_vals = data[valid & (r >= 2.5) & (r <= 4.5)]
        if mid_vals.size >= 4:
            out["i_ring_mid"] = float(np.median(mid_vals))

    if r_max >= 6.0:
        r_out_hi = min(10.0, r_max)
        out_vals = data[valid & (r >= 4.5) & (r <= r_out_hi)]
        if out_vals.size >= 6:
            out["i_ring_out"] = float(np.median(out_vals))

    i_mid = out["i_ring_mid"]
    i_out = out["i_ring_out"]

    if np.isfinite(i_center) and i_center > 0.0:
        if np.isfinite(i_mid):
            out["core_to_ring"] = float(i_center / i_mid) if i_mid > 0.0 else float("inf")
        if np.isfinite(i_out):
            out["core_to_wing"] = float(i_center / i_out) if i_out > 0.0 else float("inf")

    flat_or_dipping = (
        (core_valid_frac < 0.5)
        or (not np.isfinite(i_center))
        or (i_center <= 0.0)
        or (np.isfinite(i_mid) and i_mid > 0.0 and i_center <= float(min_core_to_ring) * i_mid)
    )
    out["is_flat_or_dipping"] = bool(flat_or_dipping)
    return out


def get_adaptive_stamp_size(
    mag: float,
    tier: str,
    max_size: int = 1001,
    pixel_scale: float = 0.11,
    faint_size: int = 81,
    medium_size: int = 201,
    adaptive_all_tiers: bool = False,
    bkg_outer_depth: float = 31.0,
) -> int:
    """
    Calculate an odd-integer postage stamp size tailored to the star's magnitude and tier.

    When adaptive_all_tiers=True (used in adaptive multi-exposure mode), faint and medium
    stamps also scale dynamically with magnitude so bright unsaturated stars from short
    exposures are not truncated by a fixed faint_size box.
    """
    t = str(tier).lower().strip()
    if t == "bright":
        ext_arcsec = get_psf_extension_moffat(mag, depth=30.0)
        # Allocate 2.2x extension to capture full wings and diffraction spikes
        raw_sz = int(round(ext_arcsec * 2.2 / pixel_scale))
        sz = min(max(raw_sz, 301), max_size)
    elif adaptive_all_tiers:
        ext_arcsec = get_psf_extension_moffat(mag, depth=float(bkg_outer_depth))
        raw_sz = int(round(ext_arcsec * 2.15 / pixel_scale))
        if t == "medium":
            sz = min(max(raw_sz, min(medium_size, 151)), max_size)
        else:  # faint
            faint_cap = max(medium_size, 251)
            sz = min(max(raw_sz, faint_size), faint_cap)
    elif t == "medium":
        sz = medium_size
    else:  # faint
        sz = faint_size

    # Ensure odd dimension so that (sz - 1) / 2 is an exact integer index
    if sz % 2 == 0:
        sz += 1
    return sz


def get_science_stamp_size(
    mag: float,
    tier: str,
    blend_depth: Tuple[float, float] = (24.0, 25.0),
    pixel_scale: float = 0.11,
    faint_size: int = 81,
    medium_size: int = 201,
    max_size: int = 1001,
    margin_factor: float = 1.5,
) -> int:
    """
    Calculate the tight odd-integer science stamp size retained after local sky subtraction.

    Faint and Medium stars only contribute signal out to ~blend_depth (e.g. 25 mag/arcsec^2),
    so cropping them down after measuring the 29-31 mag/arcsec^2 sky annulus reduces pooled
    memory and downstream masking cost by 10-25x without losing science signal.
    Bright stars retain their full extended wing footprint.
    """
    t = str(tier).lower().strip()
    if t == "bright":
        return get_adaptive_stamp_size(
            mag=mag, tier="bright", max_size=max_size, pixel_scale=pixel_scale,
            faint_size=faint_size, medium_size=medium_size,
        )

    outer_blend = float(max(blend_depth[0], blend_depth[1]))
    r_blend_px = float(get_psf_extension_moffat(mag, depth=outer_blend)) / float(pixel_scale)
    raw_sz = int(np.ceil(2.0 * margin_factor * r_blend_px)) + 1

    if t == "faint":
        faint_cap = min(max(medium_size, 251), 301)
        sz = min(max(raw_sz, faint_size), faint_cap)
    else:  # medium
        med_min = min(medium_size, 151)
        med_cap = min(max(medium_size, 401), max_size)
        sz = min(max(raw_sz, med_min), med_cap)

    if sz % 2 == 0:
        sz += 1
    return sz


def extract_cutout(
    image: np.ndarray,
    center: Tuple[float, float],
    size: int,
    fill_value: float = np.nan,
) -> Tuple[np.ndarray, Tuple[int, int]]:
    """
    Extract a square cutout of size (size, size) centered at integer rounded coordinates.
    Pads with fill_value if the cutout extends beyond image boundaries.

    Parameters
    ----------
    image : np.ndarray
        2D source array (H, W).
    center : (cx, cy)
        Continuous or integer coordinates of the star center.
    size : int
        Odd integer size of the desired square cutout.
    fill_value : float, default np.nan
        Value used to pad pixels outside the source image boundary.

    Returns
    -------
    cutout : np.ndarray
        Extracted square array of shape (size, size).
    (ix, iy) : Tuple[int, int]
        Integer rounded coordinates used as the cutout center.
    """
    height, width = image.shape
    cx, cy = center
    ix, iy = int(round(cx)), int(round(cy))
    half = (size - 1) // 2

    x0 = ix - half
    x1 = ix + half + 1
    y0 = iy - half
    y1 = iy + half + 1

    out = np.full((size, size), fill_value, dtype=image.dtype)

    # Intersection with image bounds
    src_x0 = max(0, x0)
    src_x1 = min(width, x1)
    src_y0 = max(0, y0)
    src_y1 = min(height, y1)

    dst_x0 = src_x0 - x0
    dst_x1 = dst_x0 + (src_x1 - src_x0)
    dst_y0 = src_y0 - y0
    dst_y1 = dst_y0 + (src_y1 - src_y0)

    if src_x1 > src_x0 and src_y1 > src_y0:
        out[dst_y0:dst_y1, dst_x0:dst_x1] = image[src_y0:src_y1, src_x0:src_x1]

    return out, (ix, iy)


def estimate_stamp_background(
    stamp: np.ndarray,
    mask: Optional[np.ndarray] = None,
    mag: Optional[float] = None,
    pixel_scale: float = NOMINAL_PIXEL_SCALE,
    annulus_depth: Tuple[float, float] = (29.0, 31.0),
    sigma_lower: float = 3.0,
    sigma_upper: float = 2.0,
    maxiters: int = 10,
    method: str = "annulus",
    r_inner_frac: float = 0.80,
    r_outer_frac: float = 0.98,
    percentile_val: float = 10.0,
) -> Tuple[float, float]:
    """
    Robustly estimate the local sky background level (median) and RMS noise (std)
    in a postage stamp using an annular aperture defined by surface brightness depth
    (27-28 mag/arcsec^2 from get_psf_extension_moffat) and astropy.stats.sigma_clipped_stats.

    Parameters
    ----------
    stamp : np.ndarray
        2D flux array.
    mask : np.ndarray, optional
        Boolean mask where True denotes bad/masked pixels to ignore.
    mag : float, optional
        Magnitude of the target star. If provided, calculates the annulus radii
        at annulus_depth[0] and annulus_depth[1] via get_psf_extension_moffat.
    pixel_scale : float, default NOMINAL_PIXEL_SCALE (0.11)
        Pixel scale in arcsec/pixel.
    annulus_depth : tuple of float, default (27.0, 28.0)
        Surface brightness depths in mag arcsec^-2 defining the annulus inner/outer boundaries.
    sigma_lower : float, default 3.0
        Lower sigma clipping threshold for astropy.stats.sigma_clipped_stats.
    sigma_upper : float, default 2.0
        Upper sigma clipping threshold for astropy.stats.sigma_clipped_stats.
    maxiters : int, default 10
        Maximum clipping iterations for astropy.stats.sigma_clipped_stats.
    method : {'annulus', 'percentile'}, default 'annulus'
        Background estimation strategy.
    r_inner_frac : float, default 0.80
        Fallback inner radius fraction of stamp half-width if mag is None.
    r_outer_frac : float, default 0.98
        Fallback outer radius fraction of stamp half-width if mag is None.
    percentile_val : float, default 10.0
        Percentile value if method='percentile' or fallback occurs.

    Returns
    -------
    bkg_val : float
        Robust median background level.
    bkg_rms : float
        Robust standard deviation (RMS noise) of the background.
    """
    from astropy.stats import sigma_clipped_stats

    ny, nx = stamp.shape
    cx, cy = (nx - 1) / 2.0, (ny - 1) / 2.0
    r_max = max(cx, cy)

    grid_y, grid_x = np.indices((ny, nx))
    r = np.hypot(grid_x - cx, grid_y - cy)

    valid = np.isfinite(stamp)
    if mask is not None:
        valid &= (~mask)

    if method == "annulus":
        if mag is not None and np.isfinite(mag):
            d1, d2 = float(annulus_depth[0]), float(annulus_depth[1])
            d_in, d_out = min(d1, d2), max(d1, d2)
            r_in_arc = get_psf_extension_moffat(mag, depth=d_in)
            r_out_arc = get_psf_extension_moffat(mag, depth=d_out)
            r_in = float(r_in_arc / pixel_scale)
            r_out = float(r_out_arc / pixel_scale)

            # Safety clamping to stamp dimensions
            if r_out > 0.98 * r_max:
                r_out = 0.98 * r_max
            if r_in >= r_out - 1.0:
                r_in = max(1.0, 0.75 * r_out)
            if r_in < 3.0:
                r_in = 3.0
            if r_out <= r_in + 1.0:
                r_out = min(r_max, r_in + 5.0)
        else:
            r_in = r_inner_frac * r_max
            r_out = r_outer_frac * r_max

        annulus_mask = valid & (r >= r_in) & (r <= r_out)
        annulus_pix = stamp[annulus_mask]

        if len(annulus_pix) >= 10:
            _, med, std = sigma_clipped_stats(
                annulus_pix,
                sigma_lower=sigma_lower,
                sigma_upper=sigma_upper,
                maxiters=maxiters,
            )
            bkg_val = float(med) if np.isfinite(med) else 0.0
            bkg_rms = float(std) if (np.isfinite(std) and std >= 0.0) else 0.0
            return bkg_val, bkg_rms

    # Fallback to outer pixels or all valid pixels
    outer_pix = stamp[valid & (r >= 0.5 * r_max)]
    if len(outer_pix) < 10:
        outer_pix = stamp[valid]

    if len(outer_pix) == 0:
        return 0.0, 0.0

    _, med, std = sigma_clipped_stats(
        outer_pix,
        sigma_lower=sigma_lower,
        sigma_upper=sigma_upper,
        maxiters=maxiters,
    )
    bkg_val = float(med) if np.isfinite(med) else float(np.percentile(outer_pix, percentile_val))
    bkg_rms = float(std) if (np.isfinite(std) and std >= 0.0) else (float(np.nanstd(outer_pix)) if len(outer_pix) > 1 else 0.0)
    return bkg_val, bkg_rms


def subtract_stamp_background(stamp: np.ndarray, bkg_val: float) -> np.ndarray:
    """Subtract scalar background level while preserving NaNs."""
    return stamp - bkg_val


def recenter_and_align_stamp(
    stamp: np.ndarray,
    mask: np.ndarray,
    subpixel_offset: Tuple[float, float],
    fill_bkg: Optional[float] = None,
    order: int = 3,
    oversample: int = 1,
) -> Tuple[np.ndarray, np.ndarray]:
    """
    Shift stamp and mask so the star's continuous centroid aligns exactly with the grid center.
    Optionally evaluates on an oversampled subpixel grid (e.g. oversample=4).

    Parameters
    ----------
    stamp : np.ndarray
        Cutout flux image.
    mask : np.ndarray
        Boolean mask (True = bad / masked).
    subpixel_offset : (dx, dy)
        Fractional offset (centroid - integer_center).
        To center the peak, we apply shift (-dy, -dx).
    fill_bkg : float, optional
        Background fill value for NaNs before spline evaluation.
    order : int, default 3
        Spline interpolation order for science flux (order=3 bicubic).
        Mask is always shifted with order=0 (nearest neighbor).
    oversample : int, default 1
        Subpixel oversampling factor (e.g. 4 for 4x oversampling).

    Returns
    -------
    aligned_data : np.ndarray (float32)
        Subpixel centered flux array (at native or oversampled resolution).
    aligned_mask : np.ndarray (bool)
        Shifted boolean mask with newly exposed boundary pixels marked True.
    """
    dx, dy = subpixel_offset

    # Fill NaNs with median background prior to spline shift to avoid NaN propagation
    valid = np.isfinite(stamp) & (~mask)
    if fill_bkg is not None:
        bkg = fill_bkg
    else:
        bkg = float(np.median(stamp[valid])) if np.any(valid) else 0.0

    clean_stamp = np.where(np.isfinite(stamp), stamp, bkg)

    if oversample <= 1:
        shift_y = -dy
        shift_x = -dx
        aligned_data = shift(clean_stamp, [shift_y, shift_x], order=order, mode="constant", cval=bkg)
        aligned_mask = shift(mask.astype(float), [shift_y, shift_x], order=0, mode="constant", cval=1.0) > 0.5
        aligned_mask |= (~np.isfinite(aligned_data))
        return aligned_data.astype(np.float32), aligned_mask

    # Continuous subpixel oversampled alignment
    ny, nx = stamp.shape
    O = int(oversample)
    ny_over = (ny - 1) * O + 1
    nx_over = (nx - 1) * O + 1
    cy_over = (ny_over - 1) / 2.0
    cx_over = (nx_over - 1) / 2.0
    cy_in = (ny - 1) / 2.0
    cx_in = (nx - 1) / 2.0

    u = np.arange(nx_over, dtype=np.float64)
    v = np.arange(ny_over, dtype=np.float64)
    uu, vv = np.meshgrid(u, v)

    x_sample = cx_in + dx + (uu - cx_over) / O
    y_sample = cy_in + dy + (vv - cy_over) / O

    aligned_data = map_coordinates(clean_stamp, [y_sample, x_sample], order=order, mode="constant", cval=bkg)
    aligned_mask = map_coordinates(mask.astype(float), [y_sample, x_sample], order=0, mode="constant", cval=1.0) > 0.5
    aligned_mask |= (~np.isfinite(aligned_data))

    return aligned_data.astype(np.float32), aligned_mask


def downsample_oversampled_stamp(image: np.ndarray, oversample: int = 4) -> np.ndarray:
    """
    Downsample an oversampled array by physical detector pixel area integration (boxcar block average).
    """
    O = int(oversample)
    if O <= 1:
        return image
    ny_over, nx_over = image.shape
    filtered = uniform_filter(image.astype(np.float32), size=O, mode="constant", cval=0.0)
    idx_y = np.arange(0, ny_over, O)
    idx_x = np.arange(0, nx_over, O)
    return filtered[np.ix_(idx_y, idx_x)].astype(np.float32)


def _get_row_magnitude(row: pd.Series, preferred_col: str = "mag_lambda") -> float:
    """Safely extract star magnitude from catalog row across column naming variants."""
    if preferred_col in row and pd.notna(row[preferred_col]):
        try:
            return float(row[preferred_col])
        except (ValueError, TypeError):
            pass

    for col in ["mag_lambda", "phot_g_mean_mag", "phot_g_mean_mag_AB", "mag"]:
        if col in row and pd.notna(row[col]):
            try:
                return float(row[col])
            except (ValueError, TypeError):
                continue

    return 15.0  # Safe faint magnitude fallback


def process_star_stamps(
    l2_data: RomanL2Data,
    catalog_df: pd.DataFrame,
    spikes_cfg: Optional[Any] = None,
    stamps_cfg: Optional[Any] = None,
    max_bright_size: int = 1001,
    faint_size: int = 81,
    medium_size: int = 201,
    max_stars_per_tier: Optional[Dict[str, int]] = None,
    subtract_background: bool = True,
    bkg_method: str = "annulus",
    mag_col: str = "mag_lambda",
    faint_core_protect_finite: bool = True,
    companion_stars: Optional[pd.DataFrame] = None,
    companion_depth: float = 28.0,
    include_debug_cutouts: bool = False,
    adaptive_mode: bool = False,
    blend_depth: Optional[Tuple[float, float]] = None,
    min_snr: Optional[float] = None,
) -> Dict[str, List[StellarStamp]]:
    """
    Extract, mask, recenter, and align postage stamps for isolated stars grouped by tier.

    Handles config schema polymorphic arguments:
    Can be called as:
      process_star_stamps(l2, df)
      process_star_stamps(l2, df, max_bright_size=1001, max_stars_per_tier={...})
      process_star_stamps(l2, df, spikes_cfg, stamps_cfg)

    Parameters
    ----------
    l2_data : RomanL2Data
        Calibrated detector dataset.
    catalog_df : pd.DataFrame
        Filtered and tiered catalog of isolated stars.
    spikes_cfg : SpikesSection or int, optional
        Spike configuration object or positional max_bright_size.
    stamps_cfg : StampsSection or dict, optional
        Stamp configuration dataclass or positional max_stars_per_tier.
    max_bright_size : int, default 1001
        Maximum cutout size for bright stars.
    max_stars_per_tier : dict, optional
        Limits on number of stars per tier (e.g. {'bright': 10, 'medium': 30, 'faint': 50}).
    subtract_background : bool, default True
        If True, estimates and subtracts local sky background per stamp.
    bkg_method : {'annulus', 'percentile'}, default 'annulus'
        Background estimation algorithm.
    mag_col : str, default 'mag_lambda'
        Magnitude column name.
    faint_core_protect_finite : bool, default True
        If True, prevents DQ bit 1 (SATURATED) from masking valid positive core pixels in faint stars.

    Returns
    -------
    Dict[str, List[StellarStamp]]
        Processed stamps keyed by tier: 'bright', 'medium', 'faint'.
    """
    # 1. Handle polymorphic configuration argument signatures
    interp_order = 3
    if isinstance(spikes_cfg, (int, float)):
        max_bright_size = int(spikes_cfg)
        spikes_cfg = None

    if isinstance(stamps_cfg, dict):
        if "sizes" in stamps_cfg:
            sz_dict = stamps_cfg["sizes"]
            max_bright_size = sz_dict.get("bright_max", max_bright_size)
            faint_size = sz_dict.get("faint", faint_size)
            medium_size = sz_dict.get("medium", medium_size)
            if "subpixel_interpolation_order" in stamps_cfg:
                interp_order = int(stamps_cfg["subpixel_interpolation_order"])
            if "include_debug_cutouts" in stamps_cfg:
                include_debug_cutouts = bool(include_debug_cutouts or stamps_cfg["include_debug_cutouts"])
        else:
            max_stars_per_tier = stamps_cfg
            stamps_cfg = None
    elif stamps_cfg is not None and hasattr(stamps_cfg, "sizes"):
        max_bright_size = getattr(stamps_cfg.sizes, "bright_max", max_bright_size)
        faint_size = getattr(stamps_cfg.sizes, "faint", faint_size)
        medium_size = getattr(stamps_cfg.sizes, "medium", medium_size)
        faint_core_protect_finite = getattr(stamps_cfg, "faint_core_protect_finite", faint_core_protect_finite)
        interp_order = int(getattr(stamps_cfg, "subpixel_interpolation_order", interp_order))
        include_debug_cutouts = bool(include_debug_cutouts or getattr(stamps_cfg, "include_debug_cutouts", False))

    if max_stars_per_tier is None:
        max_stars_per_tier = {"bright": 20, "medium": 50, "faint": 100}

    stamps_by_tier: Dict[str, List[StellarStamp]] = {"bright": [], "medium": [], "faint": []}
    if catalog_df is None or catalog_df.empty:
        return stamps_by_tier

    roll_ref = float(getattr(l2_data, "pa_aperture", l2_data.meta.get("roll_ref", 0.0)))
    pixel_scale = float(getattr(l2_data, "pixel_scale", 0.11))

    # Base bad pixel mask (excluding SATURATED/NONLINEAR for custom faint core logic)
    dq_hard_bad = get_dq_mask(l2_data.dq, ["DO_NOT_USE", "DROPOUT"])
    dq_saturated = get_dq_mask(l2_data.dq, ["SATURATED", "NONLINEAR"])

    bkg_depth = (29.0, 31.0)
    bkg_sig_upper = 2.0
    bkg_sig_lower = 3.0
    bkg_maxiters = 10

    # Extract background configuration from stamps_cfg or spikes_cfg if provided
    bkg_cfg = None
    for cand_cfg in [stamps_cfg, spikes_cfg]:
        if cand_cfg is not None:
            if hasattr(cand_cfg, "background"):
                bkg_cfg = getattr(cand_cfg, "background")
                break
            elif isinstance(cand_cfg, dict) and "background" in cand_cfg:
                bkg_cfg = cand_cfg["background"]
                break
            elif hasattr(cand_cfg, "stamps") and hasattr(cand_cfg.stamps, "background"):
                bkg_cfg = getattr(cand_cfg.stamps, "background")
                break

    if bkg_cfg is not None:
        if hasattr(bkg_cfg, "annulus_depth"):
            bkg_depth = getattr(bkg_cfg, "annulus_depth", bkg_depth)
            bkg_sig_upper = getattr(bkg_cfg, "sigma_upper", bkg_sig_upper)
            bkg_sig_lower = getattr(bkg_cfg, "sigma_lower", bkg_sig_lower)
            bkg_maxiters = getattr(bkg_cfg, "max_iters", bkg_maxiters)
        elif isinstance(bkg_cfg, dict):
            bkg_depth = bkg_cfg.get("annulus_depth", bkg_depth)
            bkg_sig_upper = bkg_cfg.get("sigma_upper", bkg_sig_upper)
            bkg_sig_lower = bkg_cfg.get("sigma_lower", bkg_sig_lower)
            bkg_maxiters = bkg_cfg.get("max_iters", bkg_maxiters)

    for tier in ["bright", "medium", "faint"]:
        if "tier" in catalog_df.columns:
            sub_df = catalog_df[catalog_df["tier"].str.lower() == tier].copy()
        else:
            sub_df = catalog_df.copy()

        if sub_df.empty:
            continue

        # Sort brightest first (ascending magnitude) using robust magnitude helper
        mags_temp = [_get_row_magnitude(row, preferred_col=mag_col) for _, row in sub_df.iterrows()]
        sub_df["_sort_mag"] = mags_temp
        sub_df = sub_df.sort_values("_sort_mag", ascending=True).drop(columns=["_sort_mag"])

        limit = max_stars_per_tier.get(tier, len(sub_df))
        sub_df = sub_df.head(limit)

        for _, row in sub_df.iterrows():
            mag = _get_row_magnitude(row, preferred_col=mag_col)
            cx, cy = float(row["x"]), float(row["y"])

            # Resolve Gaia RA, Dec and Gaia projected coordinates on detector
            ra = float(row["ra"]) if "ra" in row and pd.notna(row["ra"]) else None
            dec = float(row["dec"]) if "dec" in row and pd.notna(row["dec"]) else None
            if "x_gaia" in row and pd.notna(row["x_gaia"]) and "y_gaia" in row and pd.notna(row["y_gaia"]):
                xg_det = float(row["x_gaia"])
                yg_det = float(row["y_gaia"])
            elif ra is not None and dec is not None and hasattr(l2_data, "wcs") and l2_data.wcs is not None:
                try:
                    if hasattr(l2_data.wcs, "backward_transform"):
                        xg_val, yg_val = l2_data.wcs.backward_transform(ra, dec)
                    elif hasattr(l2_data.wcs, "invert"):
                        xg_val, yg_val = l2_data.wcs.invert(ra, dec)
                    else:
                        xg_val, yg_val = cx, cy
                    xg_det = float(np.asarray(xg_val).flat[0])
                    yg_det = float(np.asarray(yg_val).flat[0])
                except Exception:
                    xg_det, yg_det = cx, cy
            else:
                xg_det, yg_det = cx, cy

            # 1. Determine wide sky extraction size (covers 29-31 mag/arcsec^2 sky annulus)
            # and tight post-sky science retention size (covers 1.5x blend_depth for Faint/Medium)
            bkg_outer = float(max(bkg_depth)) if isinstance(bkg_depth, (list, tuple)) and len(bkg_depth) >= 2 else 31.0
            eff_blend_depth_early = tuple(blend_depth) if blend_depth is not None else (24.0, 25.0)
            extract_sz = get_adaptive_stamp_size(
                mag=mag,
                tier=tier,
                max_size=max_bright_size,
                pixel_scale=pixel_scale,
                faint_size=faint_size,
                medium_size=medium_size,
                adaptive_all_tiers=adaptive_mode,
                bkg_outer_depth=bkg_outer,
            )
            if adaptive_mode and tier in ("faint", "medium"):
                keep_sz = get_science_stamp_size(
                    mag=mag,
                    tier=tier,
                    blend_depth=eff_blend_depth_early,
                    pixel_scale=pixel_scale,
                    faint_size=faint_size,
                    medium_size=medium_size,
                    max_size=max_bright_size,
                )
                sz = max(extract_sz, keep_sz)
            else:
                keep_sz = extract_sz
                sz = extract_sz

            # 2. Extract raw cutouts (wide enough for local sky annulus)
            raw_cutout, (ix, iy) = extract_cutout(l2_data.data, (cx, cy), sz, fill_value=np.nan)
            raw_hard_dq, _ = extract_cutout(dq_hard_bad.astype(np.uint8), (cx, cy), sz, fill_value=1)
            raw_sat_dq, _ = extract_cutout(dq_saturated.astype(np.uint8), (cx, cy), sz, fill_value=1)
            raw_vp = None
            var_p = getattr(l2_data, "var_poisson", None)
            if isinstance(var_p, np.ndarray) and var_p.ndim == 2:
                raw_vp, _ = extract_cutout(var_p, (cx, cy), sz, fill_value=np.nan)

            # 3. DQ Mask construction & Faint Core Protection
            dq_mask_bool = raw_hard_dq.astype(bool)
            sat_bool = raw_sat_dq.astype(bool)

            half = (sz - 1) // 2
            core_rad = 6.0 if tier == "bright" else 4.0

            if tier == "faint" and faint_core_protect_finite and (not adaptive_mode):
                # Legacy mode only: protect core pixels with finite positive flux from DQ bit 1
                grid_y, grid_x = np.indices((sz, sz))
                r_core = np.hypot(grid_x - half, grid_y - half)
                in_core = r_core <= core_rad
                valid_finite_pos = np.isfinite(raw_cutout) & (raw_cutout > 0)
                sat_bool[in_core & valid_finite_pos] = False

            dq_mask_bool |= sat_bool

            # 4. Background estimation & subtraction on the wide 29-31 mag cutout
            if subtract_background:
                bkg_val, bkg_rms = estimate_stamp_background(
                    raw_cutout,
                    mask=dq_mask_bool,
                    mag=mag,
                    pixel_scale=pixel_scale,
                    annulus_depth=bkg_depth,
                    sigma_lower=bkg_sig_lower,
                    sigma_upper=bkg_sig_upper,
                    maxiters=bkg_maxiters,
                    method=bkg_method,
                )
                flux_cutout = subtract_stamp_background(raw_cutout, bkg_val)
            else:
                bkg_val, bkg_rms = 0.0, 1.0
                flux_cutout = raw_cutout.copy()

            # 4.5. Crop Faint/Medium stamps tight around science blend footprint after sky subtraction
            # (keeps wide 29-31 sky measurement while shrinking stored RAM & masking CPU by 10-25x)
            if adaptive_mode and tier in ("faint", "medium") and keep_sz < sz:
                pad = (sz - keep_sz) // 2
                sl = slice(pad, pad + keep_sz)
                raw_cutout = raw_cutout[sl, sl].copy()
                flux_cutout = flux_cutout[sl, sl].copy()
                dq_mask_bool = dq_mask_bool[sl, sl].copy()
                if raw_vp is not None:
                    raw_vp = raw_vp[sl, sl].copy()
                sz = keep_sz
                half = (sz - 1) // 2

            sky_std_scalar = bkg_rms

            # 5. Apply dual-prior spike protection & contaminant masking
            comps_table = companion_stars if companion_stars is not None else catalog_df
            det_id = getattr(l2_data, "detector", None)
            bp_id = getattr(l2_data, "filter_name", "F146")
            res_map = None
            spike_diag = None
            if mask_contaminants_with_spikes_protected is not None:
                if spikes_cfg is not None:
                    res_tuple = mask_contaminants_with_spikes_protected(
                        flux_cutout,
                        dq_mask_bool,
                        pa_aperture=roll_ref,
                        cfg=spikes_cfg,
                        tier=tier,
                        companion_stars=comps_table,
                        target_center_xy=(cx, cy),
                        pixel_scale=pixel_scale,
                        companion_depth=companion_depth,
                        detector=det_id,
                        bandpass=bp_id,
                        var_poisson=raw_vp,
                        return_spike_details=True,
                        mag=mag,
                        sky_std=sky_std_scalar,
                    )
                else:
                    res_tuple = mask_contaminants_with_spikes_protected(
                        flux_cutout,
                        dq_mask_bool,
                        pa_offset_deg=roll_ref,
                        core_protection_radius_px=core_rad,
                        tier=tier,
                        companion_stars=comps_table,
                        target_center_xy=(cx, cy),
                        pixel_scale=pixel_scale,
                        companion_depth=companion_depth,
                        detector=det_id,
                        bandpass=bp_id,
                        var_poisson=raw_vp,
                        return_spike_details=True,
                        mag=mag,
                        sky_std=sky_std_scalar,
                    )
                if len(res_tuple) == 4:
                    mask, _, res_map, spike_diag = res_tuple
                else:
                    mask, _, res_map = res_tuple
            else:
                mask = dq_mask_bool | (~np.isfinite(flux_cutout))

            # 6. Sub-pixel recentering
            sub_dx = cx - ix
            sub_dy = cy - iy
            aligned_data, aligned_mask = recenter_and_align_stamp(
                flux_cutout, mask, (sub_dx, sub_dy), order=interp_order
            )

            # 6.25 Empirical core sharpness gate for Faint tier (rejects unflagged saturated/flat-topped cores)
            core_metrics = measure_stamp_core_sharpness(aligned_data, aligned_mask)
            if adaptive_mode and tier == "faint" and core_metrics["is_flat_or_dipping"]:
                logger.debug(
                    f"Rejecting faint star {row.get('source_id')} (mag={mag:.2f}): "
                    f"flat/dipping or masked core (core_valid_frac={core_metrics['core_valid_frac']:.2f}, "
                    f"core_to_ring={core_metrics['core_to_ring']:.2f})"
                )
                del raw_cutout, flux_cutout, mask, res_map, dq_mask_bool
                continue

            # 6.5 Empirical SNR verification in blend_depth annulus
            eff_blend_depth = tuple(blend_depth) if blend_depth is not None else (24.0, 25.0)
            snr_blend_meas = measure_stamp_blend_snr(
                aligned_data,
                aligned_mask,
                mag=mag,
                bkg_rms=bkg_rms,
                blend_depth=eff_blend_depth,
                pixel_scale=pixel_scale,
            )
            if adaptive_mode and (min_snr is not None) and float(min_snr) > 0.0:
                if snr_blend_meas < float(min_snr):
                    logger.debug(
                        f"Rejecting {tier} star {row.get('source_id')} (mag={mag:.2f}): "
                        f"measured blend SNR={snr_blend_meas:.2f} < min_snr={min_snr:.2f}"
                    )
                    del raw_cutout, flux_cutout, mask, res_map, dq_mask_bool
                    continue

            r_sat_val = float(row["r_sat_px"]) if ("r_sat_px" in row and pd.notna(row["r_sat_px"])) else 0.0
            exp_time_val = float(
                getattr(l2_data, "exposure_time", None)
                or (l2_data.meta.get("exposure_time", 294.10974) if isinstance(getattr(l2_data, "meta", None), dict) else 294.10974)
            )
            zp_sb_val = getattr(l2_data, "zp_sb", None)
            if zp_sb_val is None or not np.isfinite(zp_sb_val):
                zp_sb_val = flux_to_surface_brightness_zp(
                    is_calibrated=bool(getattr(l2_data, "is_calibrated", True)),
                    zp_ab=float(getattr(l2_data, "zp_ab", 26.836)),
                    pixel_scale=pixel_scale,
                )

            # Record companion stars within stamp for debug diagnostics & overlay
            stamp_companions = []
            if comps_table is not None and isinstance(comps_table, pd.DataFrame):
                max_extent = half + 50.0
                df_c = comps_table[
                    (comps_table["x"] >= cx - max_extent)
                    & (comps_table["x"] <= cx + max_extent)
                    & (comps_table["y"] >= cy - max_extent)
                    & (comps_table["y"] <= cy + max_extent)
                ]
                for _, c_row in df_c.iterrows():
                    if "source_id" in c_row and str(c_row["source_id"]) == str(row.get("source_id")):
                        continue
                    sc_x = (half + sub_dx) + (float(c_row["x"]) - cx)
                    sc_y = (half + sub_dy) + (float(c_row["y"]) - cy)
                    dist_c = np.hypot(sc_x - (half + sub_dx), sc_y - (half + sub_dy))
                    if dist_c <= core_rad:
                        continue
                    c_mag = float(c_row.get("phot_g_mean_mag", c_row.get("mag_lambda", c_row.get(mag_col, companion_depth))))
                    from romanepsf.catalog import get_psf_extension_moffat
                    r_ext = max(float(get_psf_extension_moffat(c_mag, depth=companion_depth)) / pixel_scale, 3.0)
                    if (sc_x + r_ext >= 0) and (sc_x - r_ext < sz) and (sc_y + r_ext >= 0) and (sc_y - r_ext < sz):
                        stamp_companions.append({
                            "source_id": c_row.get("source_id", "Companion"),
                            "x": sc_x,
                            "y": sc_y,
                            "radius_px": r_ext,
                            "mag": c_mag,
                        })

            rad_model = (flux_cutout - res_map) if res_map is not None else flux_cutout
            meas_x_stamp = half + sub_dx
            meas_y_stamp = half + sub_dy
            gaia_x_stamp = half + (xg_det - ix)
            gaia_y_stamp = half + (yg_det - iy)
            shift_px = float(np.hypot(cx - xg_det, cy - yg_det))
            if shift_px == 0.0 and "centroid_shift_px" in row and pd.notna(row["centroid_shift_px"]):
                shift_px = float(row["centroid_shift_px"])

            debug_dict: Dict[str, Any] = {
                "conversion_factor": float(getattr(l2_data, "conversion_factor", 1.0)),
                "is_calibrated": bool(getattr(l2_data, "is_calibrated", True)),
                "center_stamp": (meas_x_stamp, meas_y_stamp),
                "gaia_center_stamp": (gaia_x_stamp, gaia_y_stamp),
                "gaia_ra": ra,
                "gaia_dec": dec,
                "gaia_detector_xy": (xg_det, yg_det),
                "meas_detector_xy": (cx, cy),
                "shift_px": shift_px,
                "pixel_scale": pixel_scale,
                "gaia_companions": stamp_companions,
                "spike_details": spike_diag,
                "bkg_val": bkg_val,
                "bkg_rms": bkg_rms,
                "bkg_depth": bkg_depth,
                "bkg_subtracted": subtract_background,
                "core_to_ring": core_metrics.get("core_to_ring"),
                "core_to_wing": core_metrics.get("core_to_wing"),
            }
            if include_debug_cutouts:
                debug_dict.update({
                    "raw_stamp": raw_cutout,
                    "flux_cutout": flux_cutout,
                    "unaligned_mask": mask,
                    "residual": res_map if res_map is not None else np.zeros_like(flux_cutout),
                    "radial_model": rad_model,
                    "dq_mask": dq_mask_bool,
                })

            # Clean up intermediate cutout references to lower worker memory
            del raw_cutout, flux_cutout, mask, res_map, rad_model, dq_mask_bool

            stamp_obj = StellarStamp(
                source_id=row.get("source_id", None),
                tier=tier,
                mag=mag,
                data=aligned_data,
                mask=aligned_mask,
                center_original=(cx, cy),
                size=sz,
                norm_factor=1.0,
                bkg_value=bkg_val,
                bkg_rms=bkg_rms,
                r_sat_px=r_sat_val,
                snr_blend=snr_blend_meas,
                exposure_time=exp_time_val,
                zp_sb=float(zp_sb_val),
                debug_info=debug_dict,
            )
            stamps_by_tier[tier].append(stamp_obj)

    return stamps_by_tier


__all__ = [
    "StellarStamp",
    "StampData",
    "measure_stamp_blend_snr",
    "measure_stamp_core_sharpness",
    "get_adaptive_stamp_size",
    "get_science_stamp_size",
    "extract_cutout",
    "estimate_stamp_background",
    "subtract_stamp_background",
    "recenter_and_align_stamp",
    "process_star_stamps",
]
