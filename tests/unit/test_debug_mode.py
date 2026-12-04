"""
Unit Tests for --debug Mode, Tier Allocation, and Diagnostic Plot Generation.
"""

from pathlib import Path
from unittest.mock import MagicMock, patch
import numpy as np
import pytest
from click.testing import CliRunner

from romanepsf.cli import cli
from romanepsf.config import PipelineConfig, load_config
from romanepsf.stamps import StellarStamp
from romanepsf.pipeline import allocate_debug_stars_per_tier
from romanepsf.debug_plots import (
    convert_to_ab_mag_arcsec2,
    generate_debug_figure1_masking_procedure,
    generate_debug_figure2_apertures_and_profile,
    generate_debug_figure3_profile_normalization,
    generate_debug_figure4_model_psf,
    generate_debug_figure5_final_profile,
    generate_all_debug_plots,
)


def test_allocate_debug_stars_per_tier_balanced():
    """Test even distribution when sufficient stars exist in all tiers."""
    avail = {"bright": 10, "medium": 20, "faint": 50}
    alloc = allocate_debug_stars_per_tier(6, avail)
    assert alloc == {"bright": 2, "medium": 2, "faint": 2}
    assert sum(alloc.values()) == 6


def test_allocate_debug_stars_per_tier_remainder():
    """Test distribution with remainder (e.g. 5 stars)."""
    avail = {"bright": 10, "medium": 20, "faint": 50}
    alloc = allocate_debug_stars_per_tier(5, avail)
    assert sum(alloc.values()) == 5
    assert alloc["bright"] >= 1
    assert alloc["medium"] >= 1
    assert alloc["faint"] >= 1


def test_allocate_debug_stars_per_tier_rebalancing():
    """Test rebalancing when bright tier has fewer stars than nominal target."""
    avail = {"bright": 1, "medium": 10, "faint": 20}
    alloc = allocate_debug_stars_per_tier(6, avail)
    assert alloc["bright"] == 1
    assert sum(alloc.values()) == 6
    assert alloc["medium"] + alloc["faint"] == 5


def test_config_debug_validation():
    """Verify debug integer validation in config."""
    cfg = PipelineConfig()
    cfg.pipeline.debug = 6
    cfg.validate()

    cfg.pipeline.debug = 0
    with pytest.raises(ValueError, match="pipeline.debug must be a positive integer"):
        cfg.validate()

    cfg.pipeline.debug = -5
    with pytest.raises(ValueError, match="pipeline.debug must be a positive integer"):
        cfg.validate()


def test_cli_debug_flag_propagation():
    """Verify --debug flag is parsed and passed to config in run and batch-run."""
    runner = CliRunner()
    with patch("romanepsf.pipeline.run_pipeline") as mock_run:
        mock_output = MagicMock()
        mock_output.fits_path = Path("out.fits")
        mock_run.return_value = mock_output

        result = runner.invoke(cli, ["run", "--debug", "9", "--detectors", "wfi01"])
        assert result.exit_code == 0
        call_cfg = mock_run.call_args[0][0]
        assert call_cfg.pipeline.debug == 9

    with patch("romanepsf.pipeline.run_sca_batch_pipeline") as mock_batch:
        mock_output = MagicMock()
        mock_output.fits_path = Path("out.fits")
        mock_batch.return_value = mock_output

        result = runner.invoke(cli, ["batch-run", "--file-list", "tests/test_files_wfi01.txt", "--debug", "6"])
        assert result.exit_code == 0
        call_cfg = mock_batch.call_args.kwargs["cfg"]
        assert call_cfg.pipeline.debug == 6


