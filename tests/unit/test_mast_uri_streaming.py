"""
Unit Tests for Roman Nexus / MAST URI Streaming Support across loader, config, pipeline, and CLI.
"""

from pathlib import Path
from unittest.mock import MagicMock
import os
import sys
import types
import numpy as np
import pytest
from click.testing import CliRunner

from romanepsf.config import Config, load_config
from romanepsf.loader import (
    _MAST_CLIENT_CACHE,
    is_mast_uri,
    get_source_name,
    get_source_stem,
    resolve_mast_token,
    load_l2_image,
)
from romanepsf.pipeline import _expand_input_sources, fast_scan_asdf_footprint
from romanepsf.cli import cli


SAMPLE_URI_1 = "r0106001001001004001_0018_wfi17_f146/r0106001001001004001_0018_wfi17_f146_cal.asdf"
SAMPLE_URI_2 = "r0106001001001004001_0019_wfi17_f146/r0106001001001004001_0019_wfi17_f146_cal.asdf"


class _MockRomanModel:
    def __init__(self, shape=(4088, 4088), detector="WFI17"):
        self.data = np.full(shape, 5.0, dtype=np.float32)
        self.err = np.full(shape, 0.05, dtype=np.float32)
        self.dq = np.zeros(shape, dtype=np.uint32)
        self.meta = MagicMock()
        self.meta.instrument.detector = detector
        self.meta.instrument.optical_element = "F146"
        self.meta.photometry.conversion_megajanskys = 0.24
        self.meta.photometry.pixel_area = 2.801e-13
        self.meta.pointing.pa_aperture = -45.0
        self.meta.exposure.exposure_time = 150.0
        self.meta.wcsinfo.roll_ref = -45.0
        self.meta.wcsinfo.v3yangle = -60.0
        self.meta.wcsinfo.vparity = -1
        self.meta.wcs = lambda x, y: (230.0 + x * 3e-5, -4.0 + y * 3e-5)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        pass


def test_is_mast_uri_detection(tmp_path: Path):
    # Roman Nexus relative URI
    assert is_mast_uri(SAMPLE_URI_1) is True
    # Explicit schemes
    assert is_mast_uri("mast:Roman/product/r01060_cal.asdf") is True
    assert is_mast_uri("s3://roman-bucket/r01060_cal.asdf") is True
    assert is_mast_uri("https://mast.stsci.edu/r01060_cal.asdf") is True

    # Existing local file always False
    local_file = tmp_path / "r0106001001001004001_0018_wfi17_f146_cal.asdf"
    local_file.write_bytes(b"mock")
    assert is_mast_uri(local_file) is False

    # Nonexistent local absolute path -> False (raises FileNotFoundError in load_l2_image)
    assert is_mast_uri("/nonexistent/path/r01060_cal.asdf") is False
    assert is_mast_uri("missing_local.asdf") is False

    assert get_source_name(SAMPLE_URI_1) == "r0106001001001004001_0018_wfi17_f146_cal.asdf"
    assert get_source_stem(SAMPLE_URI_1) == "r0106001001001004001_0018_wfi17_f146_cal"


def test_resolve_mast_token_config_and_env(monkeypatch):
    monkeypatch.delenv("MAST_API_TOKEN", raising=False)
    assert resolve_mast_token(None) is None

    monkeypatch.setenv("MAST_API_TOKEN", "env_secret_token")
    assert resolve_mast_token(None) == "env_secret_token"
    assert resolve_mast_token("cfg_override_token") == "cfg_override_token"


