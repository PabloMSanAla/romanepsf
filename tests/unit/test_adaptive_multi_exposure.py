"""
Unit and Integration Tests for Adaptive Multi-Exposure ePSF Classification,
Sky-Box Noise Estimation, Inverse-Variance Stacking, and Adaptive Assembly.
"""

from pathlib import Path
import numpy as np
import pandas as pd
import pytest

from romanepsf.config import Config, load_config, AssemblySection
from romanepsf.loader import (
    RomanL2Data,
    DQ_FLAGS,
    MJYSR_SB_ZP_AB,
    flux_to_surface_brightness_zp,
    estimate_detector_sky_std_boxes,
    load_l2_image,
)
from romanepsf.catalog import (
    measure_core_saturation_radii,
    compute_expected_blend_snr,
    assign_stellar_tiers_adaptive,
)
from romanepsf.stamps import (
    StellarStamp,
    measure_stamp_blend_snr,
    get_adaptive_stamp_size,
)
from romanepsf.assembly import (
    normalize_stamps_within_tier,
    stack_tier_stamps_torch,
    compute_tier_effective_mag,
    resolve_adaptive_cross_tier_radii,
    assemble_composite_extended_psf,
)


def _make_moffat_stamp(size: int, peak: float, alpha_px: float = 2.5, beta: float = 1.52) -> np.ndarray:
    """Create a clean 2D circular Moffat PSF stamp."""
    yy, xx = np.indices((size, size))
    c = (size - 1) / 2.0
    r2 = (xx - c) ** 2 + (yy - c) ** 2
    return (peak * (1.0 + r2 / (alpha_px ** 2)) ** (-beta)).astype(np.float32)


def _make_mock_l2(
    shape=(512, 512),
    sky_level=0.5,
    sky_rms=0.01,
    exposure_time=300.0,
    seed=42,
    dq=None,
) -> RomanL2Data:
    rng = np.random.default_rng(seed)
    data = (sky_level + rng.normal(0.0, sky_rms, size=shape)).astype(np.float32)
    err = np.full(shape, sky_rms, dtype=np.float32)
    dq_arr = np.zeros(shape, dtype=np.uint32) if dq is None else dq.copy()
    zp_sb = MJYSR_SB_ZP_AB
    mu_1sig = float(zp_sb - 2.5 * np.log10(sky_rms))
    return RomanL2Data(
        detector="WFI01",
        filter_name="F146",
        data=data,
        raw_data=data.copy(),
        err=err,
        dq=dq_arr,
        wcs=None,
        pa_aperture=0.0,
        pixel_scale=0.11,
        conversion_factor=0.24,
        pixel_area=2.800978e-13,
        zp_ab=26.836,
        meta={"exposure_time": exposure_time},
        is_calibrated=True,
        sky_bkg_val=sky_level,
        sky_std_val=sky_rms,
        sky_box_std=sky_rms / 100.0,
        exposure_time=exposure_time,
        zp_sb=zp_sb,
        mu_1sigma=mu_1sig,
    )


class TestSurfaceBrightnessAndSkyBoxes:
    def test_flux_to_sb_zp_calibrated_and_raw(self):
        zp_cal = flux_to_surface_brightness_zp(is_calibrated=True)
        assert abs(zp_cal - 20.4722) < 1e-3

        zp_raw = flux_to_surface_brightness_zp(is_calibrated=False, zp_ab=26.836, pixel_scale=0.11)
        expected_raw = 26.836 + 2.5 * np.log10(0.11 ** 2)
        assert abs(zp_raw - expected_raw) < 1e-6

    def test_estimate_detector_sky_std_boxes_recovers_noise_with_sources(self):
        rng = np.random.default_rng(123)
        ny, nx = 1000, 1000
        true_bkg = 0.40
        true_rms = 0.015
        img = (true_bkg + rng.normal(0.0, true_rms, size=(ny, nx))).astype(np.float32)
        dq = np.zeros((ny, nx), dtype=np.uint32)

        # Inject 25 bright stars and a few bad DQ columns
        for sy, sx in rng.integers(50, 950, size=(25, 2)):
            yy, xx = np.ogrid[-20:21, -20:21]
            r2 = xx ** 2 + yy ** 2
            img[sy - 20 : sy + 21, sx - 20 : sx + 21] += 50.0 * (1.0 + r2 / 4.0) ** (-1.5)
        dq[:, 10:15] = DQ_FLAGS["DO_NOT_USE"]

        sky_bkg, sky_std, sky_box_std, n_boxes = estimate_detector_sky_std_boxes(
            img, dq=dq, box_size=100, n_boxes=20
        )
        assert n_boxes == 20
        assert abs(sky_bkg - true_bkg) < 0.005
        # Clipped per-pixel std inside boxes matches true Gaussian RMS within ~15%
        assert 0.70 * true_rms < sky_std < 1.30 * true_rms
        # For uncorrelated white noise, 100x100 box-mean std ~ true_rms / 100
        assert 0.0 < sky_box_std < true_rms / 20.0