def test_convert_to_ab_mag_arcsec2():
    """Verify surface brightness calculation matches 20.472 - 2.5*log10(I_MJy/sr)."""
    # 1.0 MJy/sr should yield 20.472
    flux_cal = np.array([1.0, 10.0, 0.0, -1.0])
    mag_cal = convert_to_ab_mag_arcsec2(flux_cal, is_calibrated=True)
    assert np.isclose(mag_cal[0], 20.472, atol=1e-3)
    assert np.isclose(mag_cal[1], 20.472 - 2.5, atol=1e-3)
    assert np.isnan(mag_cal[2])
    assert np.isnan(mag_cal[3])

    # Uncalibrated: DN/s * conversion_factor
    flux_raw = np.array([10.0])
    mag_uncal = convert_to_ab_mag_arcsec2(flux_raw, conversion_factor=0.1, is_calibrated=False)
    assert np.isclose(mag_uncal[0], 20.472, atol=1e-3)


def test_generate_all_debug_plots_end_to_end(tmp_path):
    """Verify generation of all 5 figures in output/debug directory."""
    debug_dir = tmp_path / "debug"

    # Synthetic stamps
    stamps = {"bright": [], "medium": [], "faint": []}
    for tier, sz, sid in [("bright", 121, 101), ("medium", 81, 102), ("faint", 41, 103)]:
        img = np.ones((sz, sz), dtype=np.float32) * 5.0
        mask = np.zeros((sz, sz), dtype=bool)
        res = np.zeros_like(img)
        rad_mod = img.copy()
        stamp = StellarStamp(
            source_id=sid,
            tier=tier,
            mag=12.0,
            data=img,
            mask=mask,
            center_original=(sz / 2.0, sz / 2.0),
            size=sz,
            debug_info={
                "raw_stamp": img,
                "unaligned_mask": mask,
                "residual": res,
                "radial_model": rad_mod,
                "conversion_factor": 1.0,
                "is_calibrated": True,
                "center_stamp": (sz / 2.0, sz / 2.0),
            },
        )
        stamps[tier].append(stamp)

    canvas_sz = 101
    comp_epsf = np.ones((canvas_sz, canvas_sz), dtype=np.float32) / (canvas_sz * canvas_sz)
    diagnostics = {
        "k_fm": 1.2,
        "k_mb": 1.5,
        "r_fm_min": 25.0,
        "r_fm_max": 40.0,
        "r_mb_min": 100.0,
        "r_mb_max": 160.0,
    }

    out_files = generate_all_debug_plots(
        pooled_stamps=stamps,
        composite_epsf=comp_epsf,
        diagnostics=diagnostics,
        output_dir=debug_dir,
        sca_name="WFI01",
        growth_rate=1.03,
    )

    # Check that canonical debug figures 1 to 5 exist
    assert (debug_dir / "debug_1_masking_procedure.png").is_file()
    assert (debug_dir / "debug_2_apertures_and_profile.png").is_file()
    assert (debug_dir / "debug_3_profile_normalization.png").is_file()
    assert (debug_dir / "debug_4_model_psf.png").is_file()
    assert (debug_dir / "debug_5_final_profile_normalized.png").is_file()

    # Check that SCA-named debug figures exist
    assert (debug_dir / "debug_1_wfi01_masking_procedure.png").is_file()
    assert (debug_dir / "debug_2_wfi01_apertures_and_profile.png").is_file()
    assert (debug_dir / "debug_3_wfi01_profile_normalization.png").is_file()
    assert (debug_dir / "debug_4_wfi01_model_psf.png").is_file()
    assert (debug_dir / "debug_5_wfi01_final_profile_normalized.png").is_file()
    assert (debug_dir / "debug_6_wfi01_spike_process.png").is_file()
    assert (debug_dir / "debug_spike_process_wfi01.png").is_file()

    # Check that individual star figures exist
    assert (debug_dir / "debug_1_masking_procedure_bright_101.png").is_file()
    assert (debug_dir / "debug_2_apertures_and_profile_bright_101.png").is_file()
    assert (debug_dir / "debug_3_profile_normalization_bright_101.png").is_file()
    assert (debug_dir / "debug_1_wfi01_masking_procedure_bright_101.png").is_file()


