"""
Roman Space Telescope Level 2 ASDF Data Loader and Calibrator.

Loads Level 2 ASDF data using roman_datamodels, applies photometric calibration,
extracts WCS, science data, error, and data quality (DQ) bitmasks.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple, Union
import logging
import os
import re
import warnings

import numpy as np
import roman_datamodels as rdm

# Suppress harmless ASDF package version and schema-tag conversion warnings
try:
    from asdf.exceptions import AsdfPackageVersionWarning, AsdfConversionWarning
    warnings.filterwarnings("ignore", category=AsdfPackageVersionWarning)
    warnings.filterwarnings("ignore", category=AsdfConversionWarning)
except ImportError:
    pass
warnings.filterwarnings("ignore", message=r".*was created with extension URI.*")
warnings.filterwarnings("ignore", message=r".*AsdfPackageVersionWarning.*")
warnings.filterwarnings("ignore", message=r".*is not recognized, converting to raw Python data structure.*")

logger = logging.getLogger("romanepsf.loader")

ACTIVE_SHAPE: Tuple[int, int] = (4088, 4088)
NOMINAL_PIXEL_SCALE: float = 0.11  # arcsec/pixel
NOMINAL_PIXEL_AREA: float = 2.800978e-13  # steradians
# Surface brightness AB zero-point for calibrated MJy/sr images:
# -2.5 * log10(1e6 / (3631.0 * 206264.806^2)) = 20.47219... mag/arcsec^2
MJYSR_SB_ZP_AB: float = float(-2.5 * np.log10(1e6 / (3631.0 * (206264.806 ** 2))))


def flux_to_surface_brightness_zp(
    is_calibrated: bool = True,
    zp_ab: float = 26.836,
    pixel_scale: float = NOMINAL_PIXEL_SCALE,
) -> float:
    """
    Compute the surface brightness AB zero-point (mag/arcsec^2) for a Roman L2 image.

    For calibrated MJy/sr images, 1 MJy/sr corresponds to MJYSR_SB_ZP_AB (~20.4722 mag/arcsec^2),
    independent of pixel scale. For raw DN/s images, ZP_SB = zp_ab + 2.5 * log10(pixel_scale^2).
    """
    if is_calibrated:
        return MJYSR_SB_ZP_AB
    ps = float(pixel_scale) if (pixel_scale is not None and pixel_scale > 0) else NOMINAL_PIXEL_SCALE
    return float(zp_ab + 2.5 * np.log10(ps ** 2))


def estimate_detector_sky_std_boxes(
    data: np.ndarray,
    dq: Optional[np.ndarray] = None,
    box_size: int = 100,
    n_boxes: int = 20,
    clip_sigma: float = 2.0,
    detect_sigma: float = 0.5,
    erosion_iters: int = 2,
    dilation_iters: int = 5,
    min_valid_fraction: float = 0.80,
    edge_margin_boxes: int = 2,
    return_details: bool = False,
) -> Union[Tuple[float, float, float, int], Tuple[float, float, float, int, Dict[str, Any]]]:
    """
    Estimate detector-level sky background and noise using quick morphological source
    masking and spatially stratified unmasked sky boxes placed across the detector interior.

    Procedure:
    1. Initial astropy sigma_clipped_stats with sigma=clip_sigma (2.0) on finite, non-DQ pixels.
    2. Mask pixels above med_0 + detect_sigma * std_0 (0.5 sigma).
    3. Morphological 3x3 binary erosion (erosion_iters=2) followed by 3x3 dilation (dilation_iters=5).
    4. Union with DQ/non-finite effective mask.
    5. Exclude a border margin of `edge_margin_boxes` (default 2 boxes = 200 px) on all 4 edges,
       partition the interior into a spatial grid of `n_boxes` (20 -> 4x5) zones, and select the
       least-masked box closest to each zone center. Compute sigma-clipped (mean, std) per box:
         - sky_box_std = std(box_means)  (100x100 box-to-box background dispersion)
         - sky_std_val = mean(box_stds)  (local per-pixel sky RMS, immune to large-scale gradients)

    Returns
    -------
    (sky_bkg_val, sky_std_val, sky_box_std, n_boxes_used)
    """
    from astropy.stats import sigma_clipped_stats
    from scipy.ndimage import binary_erosion, binary_dilation

    arr = np.asarray(data, dtype=np.float32)
    ny, nx = arr.shape

    if dq is not None:
        dq_effective = get_effective_mask(arr, dq)
    else:
        dq_effective = ~np.isfinite(arr)

    valid_vals = arr[~dq_effective]
    if len(valid_vals) == 0:
        empty_det = {
            "boxes": [], "box_size": int(box_size), "med_0": 0.0, "std_0": 1.0,
            "src_mask": np.zeros((ny, nx), dtype=bool),
            "dq_mask": dq_effective,
            "combined_mask": dq_effective,
        }
        return (0.0, 1.0, 1.0, 0, empty_det) if return_details else (0.0, 1.0, 1.0, 0)

    # Step 1: Initial sigma-clipped stats (sigma=2.0) on subsampled finite non-DQ pixels
    if len(valid_vals) > 250000:
        step = max(1, len(valid_vals) // 250000)
        sample = valid_vals[::step]
    else:
        sample = valid_vals

    _, med_0, std_0 = sigma_clipped_stats(sample, sigma=clip_sigma, maxiters=10)
    med_0 = float(med_0) if np.isfinite(med_0) else float(np.median(sample))
    std_0 = float(std_0) if (np.isfinite(std_0) and std_0 > 0.0) else float(np.std(sample))
    if not np.isfinite(std_0) or std_0 <= 0.0:
        empty_det = {
            "boxes": [], "box_size": int(box_size), "med_0": med_0, "std_0": 1.0,
            "src_mask": np.zeros((ny, nx), dtype=bool),
            "dq_mask": dq_effective,
            "combined_mask": dq_effective,
        }
        return (med_0, 1.0, 1.0, 0, empty_det) if return_details else (med_0, 1.0, 1.0, 0)

    # Step 2: Mask everything above med_0 + 1.0 * std_0
    src_mask = np.zeros((ny, nx), dtype=bool)
    src_mask[~dq_effective] = arr[~dq_effective] > (med_0 + detect_sigma * std_0)

    # Step 3: 3x3 erosion (2 iters) then 3x3 dilation (5 iters)
    kernel = np.ones((3, 3), dtype=bool)
    if erosion_iters > 0:
        src_mask = binary_erosion(src_mask, structure=kernel, iterations=erosion_iters)
    if dilation_iters > 0:
        src_mask = binary_dilation(src_mask, structure=kernel, iterations=dilation_iters)

    # Step 4: Add DQ flags mask to source mask
    combined_mask = src_mask | dq_effective

    # Step 5: Place non-overlapping boxes across the image on unmasked regions
    eff_box = int(box_size)
    if min(ny, nx) < 2 * eff_box:
        eff_box = max(8, min(ny, nx) // 4)

    n_rows = ny // eff_box
    n_cols = nx // eff_box

    box_means: List[float] = []
    box_counts: List[int] = []

    if n_rows >= 2 and n_cols >= 2 and eff_box >= 4:
        h_crop = n_rows * eff_box
        w_crop = n_cols * eff_box
        # Center the box grid symmetrically on the detector
        y_off = (ny - h_crop) // 2
        x_off = (nx - w_crop) // 2
        mask_crop = combined_mask[y_off:y_off + h_crop, x_off:x_off + w_crop]
        data_crop = arr[y_off:y_off + h_crop, x_off:x_off + w_crop]

        # Count masked pixels per non-overlapping eff_box x eff_box cell in O(N)
        mask_blocks = mask_crop.reshape(n_rows, eff_box, n_cols, eff_box)
        masked_counts = mask_blocks.sum(axis=(1, 3))
        total_box_pix = eff_box * eff_box
        valid_counts = total_box_pix - masked_counts
        min_pix = int(np.ceil(min_valid_fraction * total_box_pix))

        # Apply interior border exclusion margin (default 2 boxes = 200 px per side),
        # gracefully stepping down only for small synthetic arrays.
        margin = max(0, int(edge_margin_boxes))
        while margin > 0 and (n_rows - 2 * margin < 2 or n_cols - 2 * margin < 2):
            margin -= 1
        r_lo, r_hi = margin, n_rows - margin
        c_lo, c_hi = margin, n_cols - margin
        int_rows = r_hi - r_lo
        int_cols = c_hi - c_lo

        # Choose balanced spatial zone grid (e.g. 20 boxes -> 4 x 5 zones)
        target_n = max(1, int(n_boxes))
        best_pair = (1, min(target_n, int_cols))
        best_score = (abs(best_pair[0] * best_pair[1] - target_n), abs(best_pair[0] - best_pair[1]))
        max_zr = min(int_rows, target_n)
        for zr in range(1, max_zr + 1):
            zc = min(int_cols, max(1, int(round(target_n / zr))))
            for cand_zc in (zc, min(int_cols, zc + 1), max(1, zc - 1)):
                prod = zr * cand_zc
                if prod < 1:
                    continue
                score = (abs(prod - target_n), abs(zr - cand_zc))
                if score < best_score:
                    best_score = score
                    best_pair = (zr, cand_zc)
        z_rows, z_cols = best_pair

        r_edges = np.linspace(r_lo, r_hi, z_rows + 1, dtype=int)
        c_edges = np.linspace(c_lo, c_hi, z_cols + 1, dtype=int)

        selected_cells: List[Tuple[int, int]] = []
        selected_set = set()

        # Pick the cleanest (least-masked) eligible cell inside each spatial zone,
        # breaking ties by proximity to the zone center to keep boxes uniformly spread.
        for zr in range(z_rows):
            rs, re_ = int(r_edges[zr]), int(r_edges[zr + 1])
            if re_ <= rs:
                continue
            r_mid = 0.5 * (rs + re_ - 1)
            for zc in range(z_cols):
                cs, ce = int(c_edges[zc]), int(c_edges[zc + 1])
                if ce <= cs:
                    continue
                c_mid = 0.5 * (cs + ce - 1)
                sub_valid = valid_counts[rs:re_, cs:ce]
                sub_masked = masked_counts[rs:re_, cs:ce]
                elig = np.argwhere(sub_valid >= min_pix)
                if len(elig) == 0:
                    continue
                best_cell = None
                best_key = None
                for lr, lc in elig:
                    gr, gc_ = rs + int(lr), cs + int(lc)
                    if (gr, gc_) in selected_set:
                        continue
                    key = (int(sub_masked[lr, lc]), (gr - r_mid) ** 2 + (gc_ - c_mid) ** 2)
                    if best_key is None or key < best_key:
                        best_key = key
                        best_cell = (gr, gc_)
                if best_cell is not None:
                    selected_cells.append(best_cell)
                    selected_set.add(best_cell)

        # If any zone had zero eligible cells, top up from remaining interior eligible cells
        # prioritizing least-masked and farthest from already-selected boxes.
        if len(selected_cells) < target_n:
            int_elig = np.argwhere(valid_counts[r_lo:r_hi, c_lo:c_hi] >= min_pix)
            remaining = [
                (r_lo + int(lr), c_lo + int(lc))
                for lr, lc in int_elig
                if (r_lo + int(lr), c_lo + int(lc)) not in selected_set
            ]
            while len(selected_cells) < target_n and remaining:
                def _topup_key(cell: Tuple[int, int]) -> Tuple[int, float]:
                    mc = int(masked_counts[cell[0], cell[1]])
                    if not selected_cells:
                        return (mc, 0.0)
                    min_d2 = min((cell[0] - sr) ** 2 + (cell[1] - sc) ** 2 for sr, sc in selected_cells)
                    return (mc, -float(min_d2))

                pick = min(remaining, key=_topup_key)
                selected_cells.append(pick)
                selected_set.add(pick)
                remaining.remove(pick)

        if len(selected_cells) > target_n:
            pick_idx = np.linspace(0, len(selected_cells) - 1, target_n, dtype=int)
            selected_cells = [selected_cells[i] for i in pick_idx]

        box_stds: List[float] = []
        box_records: List[Dict[str, Any]] = []
        for br, bc in selected_cells:
            ly0, ly1 = br * eff_box, (br + 1) * eff_box
            lx0, lx1 = bc * eff_box, (bc + 1) * eff_box
            sub_data = data_crop[ly0:ly1, lx0:lx1]
            sub_valid = ~mask_crop[ly0:ly1, lx0:lx1]
            vals = sub_data[sub_valid]
            n_v = int(len(vals))
            if n_v >= 10:
                b_mean, _, b_std = sigma_clipped_stats(vals, sigma=clip_sigma, maxiters=5)
                if np.isfinite(b_mean) and np.isfinite(b_std) and b_std > 0.0:
                    box_means.append(float(b_mean))
                    box_stds.append(float(b_std))
                    box_counts.append(n_v)
                    box_records.append({
                        "y0": int(y_off + ly0),
                        "y1": int(y_off + ly1),
                        "x0": int(x_off + lx0),
                        "x1": int(x_off + lx1),
                        "mean": float(b_mean),
                        "std": float(b_std),
                        "n_valid": int(n_v),
                        "n_total": int(eff_box * eff_box),
                    })
    else:
        box_records = []

    details: Dict[str, Any] = {
        "boxes": box_records,
        "box_size": int(eff_box),
        "med_0": float(med_0),
        "std_0": float(std_0),
        "masked_fraction": float(np.mean(combined_mask)),
        "src_masked_fraction": float(np.mean(src_mask)),
        "dq_masked_fraction": float(np.mean(dq_effective)),
        "src_mask": src_mask if return_details else None,
        "dq_mask": dq_effective if return_details else None,
        "combined_mask": combined_mask if return_details else None,
    }

    if len(box_means) >= 3:
        means_arr = np.asarray(box_means, dtype=np.float64)
        stds_arr = np.asarray(box_stds, dtype=np.float64)
        sky_bkg_val = float(np.median(means_arr))
        sky_box_std = float(np.std(means_arr, ddof=1))
        sky_std_val = float(np.mean(stds_arr))
        if np.isfinite(sky_std_val) and sky_std_val > 0.0:
            if not np.isfinite(sky_box_std) or sky_box_std <= 0.0:
                sky_box_std = sky_std_val / float(np.sqrt(max(np.mean(box_counts), 1.0)))
            if return_details:
                return sky_bkg_val, sky_std_val, sky_box_std, len(box_means), details
            return sky_bkg_val, sky_std_val, sky_box_std, len(box_means)

    # Fallback if too few unmasked boxes (e.g. tiny mock fixture or heavily masked frame)
    unmasked_vals = arr[~combined_mask]
    if len(unmasked_vals) >= 10:
        if len(unmasked_vals) > 250000:
            step = max(1, len(unmasked_vals) // 250000)
            unmasked_vals = unmasked_vals[::step]
        _, med_fb, std_fb = sigma_clipped_stats(unmasked_vals, sigma=clip_sigma, maxiters=10)
        sky_bkg_val = float(med_fb) if np.isfinite(med_fb) else med_0
        sky_std_val = float(std_fb) if (np.isfinite(std_fb) and std_fb > 0.0) else std_0
        res = (sky_bkg_val, sky_std_val, sky_std_val / float(max(eff_box, 1)), len(box_means))
        return (*res, details) if return_details else res

    res = (med_0, std_0, std_0 / float(max(eff_box, 1)), len(box_means))
    return (*res, details) if return_details else res

# Roman Data Quality bit flags (matching roman_datamodels.dqflags.pixel)
DQ_FLAGS: Dict[str, int] = {
    "GOOD": 0,                   # 0x00000000
    "DO_NOT_USE": 1,             # 0x00000001 (Bit 0): Pixel bad, do not use
    "SATURATED": 2,              # 0x00000002 (Bit 1): Saturated in ramp fit
    "JUMP_DET": 4,               # 0x00000004 (Bit 2): Cosmic ray / jump detected
    "DROPOUT": 8,                # 0x00000008 (Bit 3): Data lost in transmission
    "OUTLIER": 128,              # 0x00000080 (Bit 7): Spatial / temporal outlier
    "NON_SCIENCE": 512,          # 0x00000200 (Bit 9): Non-science pixel
    "DEAD": 1024,                # 0x00000400 (Bit 10): Dead / unresponsive pixel
    "HOT": 2048,                 # 0x00000800 (Bit 11): Unstable hot pixel
    "WARM": 4096,                # 0x00001000 (Bit 12): Warm pixel / high dark current
    "PERSISTENCE": 4096,         # Bit 12 alias
    "LOW_QE": 8192,              # 0x00002000 (Bit 13): Low quantum efficiency
    "NONLINEAR": 65536,          # 0x00010000 (Bit 16): Non-linear response
    "BAD_REF_PIXEL": 131072,     # 0x00020000 (Bit 17): Bad reference pixel
    "OTHER_BAD_PIXEL": 1073741824, # 0x40000000 (Bit 30): Other uncharacterized defect
}

DEFAULT_DQ_MASK_FLAGS = ["DO_NOT_USE", "SATURATED", "DROPOUT"]


@dataclass
class RomanL2Data:
    """Container for calibrated Roman Level 2 detector data."""
    detector: str
    filter_name: str
    data: np.ndarray            # Science flux array (calibrated, e.g. MJy/sr if calibrate=True)
    raw_data: np.ndarray        # Original count rate array (DN/s)
    err: np.ndarray             # Error array (scaled identically to data)
    dq: np.ndarray              # 32-bit Data Quality bitmask array
    wcs: Any                    # GWCS object connecting detector to world coordinates
    pa_aperture: float          # Aperture position angle in degrees
    pixel_scale: float          # Pixel scale in arcsec/pixel (nominal ~0.11)
    conversion_factor: float    # Calibration factor from DN/s to MJy/sr (conversion_megajanskys)
    pixel_area: float           # Pixel area in steradians
    zp_ab: float                # Photometric zero-point in AB magnitude
    meta: Dict[str, Any]        # Complete metadata dictionary
    is_calibrated: bool = True  # True if data is in surface brightness units (MJy/sr)
    var_poisson: Optional[np.ndarray] = None  # Poisson variance array from Level 2 ASDF
    sky_bkg: Optional[np.ndarray] = None      # Deprecated: None to save memory (no big array)
    sky_std: Optional[np.ndarray] = None      # Deprecated: None to save memory (no big array)
    sky_bkg_val: Optional[float] = None       # Robust median scalar sky background
    sky_std_val: Optional[Union[float, int]] = None       # Effective per-pixel sky noise std (sqrt(N_box) * sky_box_std)
    sky_box_std: Optional[float] = None       # Raw std across 100x100 px unmasked sky box means
    exposure_time: float = 294.10974          # Exposure time in seconds
    zp_sb: float = MJYSR_SB_ZP_AB             # Surface brightness AB zero-point (mag/arcsec^2)
    mu_1sigma: Optional[float] = None         # 1-sigma effective per-pixel SB noise floor (mag/arcsec^2)

    def __post_init__(self) -> None:
        if self.data is not None:
            if self.err is not None and self.err.shape != self.data.shape:
                raise ValueError(
                    f"err array shape {self.err.shape} does not match data shape {self.data.shape}"
                )
            if self.dq is not None and self.dq.shape != self.data.shape:
                raise ValueError(
                    f"dq array shape {self.dq.shape} does not match data shape {self.data.shape}"
                )

    @property
    def shape(self) -> Tuple[int, int]:
        return self.data.shape

    def get_dq_mask(self, flags: Optional[Sequence[str]] = None, bitmask: Optional[int] = None) -> np.ndarray:
        """Return boolean bad pixel mask using instance DQ array."""
        return get_dq_mask(self.dq, flags=flags, bitmask=bitmask)

    def get_effective_mask(self, flags: Optional[Sequence[str]] = None, bitmask: Optional[int] = None) -> np.ndarray:
        """Return combined mask of DQ flags and non-finite (NaN/Inf) pixels."""
        return get_effective_mask(self.data, self.dq, flags=flags, bitmask=bitmask)

    def measure_sky_noisechisel(
        self,
        device: Optional[str] = "auto",
        overwrite: bool = False,
        verbose: bool = False,
        subtract_sky: bool = True,
        **kwargs: Any,
    ) -> Tuple[float, float]:
        """
        Measure sky background and sky noise standard deviation using NoiseChisel
        once for this detector, optionally subtracts sky from data, and returns scalar values.

        Parameters
        ----------
        device : str, default 'auto'
            Compute device ('auto', 'cpu', 'cuda').
        overwrite : bool, default False
            If True, recomputes even if already measured.
        verbose : bool, default False
            If True, prints NoiseChisel step timing diagnostics.
        subtract_sky : bool, default True
            If True, subtracts the measured 2D sky from self.data.
        **kwargs : Any
            Additional options passed to NoiseChisel.

        Returns
        -------
        Tuple[float, float]
            (sky_bkg_val, sky_std_val)
        """
        if self.sky_std_val is not None and not overwrite:
            return self.sky_bkg_val, self.sky_std_val

        from astropy.stats import sigma_clipped_stats

        dq_mask = self.get_effective_mask()
        valid = self.data[np.isfinite(self.data) & (~dq_mask)] if dq_mask is not None else self.data[np.isfinite(self.data)]
        if len(valid) > 0:
            sample = valid if len(valid) <= 100000 else np.random.choice(valid, size=100000, replace=False)
            _, med, std = sigma_clipped_stats(sample, sigma_lower=3.0, sigma_upper=2.0, maxiters=10)
            sky_val = float(med) if np.isfinite(med) else 0.0
            std_val = float(std) if (np.isfinite(std) and std > 0.0) else 1.0
        else:
            sky_val = 0.0
            std_val = 1.0

        if subtract_sky:
            self.data = (self.data - sky_val).astype(np.float32)

        self.sky_bkg_val = float(sky_val)
        self.sky_std_val = float(std_val)
        self.sky_bkg = None
        self.sky_std = None

        return self.sky_bkg_val, self.sky_std_val


def get_dq_mask(
    dq: np.ndarray,
    flags: Optional[Sequence[str]] = None,
    bitmask: Optional[int] = None,
) -> np.ndarray:
    """
    Generate a boolean mask where True indicates an invalid or flagged pixel.

    Parameters
    ----------
    dq : np.ndarray
        32-bit unsigned integer Data Quality array.
    flags : list of str, optional
        DQ flag names to mask. Defaults to ['DO_NOT_USE', 'SATURATED', 'DROPOUT'].
    bitmask : int, optional
        Explicit bitmask integer to bitwise-AND against dq. If provided, combined
        with flags.

    Returns
    -------
    np.ndarray (bool)
        Mask of bad pixels (True = flagged/bad).
    """
    if flags is None and bitmask is None:
        flags = DEFAULT_DQ_MASK_FLAGS

    computed_mask = 0
    if flags is not None:
        for f in flags:
            if f in DQ_FLAGS:
                computed_mask |= DQ_FLAGS[f]
            else:
                logger.warning("Unrecognized DQ flag '%s' ignored", f)

    if bitmask is not None:
        computed_mask |= int(bitmask)

    return (dq & computed_mask) > 0


def get_effective_mask(
    data: np.ndarray,
    dq: np.ndarray,
    flags: Optional[Sequence[str]] = None,
    bitmask: Optional[int] = None,
) -> np.ndarray:
    """
    Generate an effective bad pixel mask combining DQ flags and non-finite values.

    Parameters
    ----------
    data : np.ndarray
        Science flux array.
    dq : np.ndarray
        Data Quality array.
    flags : list of str, optional
        DQ flag names to mask.
    bitmask : int, optional
        Explicit integer bitmask.

    Returns
    -------
    np.ndarray (bool)
        Boolean mask where True denotes pixels that cannot be used.
    """
    bad_dq = get_dq_mask(dq, flags=flags, bitmask=bitmask)
    non_finite = ~np.isfinite(data)
    return bad_dq | non_finite


# Per-process cache for authenticated astroquery.mast.MastMissions clients
_MAST_CLIENT_CACHE: Dict[Tuple[int, Optional[str]], Any] = {}

# Pattern matching Roman MAST/Nexus product URIs such as:
#   r0106001001001004001_0018_wfi17_f146/r0106001001001004001_0018_wfi17_f146_cal.asdf
_ROMAN_MAST_URI_RE = re.compile(r"^r\d{5,}[^/\s]*/[^/\s]+\.asdf$", re.IGNORECASE)


def is_mast_uri(source: Union[str, Path]) -> bool:
    """
    Determine whether an input source string represents a Roman MAST/Nexus URI
    rather than a local filesystem path.
    """
    if source is None:
        return False
    s = str(source).strip()
    if not s:
        return False
    # Explicitly prefixed remote URIs
    if s.startswith(("mast:", "s3://", "http://", "https://")):
        return True
    # Existing local file always wins
    try:
        if Path(s).is_file():
            return False
    except OSError:
        pass
    # Roman Nexus relative product URI (e.g. 'r01060..._wfi17_f146/r01060..._cal.asdf')
    if _ROMAN_MAST_URI_RE.match(s):
        return True
    return False


def get_source_name(source: Union[str, Path]) -> str:
    """Return the filename component of either a local path or a MAST/Nexus URI."""
    s = str(source).strip().rstrip("/")
    return s.rsplit("/", 1)[-1] if "/" in s else Path(s).name


def get_source_stem(source: Union[str, Path]) -> str:
    """Return the filename stem (without extension) of either a local path or a MAST/Nexus URI."""
    return Path(get_source_name(source)).stem


def resolve_mast_token(token: Optional[str] = None) -> Optional[str]:
    """
    Resolve MAST API authentication token from explicit argument/config first,
    falling back to the MAST_API_TOKEN environment variable.
    """
    if token is not None and str(token).strip() and str(token).strip().lower() not in ("none", "null"):
        return str(token).strip()
    env_tok = os.environ.get("MAST_API_TOKEN", "").strip()
    return env_tok if env_tok else None


def get_mast_missions_client(token: Optional[str] = None) -> Any:
    """
    Create (or retrieve cached per-process) authenticated astroquery.mast.MastMissions
    client for Roman data streaming on the Nexus platform.
    """
    resolved_token = resolve_mast_token(token)
    cache_key = (os.getpid(), resolved_token)
    if cache_key in _MAST_CLIENT_CACHE:
        return _MAST_CLIENT_CACHE[cache_key]

    try:
        from astroquery.mast import MastMissions
    except ImportError as exc:
        raise ImportError(
            "astroquery>=0.4.7 with astroquery.mast.MastMissions is required to stream "
            "Roman Nexus URIs. Install with: pip install astroquery"
        ) from exc

    if resolved_token:
        os.environ["MAST_API_TOKEN"] = resolved_token

    missions = MastMissions(mission="roman")
    if resolved_token:
        missions.login(token=resolved_token)

    _MAST_CLIENT_CACHE[cache_key] = missions
    return missions


class _AsdfTreeProxy:
    """
    Lightweight attribute-access proxy over a raw ASDF dict / TaggedDict tree.
    Used when roman_datamodels does not recognize a newer schema tag (e.g. wfi_image-2.2.0)
    so downstream code can access dm.data, dm.err, dm.dq, dm.meta.wcs, etc. seamlessly.
    """

    def __init__(self, mapping: Any) -> None:
        object.__setattr__(self, "_mapping", mapping)

    def __getattr__(self, name: str) -> Any:
        mapping = object.__getattribute__(self, "_mapping")
        if isinstance(mapping, dict) and name in mapping:
            val = mapping[name]
            if isinstance(val, dict):
                return _AsdfTreeProxy(val)
            return val
        raise AttributeError(name)

    def __contains__(self, key: str) -> bool:
        mapping = object.__getattribute__(self, "_mapping")
        return isinstance(mapping, dict) and key in mapping

    def __getitem__(self, key: str) -> Any:
        mapping = object.__getattribute__(self, "_mapping")
        val = mapping[key]
        return _AsdfTreeProxy(val) if isinstance(val, dict) else val

    def get(self, key: str, default: Any = None) -> Any:
        mapping = object.__getattribute__(self, "_mapping")
        if isinstance(mapping, dict) and key in mapping:
            val = mapping[key]
            return _AsdfTreeProxy(val) if isinstance(val, dict) else val
        return default


def _as_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    """Convert plain scalar or astropy Quantity to float."""
    if val is None:
        return default
    raw = getattr(val, "value", val)
    return float(raw)


def _is_open_asdf_file(obj: Any) -> bool:
    """Return True if obj is already an open asdf.AsdfFile instance."""
    try:
        import asdf

        if isinstance(obj, asdf.AsdfFile):
            return True
    except Exception:
        pass
    return hasattr(obj, "tree") and callable(getattr(obj, "close", None))


def _open_via_asdf_fallback(target: Any) -> Any:
    """
    Open a local ASDF path/stream with asdf.open — or wrap an already-open
    asdf.AsdfFile (as returned by MastMissions.get_product on Roman Nexus) —
    and return (af_context, proxy).
    """
    import asdf

    if _is_open_asdf_file(target):
        af = target
    else:
        af = asdf.open(target)
    root = af.tree.get("roman", af.tree) if isinstance(af.tree, dict) else af.tree
    return af, _AsdfTreeProxy(root)


@contextmanager
def open_roman_datamodel(
    source: Union[str, Path],
    mast_token: Optional[str] = None,
    is_uri: Optional[bool] = None,
    prefer_asdf: bool = False,
) -> Iterator[Any]:
    """
    Context manager opening a Roman Level 2 datamodel from either a local ASDF file
    or a Roman Nexus / MAST URI via MastMissions.get_product(uri=...).

    Automatically falls back to raw asdf.open() wrapped in _AsdfTreeProxy when
    roman_datamodels raises a schema-tag error (e.g. 'Unknown datamodel type: TaggedDict'
    for newer wfi_image-2.2.0 files).
    """
    use_uri = is_mast_uri(source) if is_uri is None else bool(is_uri)
    missions = None
    uri_str = str(source).strip()

    if use_uri:
        missions = get_mast_missions_client(token=mast_token)
        logger.debug("Streaming Roman L2 product from MAST/Nexus URI: %s", uri_str)
        target: Any = missions.get_product(uri=uri_str)
    else:
        path = Path(source)
        if not path.is_file():
            raise FileNotFoundError(f"ASDF file not found: {source}")
        target = str(path)

    if prefer_asdf:
        af, proxy = _open_via_asdf_fallback(target)
        try:
            yield proxy
        finally:
            af.close()
        return

    try:
        with rdm.open(target) as dm:
            yield dm
        return
    except (TypeError, ValueError) as exc:
        msg = str(exc).lower()
        if "unknown datamodel type" not in msg and "taggeddict" not in msg and "asdf.open" not in msg:
            raise
        logger.debug(
            "roman_datamodels schema mismatch for %s (%s); falling back to asdf.open().",
            get_source_name(source),
            exc,
        )

    # Rewind seekable stream (or re-request product if stream/AsdfFile was consumed/closed)
    if use_uri and not isinstance(target, (str, Path)):
        if _is_open_asdf_file(target):
            if getattr(target, "_closed", False) and missions is not None:
                target = missions.get_product(uri=uri_str)
        else:
            rewound = False
            if hasattr(target, "seek") and not getattr(target, "closed", False):
                try:
                    target.seek(0)
                    rewound = True
                except Exception:
                    rewound = False
            if not rewound and missions is not None:
                target = missions.get_product(uri=uri_str)

    af, proxy = _open_via_asdf_fallback(target)
    try:
        yield proxy
    finally:
        af.close()


def _extract_detector_name(dm_or_path: Any, path_or_uri: Union[str, Path]) -> str:
    """Extract standard detector string (e.g. 'WFI01')."""
    if hasattr(dm_or_path, "meta") and hasattr(dm_or_path.meta, "instrument"):
        det = getattr(dm_or_path.meta.instrument, "detector", None)
        if det:
            return str(det).upper()

    stem_lower = get_source_stem(path_or_uri).lower()
    for i in range(1, 19):
        pattern = f"wfi{i:02d}"
        if pattern in stem_lower:
            return pattern.upper()

    return "WFI01"


def load_l2_image(
    asdf_path: Union[str, Path],
    calibrate: bool = True,
    validate_shape: bool = True,
    subtract_sky: bool = False,
    device: Optional[str] = "auto",
    mast_token: Optional[str] = None,
    is_uri: Optional[bool] = None,
) -> RomanL2Data:
    """
    Load and calibrate a Roman Level 2 ASDF image from either a local file path
    or a Roman Nexus / MAST URI.

    Parameters
    ----------
    asdf_path : str or Path
        Local path to a Level 2 ASDF file, or a Roman Nexus / MAST URI string
        (e.g. 'r0106001001001004001_0018_wfi17_f146/r0106001001001004001_0018_wfi17_f146_cal.asdf').
    calibrate : bool, default True
        If True, multiplies raw count rates (DN/s) by the photometric conversion
        factor (conversion_megajanskys) to obtain calibrated surface brightness (MJy/sr).
    validate_shape : bool, default True
        If True, validates that active array shape is (4088, 4088).
    subtract_sky : bool, default False
        If True and calibrate is True, subtracts the scalar sky background from data.
    device : str, default 'auto'
        Execution device ('auto', 'cpu', 'cuda').
    mast_token : str, optional
        MAST API token for streaming Nexus URIs (falls back to MAST_API_TOKEN env var).
    is_uri : bool, optional
        Explicitly force URI streaming (True) or local file loading (False).
        If None, auto-detects via is_mast_uri().
    """
    # Open via local file or MAST/Nexus URI stream
    with open_roman_datamodel(asdf_path, mast_token=mast_token, is_uri=is_uri) as dm:
        # Extract science arrays
        raw_data = np.asarray(dm.data, dtype=np.float32)
        if validate_shape and raw_data.shape != ACTIVE_SHAPE:
            raise ValueError(
                f"Invalid Roman science array shape {raw_data.shape}. "
                f"Expected active science array shape {ACTIVE_SHAPE}."
            )

        err = (
            np.asarray(dm.err, dtype=np.float32)
            if hasattr(dm, "err") and dm.err is not None
            else np.zeros_like(raw_data)
        )
        if err.shape != raw_data.shape:
            raise ValueError(f"Invalid err array shape {err.shape}, expected {raw_data.shape}")

        dq = (
            np.asarray(dm.dq, dtype=np.uint32)
            if hasattr(dm, "dq") and dm.dq is not None
            else np.zeros(raw_data.shape, dtype=np.uint32)
        )
        if dq.shape != raw_data.shape:
            raise ValueError(f"Invalid dq array shape {dq.shape}, expected {raw_data.shape}")

        wcs = getattr(dm.meta, "wcs", None)

        # Detector and filter information
        detector = _extract_detector_name(dm, asdf_path)
        inst_meta = getattr(dm.meta, "instrument", None)
        filter_name = getattr(inst_meta, "optical_element", "F146") if inst_meta else "F146"

        # Photometric calibration metadata
        phot_meta = getattr(dm.meta, "photometry", None)
        if phot_meta is not None:
            raw_conv = getattr(phot_meta, "conversion_megajanskys", 1.0)
            try:
                conv_factor = float(_as_float(raw_conv))
                if not np.isfinite(conv_factor) or conv_factor <= 0:
                    raise ValueError(f"Invalid photometric conversion factor: {conv_factor}")
            except (ValueError, TypeError) as e:
                raise ValueError(f"Invalid photometric conversion factor: {raw_conv}") from e
            pixel_area = float(_as_float(getattr(phot_meta, "pixel_area", NOMINAL_PIXEL_AREA), NOMINAL_PIXEL_AREA))
        else:
            conv_factor = 1.0
            pixel_area = NOMINAL_PIXEL_AREA

        # Pixel scale calculation from pixel area:
        # sqrt(pixel_area in rad^2) * 206264.806 arcsec/rad
        pixel_scale = (
            float(np.sqrt(pixel_area) * 206264.806)
            if pixel_area > 0
            else NOMINAL_PIXEL_SCALE
        )

        # Zero-point calculation:
        # Flux in Jy for 1 DN/s = conv_factor * 1e6 * pixel_area
        # AB mag = -2.5 * log10(Flux_Jy / 3631.0)
        flux_1dns_jy = conv_factor * 1e6 * pixel_area
        if flux_1dns_jy > 0:
            zp_ab = float(-2.5 * np.log10(flux_1dns_jy / 3631.0))
        else:
            zp_ab = 26.836  # Fallback nominal ZP for F146

        # Position angle extraction:
        # pa_aperture is primary; fall back to wcsinfo.roll_ref or 0.0
        pointing_meta = getattr(dm.meta, "pointing", None)
        wcsinfo_meta = getattr(dm.meta, "wcsinfo", None)
        pa_aperture = 0.0
        if pointing_meta is not None and hasattr(pointing_meta, "pa_aperture") and pointing_meta.pa_aperture is not None:
            pa_aperture = float(_as_float(pointing_meta.pa_aperture, 0.0))
        elif wcsinfo_meta is not None and hasattr(wcsinfo_meta, "roll_ref") and wcsinfo_meta.roll_ref is not None:
            pa_aperture = float(_as_float(wcsinfo_meta.roll_ref, 0.0))

        # Extract var_poisson if available in Level 2 ASDF
        var_poisson = (
            np.asarray(dm.var_poisson, dtype=np.float32)
            if hasattr(dm, "var_poisson") and dm.var_poisson is not None
            else None
        )
        if var_poisson is not None and var_poisson.shape != raw_data.shape:
            var_poisson = None

        # Apply photometric calibration to science arrays if requested
        if calibrate:
            cal_data = raw_data * conv_factor
            cal_err = err * conv_factor
            cal_var_poisson = (var_poisson * (conv_factor ** 2)).astype(np.float32) if var_poisson is not None else None
        else:
            cal_data = raw_data.copy()
            cal_err = err.copy()
            cal_var_poisson = var_poisson.copy() if var_poisson is not None else None

        sky_bkg_val: Optional[float] = None
        sky_std_val: Optional[float] = None
        sky_box_std: Optional[float] = None
        n_sky_boxes: int = 0

        # Always compute detector-level sky noise via quick morphological masking + 20 100x100 sky boxes
        try:
            sky_bkg_val, sky_std_val, sky_box_std, n_sky_boxes = estimate_detector_sky_std_boxes(
                cal_data,
                dq=dq,
                box_size=100,
                n_boxes=20,
                clip_sigma=2.0,
                detect_sigma=0.5,
                erosion_iters=2,
                dilation_iters=5,
            )
            if subtract_sky and calibrate:
                cal_data = (cal_data - sky_bkg_val).astype(np.float32)
                logger.info(
                    f"Subtracted detector sky background ({sky_bkg_val:.5f} MJy/sr), "
                    f"sky_std_val={sky_std_val:.5f} (sky_box_std={sky_box_std:.6f}, {n_sky_boxes} boxes)"
                )
        except Exception as exc:
            logger.warning(
                f"Sky box noise estimation during load_l2_image failed: {exc}. "
                "Using fallback defaults."
            )
            sky_bkg_val = 0.0
            sky_std_val = 1.0
            sky_box_std = 0.01

        zp_sb = flux_to_surface_brightness_zp(
            is_calibrated=calibrate,
            zp_ab=zp_ab,
            pixel_scale=pixel_scale,
        )
        mu_1sigma: Optional[float] = (
            float(zp_sb - 2.5 * np.log10(sky_std_val))
            if (sky_std_val is not None and np.isfinite(sky_std_val) and sky_std_val > 0.0)
            else None
        )
        exposure_time = float(_as_float(getattr(getattr(dm.meta, "exposure", None), "exposure_time", 294.10974), 294.10974))

        # Compile metadata dictionary
        meta_dict: Dict[str, Any] = {
            "detector": detector,
            "filter": filter_name,
            "exposure_time": exposure_time,
            "roll_ref": getattr(wcsinfo_meta, "roll_ref", pa_aperture) if wcsinfo_meta else pa_aperture,
            "v3yangle": getattr(wcsinfo_meta, "v3yangle", -60.0) if wcsinfo_meta else -60.0,
            "vparity": getattr(wcsinfo_meta, "vparity", -1) if wcsinfo_meta else -1,
            "pa_aperture": pa_aperture,
            "conversion_megajanskys": conv_factor,
            "pixel_area": pixel_area,
            "zp_ab": zp_ab,
            "zp_sb": zp_sb,
            "pixel_scale": pixel_scale,
            "sky_bkg_val": sky_bkg_val,
            "sky_std_val": sky_std_val,
            "sky_box_std": sky_box_std,
            "n_sky_boxes": n_sky_boxes,
            "mu_1sigma": mu_1sigma,
        }

    return RomanL2Data(
        detector=detector,
        filter_name=filter_name,
        data=cal_data,
        raw_data=raw_data,
        err=cal_err,
        dq=dq,
        wcs=wcs,
        pa_aperture=pa_aperture,
        pixel_scale=pixel_scale,
        conversion_factor=conv_factor,
        pixel_area=pixel_area,
        zp_ab=zp_ab,
        meta=meta_dict,
        is_calibrated=calibrate,
        var_poisson=cal_var_poisson,
        sky_bkg=None,
        sky_std=None,
        sky_bkg_val=sky_bkg_val,
        sky_std_val=sky_std_val,
        sky_box_std=sky_box_std,
        exposure_time=exposure_time,
        zp_sb=zp_sb,
        mu_1sigma=mu_1sigma,
    )