class TestAdaptivePerExposureClassification:
    def test_measure_core_saturation_ignores_distant_hot_pixel(self):
        dq = np.zeros((200, 200), dtype=np.uint32)
        # Star 0 at (50, 50): unsaturated core, but hot/saturated pixel 15 px away
        dq[50, 65] = DQ_FLAGS["SATURATED"]
        # Star 1 at (120, 120): central 5x5 saturated core (radius ~ 2.83 px)
        dq[118:123, 118:123] = DQ_FLAGS["SATURATED"]

        l2 = _make_mock_l2(shape=(200, 200), dq=dq)
        df = pd.DataFrame({"x": [50.0, 120.0], "y": [50.0, 120.0], "mag_lambda": [16.0, 11.0]})

        r_sat = measure_core_saturation_radii(l2, df, search_radius_px=30, core_radius_px=3.0)
        assert r_sat[0] == 0.0
        assert 2.5 <= r_sat[1] <= 3.2

    def test_dynamic_tier_shifting_between_short_and_deep_exposures(self):
        """
        Verify that the same stellar population shifts tiers dynamically between a
        short (noisy, bright saturation) exposure and a deep (low noise, faint saturation) exposure.
        """
        # Catalog spanning mag 9 to 21
        mags = [9.5, 11.5, 13.5, 14.5, 16.5, 18.5, 20.5]
        xs = [80.0, 150.0, 220.0, 290.0, 360.0, 430.0, 100.0]
        ys = [100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 300.0]
        df = pd.DataFrame({"x": xs, "y": ys, "mag_lambda": mags})

        # Short exposure: t=20s, high sky_rms=0.06 (mu_1sig ~ 23.5), saturates only at m <= 13.5
        dq_short = np.zeros((512, 512), dtype=np.uint32)
        for m, x, y in zip(mags, xs, ys):
            if m <= 13.5:
                r = 6 if m < 10.5 else 2
                ix, iy = int(x), int(y)
                dq_short[iy - r : iy + r + 1, ix - r : ix + r + 1] = DQ_FLAGS["SATURATED"]
        l2_short = _make_mock_l2(sky_rms=0.06, exposure_time=20.0, dq=dq_short)

        # Deep exposure: t=300s, low sky_rms=0.01 (mu_1sig ~ 25.47), saturates at m <= 15.5
        dq_deep = np.zeros((512, 512), dtype=np.uint32)
        for m, x, y in zip(mags, xs, ys):
            if m <= 15.5:
                r = 12 if m < 10.5 else 4
                ix, iy = int(x), int(y)
                dq_deep[iy - r : iy + r + 1, ix - r : ix + r + 1] = DQ_FLAGS["SATURATED"]
        l2_deep = _make_mock_l2(sky_rms=0.01, exposure_time=300.0, dq=dq_deep)

        tiered_short, info_short = assign_stellar_tiers_adaptive(
            df, l2_short, norm_depth=(20.0, 22.0), blend_depth=(24.0, 25.0), min_snr=5.0
        )
        tiered_deep, info_deep = assign_stellar_tiers_adaptive(
            df, l2_deep, norm_depth=(20.0, 22.0), blend_depth=(24.0, 25.0), min_snr=5.0
        )

        # m = 14.5 (index 3): unsaturated in short -> 'faint'; saturated in deep -> 'medium'
        assert tiered_short.loc[3, "tier"] == "faint"
        assert tiered_deep.loc[3, "tier"] == "medium"

        # m = 20.5 (index 6): too noisy in short -> 'reject'; high SNR in deep -> 'faint'
        assert tiered_short.loc[6, "tier"] == "reject"
        assert tiered_deep.loc[6, "tier"] == "faint"

        # m = 9.5 (index 0): bright tier in both (deep has m_bright_limit ~ 12.0, short ~ 10.0)
        assert tiered_short.loc[0, "tier"] == "bright"
        assert tiered_deep.loc[0, "tier"] == "bright"

        # Tier step delta_mu = 24.0 - 20.0 = 4.0 mag
        assert info_deep["delta_mu"] == pytest.approx(4.0)
        assert info_short["m_sat_est"] < info_deep["m_sat_est"]