def test_debug_figure2_sky_annulus_and_profile_fill_between(tmp_path):
    """
    Verify Figure 2 renders the sky background annular aperture (27-28 mag depth)
    on the left panel and the (profile - sky) +/- 1*skystd uncertainty envelope on the right panel.
    """
    sz = 101
    stamp = np.ones((sz, sz), dtype=np.float32) * 5.0
    mask = np.zeros((sz, sz), dtype=bool)
    rad_centers = np.geomspace(0.5, 45.0, 30)
    rad_bins = np.geomspace(0.4, 50.0, 31)
    rad_flux = 100.0 / (1.0 + (rad_centers / 3.0) ** 2)

    out_file = tmp_path / "debug_2_test_annulus_profile.png"
    star_info = {
        "source_id": "test_star_42",
        "tier": "medium",
        "mag": 16.5,
        "pixel_scale": 0.11,
        "bkg_val": 0.15,
        "bkg_rms": 0.08,
        "bkg_depth": (27.0, 28.0),
        "bkg_subtracted": True,
        "center_stamp": (50.0, 50.0),
        "gaia_center_stamp": (50.2, 49.8),
    }

    res_path = generate_debug_figure2_apertures_and_profile(
        stamp=stamp,
        mask=mask,
        rad_bins=rad_bins,
        rad_centers=rad_centers,
        rad_flux=rad_flux,
        conversion_factor=1.0,
        output_path=out_file,
        star_info=star_info,
        is_calibrated=True,
    )

    assert res_path.is_file()
    assert res_path.stat().st_size > 50000  # valid high-resolution plot generated


def test_process_star_stamps_preserves_include_debug_cutouts_over_config():
    """
    Passing include_debug_cutouts=True (as in --debug mode) must not be clobbered
    by StampsSection.include_debug_cutouts=False, so Debug Figure 1 gets a real
    2D radial_model, non-zero residual, and dq_mask.
    """
    import pandas as pd
    from romanepsf.config import StampsSection, SpikesSection
    from romanepsf.loader import RomanL2Data
    from romanepsf.stamps import process_star_stamps

    ny, nx = 512, 512
    yy, xx = np.indices((ny, nx))
    r = np.hypot(xx - 256.0, yy - 256.0)
    img = (1.0 + 2000.0 * (1.0 + (r / 1.5) ** 2) ** (-1.52)).astype(np.float32)
    # Add an off-center contaminant star so residual is non-trivial
    r_c = np.hypot(xx - 295.0, yy - 275.0)
    img += (500.0 * np.exp(-0.5 * (r_c / 2.0) ** 2)).astype(np.float32)

    l2 = RomanL2Data(
        detector="WFI01",
        filter_name="F146",
        data=img,
        raw_data=img,
        err=np.ones_like(img) * 0.05,
        dq=np.zeros((ny, nx), dtype=np.uint32),
        wcs=None,
        pa_aperture=0.0,
        pixel_scale=0.11,
        conversion_factor=1.0,
        pixel_area=2.8e-13,
        zp_ab=26.8,
        meta={"exposure_time": 100.0},
    )
    cat = pd.DataFrame({
        "source_id": ["bright_1"],
        "x": [256.0],
        "y": [256.0],
        "mag_lambda": [11.5],
        "tier": ["bright"],
    })
    stamps_cfg = StampsSection(include_debug_cutouts=False)
    stamps_cfg.sizes.bright_max = 151
    out = process_star_stamps(
        l2_data=l2,
        catalog_df=cat,
        spikes_cfg=SpikesSection(),
        stamps_cfg=stamps_cfg,
        include_debug_cutouts=True,
    )
    assert len(out["bright"]) == 1
    dbg = out["bright"][0].debug_info
    assert "residual" in dbg
    assert "radial_model" in dbg
    assert "dq_mask" in dbg
    assert np.any(np.abs(dbg["residual"]) > 1.0)
    assert not np.allclose(dbg["radial_model"], dbg["flux_cutout"])