def test_load_l2_image_streams_from_mast_uri(monkeypatch):
    _MAST_CLIENT_CACHE.clear()
    monkeypatch.delenv("MAST_API_TOKEN", raising=False)

    created = {}

    class FakeMastMissions:
        def __init__(self, mission="roman"):
            created["mission"] = mission
            self.logged_token = None
            self.requested_uris = []

        def login(self, token=None):
            self.logged_token = token
            created["logged_token"] = token

        def get_product(self, uri=None):
            self.requested_uris.append(uri)
            created["requested_uri"] = uri
            return f"streamed://{uri}"

    fake_astroquery = types.ModuleType("astroquery")
    fake_mast = types.ModuleType("astroquery.mast")
    fake_mast.MastMissions = FakeMastMissions
    monkeypatch.setitem(sys.modules, "astroquery", fake_astroquery)
    monkeypatch.setitem(sys.modules, "astroquery.mast", fake_mast)

    mock_dm = _MockRomanModel()
    opened_inputs = []

    def fake_rdm_open(inp):
        opened_inputs.append(inp)
        return mock_dm

    monkeypatch.setattr("roman_datamodels.open", fake_rdm_open)

    l2 = load_l2_image(SAMPLE_URI_1, calibrate=True, mast_token="test_nexus_token")

    assert created["mission"] == "roman"
    assert created["logged_token"] == "test_nexus_token"
    assert os.environ.get("MAST_API_TOKEN") == "test_nexus_token"
    assert created["requested_uri"] == SAMPLE_URI_1
    assert opened_inputs == [f"streamed://{SAMPLE_URI_1}"]
    assert l2.detector == "WFI17"
    assert l2.filter_name == "F146"
    assert l2.exposure_time == pytest.approx(150.0)
    assert l2.data.shape == (4088, 4088)

    # Also verify fast_scan_asdf_footprint works via URI streaming (using asdf.open directly)
    class FakeAsdfFile:
        def __init__(self):
            self.tree = {
                "roman": {
                    "data": mock_dm.data,
                    "err": mock_dm.err,
                    "dq": mock_dm.dq,
                    "meta": {
                        "instrument": {"detector": "WFI17", "optical_element": "F146"},
                        "photometry": {"conversion_megajanskys": 0.24, "pixel_area": 2.801e-13},
                        "pointing": {"pa_aperture": -45.0},
                        "wcsinfo": {"roll_ref": -45.0, "v3yangle": -60.0, "vparity": -1},
                        "exposure": {"exposure_time": 150.0},
                        "wcs": mock_dm.meta.wcs,
                    },
                }
            }

        def close(self):
            pass

    monkeypatch.setattr("asdf.open", lambda target, **kw: FakeAsdfFile())
    det, bounds = fast_scan_asdf_footprint(SAMPLE_URI_1, mast_token="test_nexus_token")
    assert det == "wfi17"
    assert len(bounds) == 7
    assert bounds[0] > 230.0
    _MAST_CLIENT_CACHE.clear()


def test_load_l2_image_falls_back_to_asdf_open_on_taggeddict_schema_mismatch(monkeypatch):
    """
    Simulate Roman Nexus wfi_image-2.2.0 schema mismatch where roman_datamodels.open()
    raises TypeError('Unknown datamodel type: <class asdf.tagged.TaggedDict>, please use asdf.open...').
    """
    _MAST_CLIENT_CACHE.clear()

    class FakeMastMissions:
        def __init__(self, mission="roman"):
            pass

        def login(self, token=None):
            pass

        def get_product(self, uri=None):
            return f"streamed://{uri}"

    fake_astroquery = types.ModuleType("astroquery")
    fake_mast = types.ModuleType("astroquery.mast")
    fake_mast.MastMissions = FakeMastMissions
    monkeypatch.setitem(sys.modules, "astroquery", fake_astroquery)
    monkeypatch.setitem(sys.modules, "astroquery.mast", fake_mast)

    def failing_rdm_open(inp):
        raise TypeError(
            "Unknown datamodel type: <class 'asdf.tagged.TaggedDict'>, please use asdf.open for non-roman_datamodels files"
        )

    class FakeAsdfFile:
        def __init__(self):
            self.closed = False
            self.tree = {
                "roman": {
                    "data": np.full((4088, 4088), 3.0, dtype=np.float32),
                    "err": np.full((4088, 4088), 0.02, dtype=np.float32),
                    "dq": np.zeros((4088, 4088), dtype=np.uint32),
                    "meta": {
                        "instrument": {"detector": "WFI01", "optical_element": "F129"},
                        "photometry": {"conversion_megajanskys": 0.35, "pixel_area": 2.801e-13},
                        "pointing": {"pa_aperture": 12.5},
                        "wcsinfo": {"roll_ref": 12.5, "v3yangle": -60.0, "vparity": -1},
                        "exposure": {"exposure_time": 120.0},
                        "wcs": lambda x, y: (210.0 + x * 3e-5, 15.0 + y * 3e-5),
                    },
                }
            }

        def close(self):
            self.closed = True

    fake_af = FakeAsdfFile()
    monkeypatch.setattr("roman_datamodels.open", failing_rdm_open)
    monkeypatch.setattr("asdf.open", lambda target, **kw: fake_af)

    l2 = load_l2_image(SAMPLE_URI_1, calibrate=True, mast_token="tok_220")
    assert fake_af.closed is True
    assert l2.detector == "WFI01"
    assert l2.filter_name == "F129"
    assert l2.exposure_time == pytest.approx(120.0)
    assert l2.conversion_factor == pytest.approx(0.35)
    assert l2.data.shape == (4088, 4088)
    _MAST_CLIENT_CACHE.clear()