class TestInverseVarianceStackingAndAdaptiveAssembly:
    def test_inverse_variance_stack_beats_unweighted_median_on_mixed_noise(self):
        rng = np.random.default_rng(7)
        true_psf = _make_moffat_stamp(61, peak=100.0)

        stamps = []
        # 3 deep/clean stamps (low noise) + 6 noisy short-exposure stamps (10x higher noise)
        for i in range(3):
            rms = 0.05
            data = true_psf + rng.normal(0.0, rms, size=true_psf.shape).astype(np.float32)
            stamps.append(StellarStamp(
                source_id=f"deep_{i}", tier="faint", mag=16.0,
                data=data, mask=np.zeros_like(data, dtype=bool),
                center_original=(30.0, 30.0), size=61, norm_factor=1.0, bkg_rms=rms,
            ))
        for i in range(6):
            rms = 0.50
            data = true_psf + rng.normal(0.0, rms, size=true_psf.shape).astype(np.float32)
            stamps.append(StellarStamp(
                source_id=f"short_{i}", tier="faint", mag=16.0,
                data=data, mask=np.zeros_like(data, dtype=bool),
                center_original=(30.0, 30.0), size=61, norm_factor=1.0, bkg_rms=rms,
            ))

        stk_ivw, cov_ivw, var_ivw = stack_tier_stamps_torch(
            stamps, device="cpu", sigma_clip=3.0, weighting="inverse_variance", return_variance=True
        )
        stk_med, _ = stack_tier_stamps_torch(
            stamps, device="cpu", sigma_clip=3.0, weighting="unweighted"
        )

        # Compare MSE in outer wing pixels (r > 10 px) where sky noise dominates
        yy, xx = np.indices((61, 61))
        wing = np.hypot(xx - 30.0, yy - 30.0) > 10.0
        mse_ivw = float(np.mean((stk_ivw[wing] - true_psf[wing]) ** 2))
        mse_med = float(np.mean((stk_med[wing] - true_psf[wing]) ** 2))

        assert mse_ivw < 0.25 * mse_med
        assert np.all(np.isfinite(var_ivw[cov_ivw > 0]))
        assert np.median(var_ivw[wing]) < 0.05 ** 2

    def test_adaptive_cross_tier_radii_respects_snr_and_outer_saturation(self):
        # Inner tier hits SNR floor at 14 px, outer tier is saturated out to 9 px
        r_min, r_max, b_start, b_end = resolve_adaptive_cross_tier_radii(
            m_eff_in=17.0,
            r_snr_in=14.0,
            max_r_in=40.0,
            r_safe_out=9.0,
            norm_depth=(20.0, 22.0),
            blend_depth=(24.0, 25.0),
            pixel_scale=0.11,
        )
        assert r_min >= 9.0
        assert r_max <= 14.0
        assert r_min < r_max
        assert b_start >= 9.0
        assert b_end <= 14.0
        assert b_start < b_end

    def test_adaptive_stamp_size_grows_for_bright_faint_tier_star(self):
        # An m=13 star entering Faint in a short exposure must not be clipped to 51x51
        sz_m13 = get_adaptive_stamp_size(13.0, "faint", faint_size=51, medium_size=821, adaptive_all_tiers=True)
        sz_m19 = get_adaptive_stamp_size(19.0, "faint", faint_size=51, medium_size=821, adaptive_all_tiers=True)
        assert sz_m13 > 250
        assert sz_m13 > sz_m19
        assert sz_m13 % 2 == 1 and sz_m19 % 2 == 1

    def test_assemble_composite_extended_psf_adaptive_3tier(self):
        rng = np.random.default_rng(99)
        f_base = _make_moffat_stamp(81, peak=10.0)
        m_base = _make_moffat_stamp(161, peak=200.0)
        b_base = _make_moffat_stamp(301, peak=4000.0)

        # Mask saturated cores on medium (r <= 4) and bright (r <= 12)
        def _core_mask(sz, r_sat):
            yy, xx = np.indices((sz, sz))
            c = (sz - 1) / 2.0
            return np.hypot(xx - c, yy - c) <= r_sat

        stamps_f = [
            StellarStamp(
                source_id=f"f{i}", tier="faint", mag=17.5,
                data=f_base + rng.normal(0.0, 0.002, size=f_base.shape).astype(np.float32),
                mask=np.zeros_like(f_base, dtype=bool),
                center_original=(40.0, 40.0), size=81, bkg_rms=0.002, snr_blend=25.0,
            )
            for i in range(4)
        ]
        stamps_m = [
            StellarStamp(
                source_id=f"m{i}", tier="medium", mag=13.5,
                data=m_base + rng.normal(0.0, 0.005, size=m_base.shape).astype(np.float32),
                mask=_core_mask(161, 4.0),
                center_original=(80.0, 80.0), size=161, bkg_rms=0.005, r_sat_px=4.0, snr_blend=80.0,
            )
            for i in range(4)
        ]
        stamps_b = [
            StellarStamp(
                source_id=f"b{i}", tier="bright", mag=9.5,
                data=b_base + rng.normal(0.0, 0.01, size=b_base.shape).astype(np.float32),
                mask=_core_mask(301, 12.0),
                center_original=(150.0, 150.0), size=301, bkg_rms=0.01, r_sat_px=12.0, snr_blend=200.0,
            )
            for i in range(3)
        ]

        asm_cfg = AssemblySection(
            canvas_size=301,
            norm_depth=(20.0, 22.0),
            blend_depth=(24.0, 25.0),
            min_snr=5.0,
            weighting="inverse_variance",
            adaptive_radii=True,
        )
        epsf, diag = assemble_composite_extended_psf(
            {"faint": stamps_f, "medium": stamps_m, "bright": stamps_b},
            output_size=301,
            cfg=asm_cfg,
            device="cpu",
        )
        assert epsf.shape == (301, 301)
        assert abs(float(np.sum(epsf)) - 1.0) < 1e-5
        assert diag["adaptive_radii"] is True
        assert diag["weighting"] == "inverse_variance"
        assert diag["k_fm"] is not None and diag["k_fm"] > 0.0
        assert diag["k_mb"] is not None and diag["k_mb"] > 0.0
        # Cross-tier scale factors should match 10/200 = 0.05 and 10/4000 = 0.0025 closely
        assert abs(diag["k_fm"] - 0.05) / 0.05 < 0.05
        assert abs(diag["k_mb"] - 0.0025) / 0.0025 < 0.05


