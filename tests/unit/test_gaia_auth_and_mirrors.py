"""
Unit tests for ESA Gaia Archive authentication, synchronous/clean-async TAP queries,
column normalization across mirrors, sticky failover, and CLI/config wiring.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest
from click.testing import CliRunner

from romanepsf.cli import cli
from romanepsf.config import Config, load_config
from romanepsf.gaia_spatial import (
    GAIA_QUERY_COLUMNS,
    GaiaSpatialManager,
    _build_cone_adql,
    _normalize_tap_dataframe,
    ensure_gaia_login,
    query_gaia_cone_tap,
    reset_gaia_auth_state,
    resolve_gaia_credentials,
)


@pytest.fixture(autouse=True)
def _clean_gaia_state(monkeypatch):
    """Reset process-local Gaia auth/TAP caches and clear env vars around each test."""
    reset_gaia_auth_state()
    monkeypatch.delenv("GAIA_USER", raising=False)
    monkeypatch.delenv("GAIA_PASSWORD", raising=False)
    monkeypatch.delenv("GAIA_CREDENTIALS_FILE", raising=False)
    yield
    reset_gaia_auth_state()


def _make_mock_job(df: pd.DataFrame, jobid: str = "job-12345"):
    job = MagicMock()
    job.jobid = jobid
    res = MagicMock()
    res.to_pandas.return_value = df
    job.get_results.return_value = res
    return job


def test_resolve_gaia_credentials_priority(tmp_path, monkeypatch):
    """Explicit arguments override env vars; credentials file path is expanded."""
    cred_file = tmp_path / "gaia_creds.txt"
    cred_file.write_text("myuser\nmypass\n")

    monkeypatch.setenv("GAIA_USER", "env_user")
    monkeypatch.setenv("GAIA_PASSWORD", "env_pass")
    monkeypatch.setenv("GAIA_CREDENTIALS_FILE", str(cred_file))

    user, pw, cpath = resolve_gaia_credentials()
    assert user == "env_user"
    assert pw == "env_pass"
    assert cpath == cred_file

    user2, pw2, cpath2 = resolve_gaia_credentials(gaia_user="arg_user", gaia_password="arg_pass")
    assert user2 == "arg_user"
    assert pw2 == "arg_pass"
    assert cpath2 == cred_file


def test_ensure_gaia_login_user_and_password_cached():
    """Gaia.login(user=..., password=...) is called once and ROW_LIMIT is set to -1."""
    mock_gaia = MagicMock()
    mock_gaia.ROW_LIMIT = 50

    assert ensure_gaia_login(gaia_user="astro_user", gaia_password="secret", gaia_client=mock_gaia) is True
    assert mock_gaia.ROW_LIMIT == -1
    mock_gaia.login.assert_called_once_with(user="astro_user", password="secret")

    # Second call with same credentials reuses cached auth session
    assert ensure_gaia_login(gaia_user="astro_user", gaia_password="secret", gaia_client=mock_gaia) is True
    assert mock_gaia.login.call_count == 1


def test_ensure_gaia_login_credentials_file(tmp_path):
    """Gaia.login(credentials_file=...) authenticates from a 2-line file."""
    cred_file = tmp_path / "gaia.creds"
    cred_file.write_text("astro_user\nsecret_pw\n")

    mock_gaia = MagicMock()
    assert ensure_gaia_login(gaia_credentials_file=cred_file, gaia_client=mock_gaia) is True
    mock_gaia.login.assert_called_once_with(credentials_file=str(cred_file))


def test_ensure_gaia_login_missing_credentials_file_raises(tmp_path):
    """Missing credentials file raises FileNotFoundError instead of silently falling back."""
    mock_gaia = MagicMock()
    with pytest.raises(FileNotFoundError, match="credentials file not found"):
        ensure_gaia_login(gaia_credentials_file=tmp_path / "does_not_exist.txt", gaia_client=mock_gaia)


def test_ensure_gaia_login_anonymous_sets_row_limit():
    """Anonymous mode still clears astroquery's default 50-row cap."""
    mock_gaia = MagicMock()
    mock_gaia.ROW_LIMIT = 50
    assert ensure_gaia_login(gaia_client=mock_gaia) is False
    assert mock_gaia.ROW_LIMIT == -1
    mock_gaia.login.assert_not_called()