def test_open_roman_datamodel_handles_already_open_asdf_file_from_mast(monkeypatch):
    """
    On Roman Nexus, MastMissions.get_product(uri=...) can return an already-open
    asdf.AsdfFile instance. Both fast_scan_asdf_footprint (prefer_asdf=True) and
    load_l2_image (when rdm.open raises TaggedDict schema error) must wrap it
    directly instead of passing the AsdfFile object back into asdf.open().
    """
    import asdf
    from romanepsf.pipeline import fast_scan_asdf_footprint

    _MAST_CLIENT_CACHE.clear()
    rng = np.random.default_rng(7)

    def make_real_asdf_file():
        return asdf.AsdfFile(
            {
                "roman": {
                    "data": rng.normal(1.0, 0.05, size=(4088, 4088)).astype(np.float32),
                    "err": np.full((4088, 4088), 0.05, dtype=np.float32),
                    "dq": np.zeros((4088, 4088), dtype=np.uint32),
                    "meta": {
                        "instrument": {"detector": "WFI01", "optical_element": "F129"},
                        "photometry": {"conversion_megajanskys": 0.35, "pixel_area": 2.801e-13},
                        "pointing": {"pa_aperture": 12.5},
                        "wcsinfo": {"roll_ref": 12.5, "v3yangle": -60.0, "vparity": -1},
                        "exposure": {"exposure_time": 120.0},
                        "wcs": lambda x, y: (210.0 + x * 3e-5, 15.0 + y * 3e-5),
                    },
                }
            }
        )

    fake_client = MagicMock()
    fake_client.get_product.side_effect = lambda uri: make_real_asdf_file()
    monkeypatch.setattr("romanepsf.loader.get_mast_missions_client", lambda token=None: fake_client)

    # 1. Footprint scan path (prefer_asdf=True) must work directly on real AsdfFile
    det, bounds = fast_scan_asdf_footprint(SAMPLE_URI_1, mast_token="tok_asdf")
    assert det == "wfi01"
    assert len(bounds) == 7
    assert bounds[0] == pytest.approx(210.0 + 2044.0 * 3e-5)

    # 2. Full load_l2_image fallback when rdm.open fails on wfi_image-2.2.0 TaggedDict
    def failing_rdm_open(target):
        raise TypeError("Unknown datamodel type: <class 'asdf.tagged.TaggedDict'>, please use asdf.open")

    monkeypatch.setattr("roman_datamodels.open", failing_rdm_open)
    l2 = load_l2_image(SAMPLE_URI_1, calibrate=True, mast_token="tok_asdf")
    assert l2.detector == "WFI01"
    assert l2.filter_name == "F129"
    assert l2.data.shape == (4088, 4088)
    _MAST_CLIENT_CACHE.clear()


def test_expand_input_sources_supports_uri_list_and_strings(tmp_path: Path):
    # Direct single URI
    assert _expand_input_sources(SAMPLE_URI_1) == [SAMPLE_URI_1]
    # Sequence of URIs
    assert _expand_input_sources([SAMPLE_URI_1, SAMPLE_URI_2]) == [SAMPLE_URI_1, SAMPLE_URI_2]
    # Text file listing URIs with comments
    uri_txt = tmp_path / "uris.txt"
    uri_txt.write_text(f"# Roman Nexus URIs\n{SAMPLE_URI_1}\n\n{SAMPLE_URI_2}\n", encoding="utf-8")
    assert _expand_input_sources(uri_txt) == [SAMPLE_URI_1, SAMPLE_URI_2]


def test_config_accepts_uris_and_mast_token():
    cfg = load_config(overrides={
        "data.uris": f"{SAMPLE_URI_1},{SAMPLE_URI_2}",
        "data.mast_api_token": "tok_abc",
    })
    assert cfg.data.uris == [SAMPLE_URI_1, SAMPLE_URI_2]
    assert cfg.data.mast_api_token == "tok_abc"


def test_cli_run_and_batch_accept_uri_flags(monkeypatch, tmp_path: Path):
    captured = {}

    def fake_batch_pipeline(**kwargs):
        captured.update(kwargs)
        out = MagicMock()
        out.fits_path = tmp_path / "mock.fits"
        return out

    monkeypatch.setattr("romanepsf.pipeline.run_sca_batch_pipeline", fake_batch_pipeline)

    runner = CliRunner()
    res = runner.invoke(
        cli,
        [
            "run",
            "--uri", SAMPLE_URI_1,
            "--uri", SAMPLE_URI_2,
            "--sca", "wfi17",
            "--mast-token", "cli_tok_123",
            "--output-dir", str(tmp_path),
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured["files"] == [SAMPLE_URI_1, SAMPLE_URI_2]
    assert captured["sca_id"] == "wfi17"
    assert captured["cfg"].data.mast_api_token == "cli_tok_123"

    # Also test `romanepsf batch --uri-list uris.txt` without --file-list
    captured.clear()
    uri_txt = tmp_path / "uris.txt"
    uri_txt.write_text(f"{SAMPLE_URI_1}\n{SAMPLE_URI_2}\n", encoding="utf-8")
    res2 = runner.invoke(
        cli,
        [
            "batch",
            "--uri-list", str(uri_txt),
            "--sca", "17",
            "--output-dir", str(tmp_path),
        ],
    )
    assert res2.exit_code == 0, res2.output
    assert captured["files"] == uri_txt
    assert captured["sca_id"] == "wfi17"