class TestRealCommissioningAsdfComparison:
    PID1020_WFI01 = Path("/Users/pmsanch1/storage/ROMAN/simulated_comissioning/PID1020/r0102001002001005001_0004_wfi01_f158_cal.asdf")
    PID1083_WFI01 = Path("/Users/pmsanch1/storage/ROMAN/simulated_comissioning/PID1083/detectors/r0108301001001001001_0001_wfi01_f146_cal.asdf")

    @pytest.mark.skipif(
        not (PID1020_WFI01.is_file() and PID1083_WFI01.is_file()),
        reason="Simulated commissioning ASDF datasets PID1020/PID1083 not mounted locally.",
    )
    def test_real_pid1020_vs_pid1083_sky_noise_and_adaptive_boundaries(self):
        l2_f158 = load_l2_image(self.PID1020_WFI01, calibrate=True)
        l2_f146 = load_l2_image(self.PID1083_WFI01, calibrate=True)

        assert l2_f158.sky_std_val is not None and l2_f158.sky_std_val > 0.0
        assert l2_f146.sky_std_val is not None and l2_f146.sky_std_val > 0.0
        assert l2_f158.sky_box_std is not None and l2_f158.sky_box_std > 0.0
        assert l2_f146.sky_box_std is not None and l2_f146.sky_box_std > 0.0
        assert l2_f158.meta["n_sky_boxes"] == 20
        assert l2_f146.meta["n_sky_boxes"] == 20

        # F146 wide filter is ~1 mag deeper in SB noise than F158
        assert l2_f146.mu_1sigma > l2_f158.mu_1sigma + 0.5
        assert l2_f158.sky_std_val > l2_f146.sky_std_val * 2.0

    def test_debug_figure0_sky_boxes_generation(self, tmp_path: Path):
        from romanepsf.debug_plots import generate_debug_figure0_sky_background_boxes

        l2 = _make_mock_l2(shape=(512, 512), sky_level=0.4, sky_rms=0.012, exposure_time=120.0)
        out_png = tmp_path / "debug_0_sky_boxes_mock.png"
        res = generate_debug_figure0_sky_background_boxes(l2, out_png, exposure_label="mock_120s")
        assert res.is_file()
        assert res.stat().st_size > 10_000