def test_build_cone_adql_includes_explicit_top_for_sync():
    """Sync ADQL includes TOP so astroquery does not inject TOP 2000."""
    q_sync = _build_cone_adql("irsa", 10.0, -20.0, 0.35, mag_limit=20.0, include_top=True)
    assert "SELECT TOP 500000 " in q_sync
    assert "FROM gaia_dr3_source" in q_sync

    q_async = _build_cone_adql("esa", 10.0, -20.0, 0.35, mag_limit=20.0, include_top=False)
    assert "TOP " not in q_async
    assert "FROM gaiadr3.gaia_source" in q_async


def test_normalize_tap_dataframe_irsa_positional_and_vizier():
    """IRSA col_0..col_5 and VizieR Source/RA_ICRS/... columns normalize cleanly."""
    irsa_df = pd.DataFrame(
        [[123456, 230.1, -4.0, 16.5, 16.9, 15.9]],
        columns=["col_0", "col_1", "col_2", "col_3", "col_4", "col_5"],
    )
    norm_irsa = _normalize_tap_dataframe(irsa_df, "irsa")
    assert list(norm_irsa.columns) == list(GAIA_QUERY_COLUMNS)
    assert norm_irsa["ra"].iloc[0] == pytest.approx(230.1)

    vizier_df = pd.DataFrame(
        [[789012, 10.2, 20.3, 15.1, 15.4, 14.8]],
        columns=["Source", "RA_ICRS", "DE_ICRS", "Gmag", "BPmag", "RPmag"],
    )
    norm_vizier = _normalize_tap_dataframe(vizier_df, "vizier")
    assert list(norm_vizier.columns) == list(GAIA_QUERY_COLUMNS)
    assert norm_vizier["phot_g_mean_mag"].iloc[0] == pytest.approx(15.1)


def test_esa_sync_timeout_falls_back_to_async_and_removes_job():
    """When ESA sync times out, async fallback runs and immediately removes the server job."""
    sample_df = pd.DataFrame(
        {
            "source_id": [101],
            "ra": [150.0],
            "dec": [2.0],
            "phot_g_mean_mag": [15.0],
            "phot_bp_mean_mag": [15.2],
            "phot_rp_mean_mag": [14.7],
        }
    )
    mock_gaia = MagicMock()
    mock_gaia.launch_job.side_effect = RuntimeError("HTTP 504 synchronous query timeout")
    mock_gaia.launch_job_async.return_value = _make_mock_job(sample_df, jobid="esa-async-99")

    with patch("astroquery.gaia.Gaia", mock_gaia):
        df, mirror_used = query_gaia_cone_tap(
            ra_deg=150.0,
            dec_deg=2.0,
            radius_deg=0.35,
            mirror="esa",
            gaia_user="astro_user",
            gaia_password="secret",
            delay_seconds=0.0,
        )

    assert mirror_used == "esa"
    assert len(df) == 1
    mock_gaia.login.assert_called_once_with(user="astro_user", password="secret")
    mock_gaia.launch_job.assert_called_once()
    mock_gaia.launch_job_async.assert_called_once()
    mock_gaia.remove_jobs.assert_called_once_with(["esa-async-99"])