class TestMemoryAdaptiveStackingAndCropping:
    def test_science_stamp_size_crops_faint_and_medium_tighter_than_sky_annulus(self):
        from romanepsf.stamps import get_science_stamp_size

        # Faint m=18.5: wide sky at 31 mag is ~169 px, tight science crop at 1.5x r(25) is 51 px
        sky_f = get_adaptive_stamp_size(18.5, "faint", faint_size=51, medium_size=821, adaptive_all_tiers=True, bkg_outer_depth=31.0)
        sci_f = get_science_stamp_size(18.5, "faint", blend_depth=(24.0, 25.0), faint_size=51, medium_size=821)
        assert sci_f == 51
        assert sci_f < sky_f

        # Medium m=14.0: wide sky at 31 mag is ~787 px, tight science crop at 1.5x r(25) is ~179 px
        sky_m = get_adaptive_stamp_size(14.0, "medium", faint_size=51, medium_size=821, max_size=2451, adaptive_all_tiers=True, bkg_outer_depth=31.0)
        sci_m = get_science_stamp_size(14.0, "medium", blend_depth=(24.0, 25.0), faint_size=51, medium_size=821, max_size=2451)
        assert 151 <= sci_m <= 211
        assert sci_m < sky_m * 0.4

    def test_plan_stacking_strips_scales_to_16gb_vs_512gb_and_skips_small_stamps(self):
        from romanepsf.assembly import plan_stacking_strips

        # 500 uniform 801x801 stamps: ~10.3 GB peak cube
        bounds_uniform = [(0, 801, 0, 801)] * 500
        strips_512gb = plan_stacking_strips(bounds_uniform, max_sz=801, budget_bytes=400 * 1024 ** 3)
        strips_16gb = plan_stacking_strips(bounds_uniform, max_sz=801, budget_bytes=2 * 1024 ** 3)
        assert len(strips_512gb) == 1
        assert len(strips_16gb) >= 5
        for r0, r1, act, c0, c1 in strips_16gb:
            est_bytes = len(act) * (r1 - r0) * (c1 - c0) * 32
            assert est_bytes <= 2 * 1024 ** 3

        # Mixed sizes: 499 small 51x51 stamps + 1 large 251x251 stamp
        half_max = 125
        bounds_mixed = [(half_max - 25, half_max + 26, half_max - 25, half_max + 26)] * 499
        bounds_mixed.append((0, 251, 0, 251))
        strips_mixed = plan_stacking_strips(bounds_mixed, max_sz=251, budget_bytes=400 * 1024 ** 3)
        # Outer strips must only include the 1 large stamp (not all 500!)
        outer_counts = [len(act) for r0, r1, act, c0, c1 in strips_mixed if r1 <= 100 or r0 >= 151]
        assert outer_counts and all(c == 1 for c in outer_counts)

    def test_strip_stacking_matches_full_cube_bit_identically(self):
        rng = np.random.default_rng(2026)
        # Mix of 41x41 and 81x81 stamps with varying noise and outliers
        stamps = []
        for i in range(6):
            sz = 41 if i < 4 else 81
            base = _make_moffat_stamp(sz, peak=50.0)
            rms = 0.05 if i % 2 == 0 else 0.25
            noisy = base + rng.normal(0.0, rms, size=base.shape).astype(np.float32)
            if i == 1:
                noisy[20, 20] += 500.0  # Cosmic ray outlier
            stamps.append(StellarStamp(
                source_id=f"s{i}", tier="faint", mag=17.0,
                data=noisy, mask=np.zeros_like(noisy, dtype=bool),
                center_original=(sz // 2, sz // 2), size=sz, norm_factor=1.0, bkg_rms=rms,
            ))

        for mode in ("inverse_variance", "unweighted"):
            # Huge budget (minimal strips) vs tiny budget (many strips)
            stk_big, cov_big, var_big = stack_tier_stamps_torch(
                stamps, device="cpu", sigma_clip=3.0, weighting=mode,
                return_variance=True, max_memory_bytes=10 * 1024 ** 3,
            )
            stk_tiny, cov_tiny, var_tiny = stack_tier_stamps_torch(
                stamps, device="cpu", sigma_clip=3.0, weighting=mode,
                return_variance=True, max_memory_bytes=20 * 1024,  # Forces 16-row strips
            )
            assert np.allclose(stk_big, stk_tiny, atol=1e-6, equal_nan=True)
            assert np.array_equal(cov_big, cov_tiny)
            assert np.allclose(var_big, var_tiny, atol=1e-6, equal_nan=True)



class TestFaintCoreSaturationRejection:
    """Tests ensuring saturated, nonlinear, flat-topped, or dipping stars never pollute the Faint core."""

    def test_measure_core_saturation_flags_nonlinear_dnu_and_nan(self):
        ny, nx = 128, 128
        data = np.ones((ny, nx), dtype=np.float32)
        dq = np.zeros((ny, nx), dtype=np.uint32)

        # Star 0: clean unsaturated core
        # Star 1: NONLINEAR only (bit 16, no SATURATED bit 1)
        dq[30:33, 30:33] = DQ_FLAGS["NONLINEAR"]
        # Star 2: DO_NOT_USE only (bit 0)
        dq[60:63, 60:63] = DQ_FLAGS["DO_NOT_USE"]
        # Star 3: NaN core with DQ=0
        data[90, 90] = np.nan

        from types import SimpleNamespace
        l2 = SimpleNamespace(data=data, dq=dq)
        df = pd.DataFrame({
            "source_id": ["clean", "nonlinear", "dnu", "nan_core"],
            "x": [15.0, 31.0, 61.0, 90.0],
            "y": [15.0, 31.0, 61.0, 90.0],
        })
        r_sat = measure_core_saturation_radii(l2, df, core_radius_px=3.0)
        assert r_sat[0] == 0.0
        assert r_sat[1] > 0.0
        assert r_sat[2] > 0.0
        # Even a single bad/NaN center pixel (dist=0) must return r_sat >= 0.5 so it's never classified faint
        assert r_sat[3] >= 0.5

    def test_measure_stamp_core_sharpness_separates_psf_from_flattop(self):
        from romanepsf.stamps import measure_stamp_core_sharpness

        sz = 51
        half = (sz - 1) // 2
        yy, xx = np.indices((sz, sz))
        r = np.hypot(xx - half, yy - half)

        # Sharp Moffat point source
        psf = (1.0 + (r / 0.8) ** 2) ** (-1.52)
        m_sharp = measure_stamp_core_sharpness(psf.astype(np.float32))
        assert m_sharp["is_flat_or_dipping"] is False
        assert m_sharp["core_to_ring"] > 10.0
        assert m_sharp["core_to_wing"] > 50.0

        # Flat-topped / ramp-clipped star (saturated inside r < 4 px)
        flattop = np.minimum(psf * 200.0, 1.0)
        m_flat = measure_stamp_core_sharpness(flattop.astype(np.float32))
        assert m_flat["is_flat_or_dipping"] is True
        assert m_flat["core_to_ring"] <= 1.5

        # Dipping (donut) saturated core
        donut = psf.copy()
        donut[r < 2.0] *= 0.01
        m_donut = measure_stamp_core_sharpness(donut.astype(np.float32))
        assert m_donut["is_flat_or_dipping"] is True

    def test_bimodal_flattop_interlopers_rejected_from_faint_core_assembly(self):
        """
        Reproduce the bimodal Faint radial profile bug: 12 clean unsaturated Moffat
        stars mixed with 6 bright flat-topped/ramp-clipped interlopers that would
        otherwise hijack inverse-variance weights and drag the core down ~10x.
        """
        from romanepsf.assembly import filter_faint_core_outliers

        sz = 61
        half = (sz - 1) // 2
        yy, xx = np.indices((sz, sz))
        r = np.hypot(xx - half, yy - half)
        true_psf = (1.0 + (r / 0.8) ** 2) ** (-1.52)
        true_psf = true_psf / np.sum(true_psf)

        rng = np.random.default_rng(123)
        stamps_f = []

        # 12 clean unsaturated faint stars
        for i in range(12):
            flux = 500.0 * true_psf + rng.normal(0.0, 1e-4, size=(sz, sz))
            stamps_f.append(
                StellarStamp(
                    source_id=f"clean_{i}",
                    tier="faint",
                    mag=16.5,
                    data=flux.astype(np.float32),
                    mask=np.zeros((sz, sz), dtype=bool),
                    center_original=(100.0, 100.0),
                    size=sz,
                    bkg_rms=1e-4,
                    snr_blend=15.0,
                )
            )

        # 6 bright flat-topped / partially ramp-clipped interlopers (100x brighter wings,
        # capped core so normalized peak sits ~100x lower than true PSF — even with gentle 2x slope)
        for i in range(6):
            bright_wing = 50000.0 * true_psf
            # Clip at wing(r=3.5) with a mild 1.8x central hump so it even bypasses naive 1.5x test
            clip_level = float(bright_wing[half, half + 4])
            clipped = np.minimum(bright_wing, clip_level * (1.0 + 0.8 * np.exp(-0.5 * (r / 3.0) ** 2)))
            clipped += rng.normal(0.0, 1e-4, size=(sz, sz))
            stamps_f.append(
                StellarStamp(
                    source_id=f"sat_interloper_{i}",
                    tier="faint",
                    mag=12.0,
                    data=clipped.astype(np.float32),
                    mask=np.zeros((sz, sz), dtype=bool),
                    center_original=(200.0, 200.0),
                    size=sz,
                    bkg_rms=1e-4,
                    snr_blend=500.0,  # Huge SNR that would hijack ref_star + IVW weights!
                )
            )

        # Direct filter check
        kept, n_rej = filter_faint_core_outliers(stamps_f, normalized=False)
        assert n_rej == 6
        assert len(kept) == 12
        assert all(s.source_id.startswith("clean_") for s in kept)

        # End-to-end assembly check with inverse_variance weighting
        cfg = AssemblySection(
            canvas_size=61,
            weighting="inverse_variance",
            adaptive_radii=True,
            norm_depth=(20.0, 22.0),
            blend_depth=(24.0, 25.0),
            min_snr=5.0,
        )
        epsf, diag = assemble_composite_extended_psf(
            {"faint": stamps_f, "medium": [], "bright": []},
            output_size=61,
            cfg=cfg,
            device="cpu",
        )
        assert diag["faint_core_rejected"] == 6
        assert len(diag["faint_stamps_used"]) == 12
        # Central peak must match true unsaturated Moffat peak within 5% (not dragged down 10x!)
        assert abs(epsf[half, half] - true_psf[half, half]) / true_psf[half, half] < 0.05


def test_sky_boxes_stratified_with_two_box_border_margin():
    """
    Verify estimate_detector_sky_std_boxes excludes a 2-box (200 px) margin on all 4 edges
    and spreads all 20 boxes across all 4 quadrants even under a strong sky gradient.
    """
    rng = np.random.default_rng(7)
    ny, nx = 4088, 4088
    yy, xx = np.indices((ny, nx), dtype=np.float32)
    # Deliberate gradient making the top/right interior slightly brighter than bottom/left borders
    img = (1.0 + 0.015 * ((xx + yy) / float(nx + ny))) + rng.normal(0.0, 0.01, size=(ny, nx)).astype(np.float32)

    sky_bkg, sky_std, sky_box_std, n_used, details = estimate_detector_sky_std_boxes(
        img,
        box_size=100,
        n_boxes=20,
        edge_margin_boxes=2,
        return_details=True,
    )
    boxes = details["boxes"]
    assert n_used == 20
    assert len(boxes) == 20
    # sigma=2.0 clipped Gaussian std is ~0.77 * sigma_true (~0.0077)
    assert 0.006 < sky_std < 0.013

    # Every box must stay strictly >= 200 px (2 boxes) inside all 4 detector borders
    for b in boxes:
        assert b["x0"] >= 200
        assert b["y0"] >= 200
        assert b["x1"] <= nx - 200
        assert b["y1"] <= ny - 200

    # Boxes must populate all 4 detector quadrants evenly (5 per quadrant for 4x5 grid)
    q_counts = [0, 0, 0, 0]
    for b in boxes:
        cx = 0.5 * (b["x0"] + b["x1"])
        cy = 0.5 * (b["y0"] + b["y1"])
        qi = (0 if cx < nx / 2 else 1) + (0 if cy < ny / 2 else 2)
        q_counts[qi] += 1
    assert all(c >= 4 for c in q_counts), f"Expected even spatial spread, got quadrant counts {q_counts}"