def test_auto_mode_sticky_failover_from_esa_429_to_irsa(tmp_path):
    """ESA HTTP 429 in mirror='auto' immediately fails over to IRSA and sticks for tile 2."""
    mgr = GaiaSpatialManager(cache_dir=tmp_path / "hpx", nside=128, gaia_tap_mirror="auto")
    tile_1 = mgr.ang2pix(150.0, 2.0)
    tile_2 = mgr.ang2pix(152.0, 2.0)
    assert tile_1 != tile_2

    # Compute exact centers for the two tiles so stars survive tile membership filtering
    lon1, lat1 = mgr._hpx.healpix_to_lonlat([tile_1])
    lon2, lat2 = mgr._hpx.healpix_to_lonlat([tile_2])

    irsa_df_1 = pd.DataFrame(
        [[1001, float(lon1.deg[0]), float(lat1.deg[0]), 16.0, 16.3, 15.6]],
        columns=["col_0", "col_1", "col_2", "col_3", "col_4", "col_5"],
    )
    irsa_df_2 = pd.DataFrame(
        [[1002, float(lon2.deg[0]), float(lat2.deg[0]), 17.0, 17.3, 16.6]],
        columns=["col_0", "col_1", "col_2", "col_3", "col_4", "col_5"],
    )

    mock_gaia = MagicMock()
    mock_gaia.launch_job.side_effect = RuntimeError(
        "429 Too Many Requests: User (anonymous) has reached the maximum number of jobs"
    )

    mock_irsa_tap = MagicMock()
    mock_irsa_tap.launch_job.side_effect = [
        _make_mock_job(irsa_df_1),
        _make_mock_job(irsa_df_2),
    ]

    with patch("astroquery.gaia.Gaia", mock_gaia), \
         patch("romanepsf.gaia_spatial._get_tap_client", return_value=mock_irsa_tap):
        fetched = mgr.fetch_missing_tiles_polite(
            [tile_1, tile_2],
            delay_seconds=0.0,
            max_retries=3,
        )

    assert fetched == 2
    # ESA was tried ONCE on tile 1, hit 429, failed over to IRSA, and tile 2 went straight to IRSA!
    assert mock_gaia.launch_job.call_count == 1
    assert mock_irsa_tap.launch_job.call_count == 2
    assert mgr.is_tile_cached(tile_1)
    assert mgr.is_tile_cached(tile_2)
    cached_1 = pd.read_parquet(mgr.get_tile_path(tile_1))
    assert list(cached_1.columns) == list(GAIA_QUERY_COLUMNS)
    assert cached_1["source_id"].iloc[0] == 1001


def test_config_gaia_auth_fields_and_validation():
    """Config validates gaia_tap_mirror and normalizes credentials fields."""
    cfg = load_config(validate=True)
    assert cfg.data.gaia_tap_mirror == "auto"
    assert cfg.data.gaia_user is None
    assert cfg.data.gaia_password is None
    assert cfg.data.gaia_credentials_file is None

    cfg.data.gaia_tap_mirror = "irsa"
    cfg.validate()

    cfg.data.gaia_tap_mirror = "invalid_mirror"
    with pytest.raises(ValueError, match="Unknown data.gaia_tap_mirror"):
        cfg.validate()


def test_cli_prefetch_gaia_wires_auth_and_mirror(tmp_path):
    """CLI prefetch-gaia passes --gaia-user, --gaia-credentials-file, --gaia-mirror into cfg."""
    cred_file = tmp_path / "gaia_creds.txt"
    cred_file.write_text("my_esa_user\nmy_esa_pass\n")
    uri_file = tmp_path / "uris.txt"
    uri_file.write_text("r0106001001001004001_0018_wfi01_f146/r0106001001001004001_0018_wfi01_f146_cal.asdf\n")

    captured = {}

    def _fake_prefetch(**kwargs):
        captured.update(kwargs)
        return {
            "total_files": 1,
            "scanned_files": 1,
            "unique_tiles": 1,
            "cached_tiles": 1,
            "missing_tiles": 0,
            "downloaded_tiles": 1,
            "cache_dir": tmp_path / "cache",
        }

    runner = CliRunner()
    with patch("romanepsf.pipeline.prefetch_gaia_for_files", side_effect=_fake_prefetch):
        result = runner.invoke(
            cli,
            [
                "prefetch-gaia",
                "--uri-list",
                str(uri_file),
                "--gaia-user",
                "my_esa_user",
                "--gaia-credentials-file",
                str(cred_file),
                "--gaia-mirror",
                "esa",
            ],
        )

    assert result.exit_code == 0, result.output
    cfg_passed: Config = captured["cfg"]
    assert cfg_passed.data.gaia_user == "my_esa_user"
    assert cfg_passed.data.gaia_credentials_file == cred_file
    assert cfg_passed.data.gaia_tap_mirror == "esa"
