"""
Spatial HEALPix Gaia Catalog Manager and Safe Rate-Limited Ingestion Engine.

Provides:
- HEALPix spatial tessellation (default NSIDE=128, ~0.46 deg diameter tiles)
  matching Roman WFI SCA field of view (~0.08 x 0.08 deg).
- Zero-API-overload architecture: Workers read pre-cached local Parquet tiles
  in < 1 ms with zero network calls.
- ESA Gaia Archive authentication (GAIA_USER / GAIA_PASSWORD / GAIA_CREDENTIALS_FILE)
  to bypass the shared anonymous 50-job queue limit.
- Synchronous TAP querying with explicit TOP limit (avoiding astroquery's silent
  2000-row cap) and automatic async-job cleanup (Gaia.remove_jobs).
- Automatic sticky failover across Gaia DR3 TAP mirrors:
  ESA Gaia -> NASA/IPAC IRSA -> ARI GAVO -> CDS VizieR.
- Instant offline partitioning if a master precomputed catalog is provided.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

import numpy as np
import pandas as pd

try:
    import astropy_healpix as ah
    import astropy.units as u
except ImportError:
    import healpy as hp
    ah = None
    u = None

from romanepsf.catalog import sanitize_source_catalog

logger = logging.getLogger("romanepsf.gaia_spatial")

GAIA_QUERY_COLUMNS: Tuple[str, ...] = (
    "source_id",
    "ra",
    "dec",
    "phot_g_mean_mag",
    "phot_bp_mean_mag",
    "phot_rp_mean_mag",
)

VALID_GAIA_MIRRORS: Tuple[str, ...] = ("auto", "esa", "irsa", "ari", "vizier")
DEFAULT_MIRROR_ORDER: Tuple[str, ...] = ("esa", "irsa", "ari", "vizier")

# Explicit TOP ceiling in synchronous ADQL queries so astroquery's TapPlus.launch_job
# does not silently inject "TOP 2000" on dense fields.
GAIA_SYNC_TOP_LIMIT: int = 500_000

GAIA_MIRROR_SPECS: Dict[str, Dict[str, Any]] = {
    "esa": {
        "name": "ESA Gaia Archive",
        "url": "https://gea.esac.esa.int/tap-server/tap",
        "table": "gaiadr3.gaia_source",
        "columns": list(GAIA_QUERY_COLUMNS),
        "ra_col": "ra",
        "dec_col": "dec",
        "mag_col": "phot_g_mean_mag",
        "top_limit": 3_000_000,
    },
    "irsa": {
        "name": "NASA/IPAC IRSA",
        "url": "https://irsa.ipac.caltech.edu/TAP",
        "table": "gaia_dr3_source",
        "columns": list(GAIA_QUERY_COLUMNS),
        "ra_col": "ra",
        "dec_col": "dec",
        "mag_col": "phot_g_mean_mag",
        "top_limit": GAIA_SYNC_TOP_LIMIT,
    },
    "ari": {
        "name": "ARI GAVO",
        "url": "https://dc.g-vo.org/tap",
        "table": "gaia.dr3lite",
        "columns": list(GAIA_QUERY_COLUMNS),
        "ra_col": "ra",
        "dec_col": "dec",
        "mag_col": "phot_g_mean_mag",
        "top_limit": GAIA_SYNC_TOP_LIMIT,
    },
    "vizier": {
        "name": "CDS VizieR",
        "url": "https://tapvizier.cds.unistra.fr/TAPVizieR/tap",
        "table": '"I/355/gaiadr3"',
        "columns": ["Source", "RA_ICRS", "DE_ICRS", "Gmag", "BPmag", "RPmag"],
        "ra_col": "RA_ICRS",
        "dec_col": "DE_ICRS",
        "mag_col": "Gmag",
        "top_limit": GAIA_SYNC_TOP_LIMIT,
    },
}

# Process-local caches so we authenticate once and reuse TapPlus connections
_GAIA_AUTH_STATE: Dict[str, Any] = {"logged_in": False, "key": None, "user": None}
_TAP_CLIENTS: Dict[str, Any] = {}


def reset_gaia_auth_state() -> None:
    """Reset cached ESA Gaia login state and TAP client cache (primarily for tests)."""
    _GAIA_AUTH_STATE["logged_in"] = False
    _GAIA_AUTH_STATE["key"] = None
    _GAIA_AUTH_STATE["user"] = None
    _TAP_CLIENTS.clear()


def resolve_gaia_credentials(
    gaia_user: Optional[str] = None,
    gaia_password: Optional[str] = None,
    gaia_credentials_file: Optional[Union[str, Path]] = None,
) -> Tuple[Optional[str], Optional[str], Optional[Path]]:
    """
    Resolve ESA Gaia Archive credentials from explicit arguments/config or environment variables.

    Priority:
    1. Explicit `gaia_credentials_file` or `GAIA_CREDENTIALS_FILE` env var.
    2. Explicit `gaia_user`/`gaia_password` or `GAIA_USER`/`GAIA_PASSWORD` env vars.

    Passwords are never logged.
    """
    raw_cred_file = gaia_credentials_file or os.environ.get("GAIA_CREDENTIALS_FILE")
    cred_path: Optional[Path] = None
    if raw_cred_file is not None and str(raw_cred_file).strip().lower() not in ("", "none", "null"):
        cred_path = Path(str(raw_cred_file).strip()).expanduser()

    raw_user = gaia_user or os.environ.get("GAIA_USER")
    user: Optional[str] = None
    if raw_user is not None and str(raw_user).strip().lower() not in ("", "none", "null"):
        user = str(raw_user).strip()

    raw_pass = gaia_password if gaia_password is not None else os.environ.get("GAIA_PASSWORD")
    password: Optional[str] = None
    if raw_pass is not None and str(raw_pass).strip().lower() not in ("", "none", "null"):
        password = str(raw_pass)

    return user, password, cred_path


def ensure_gaia_login(
    gaia_user: Optional[str] = None,
    gaia_password: Optional[str] = None,
    gaia_credentials_file: Optional[Union[str, Path]] = None,
    gaia_client: Any = None,
) -> bool:
    """
    Authenticate with the ESA Gaia Archive if credentials are available and set
    `Gaia.ROW_LIMIT = -1` so queries are not capped at astroquery's default 50 rows.

    Returns True if authenticated, False if running anonymously.
    """
    if gaia_client is None:
        from astroquery.gaia import Gaia as gaia_client

    # Always remove astroquery's default 50-row limit
    try:
        gaia_client.ROW_LIMIT = -1
    except Exception:
        pass

    user, password, cred_path = resolve_gaia_credentials(
        gaia_user=gaia_user,
        gaia_password=gaia_password,
        gaia_credentials_file=gaia_credentials_file,
    )

    if cred_path is not None:
        if not cred_path.is_file():
            raise FileNotFoundError(f"ESA Gaia credentials file not found: {cred_path}")
        auth_key = ("file", str(cred_path.resolve()))
        if _GAIA_AUTH_STATE["logged_in"] and _GAIA_AUTH_STATE["key"] == auth_key:
            return True
        gaia_client.login(credentials_file=str(cred_path))
        _GAIA_AUTH_STATE["logged_in"] = True
        _GAIA_AUTH_STATE["key"] = auth_key
        _GAIA_AUTH_STATE["user"] = f"credentials_file:{cred_path.name}"
        logger.info(f"Authenticated with ESA Gaia Archive using credentials file: {cred_path}")
        return True

    if user is not None and password is not None:
        pw_digest = hashlib.sha256(password.encode("utf-8")).hexdigest()[:16]
        auth_key = ("user", user, pw_digest)
        if _GAIA_AUTH_STATE["logged_in"] and _GAIA_AUTH_STATE["key"] == auth_key:
            return True
        gaia_client.login(user=user, password=password)
        _GAIA_AUTH_STATE["logged_in"] = True
        _GAIA_AUTH_STATE["key"] = auth_key
        _GAIA_AUTH_STATE["user"] = user
        logger.info(f"Authenticated with ESA Gaia Archive as user '{user}'.")
        return True

    if user is not None and password is None:
        logger.warning(
            f"ESA Gaia username '{user}' provided without a password; set GAIA_PASSWORD, "
            "--gaia-password, or --gaia-credentials-file. Continuing anonymously."
        )

    return bool(_GAIA_AUTH_STATE["logged_in"])


def _build_cone_adql(
    mirror_key: str,
    ra_deg: float,
    dec_deg: float,
    radius_deg: float,
    mag_limit: float = 20.0,
    include_top: bool = True,
) -> str:
    """Construct indexed ADQL CIRCLE query for the given Gaia DR3 TAP mirror."""
    spec = GAIA_MIRROR_SPECS[mirror_key]
    cols_sql = ", ".join(spec["columns"])
    top_clause = f"TOP {int(spec['top_limit'])} " if include_top and spec.get("top_limit") else ""
    ra_col = spec["ra_col"]
    dec_col = spec["dec_col"]
    mag_col = spec["mag_col"]
    table = spec["table"]

    return (
        f"SELECT {top_clause}{cols_sql}\n"
        f"FROM {table}\n"
        f"WHERE 1 = CONTAINS(POINT('ICRS', {ra_col}, {dec_col}), "
        f"CIRCLE('ICRS', {ra_deg:.6f}, {dec_deg:.6f}, {radius_deg:.6f}))\n"
        f"  AND {mag_col} <= {mag_limit:.2f}\n"
        f"ORDER BY {mag_col} ASC"
    )


def _normalize_tap_dataframe(df: pd.DataFrame, mirror_key: str) -> pd.DataFrame:
    """
    Normalize column names returned by any Gaia DR3 TAP mirror to the standard schema:
    ['source_id', 'ra', 'dec', 'phot_g_mean_mag', 'phot_bp_mean_mag', 'phot_rp_mean_mag'].

    Handles:
    - IRSA VOTABLE responses that return positional names ('col_0'..'col_5').
    - VizieR column names ('Source', 'RA_ICRS', 'DE_ICRS', 'Gmag', 'BPmag', 'RPmag').
    - Case variations across TAP servers.
    """
    if df is None or df.empty:
        return pd.DataFrame(columns=list(GAIA_QUERY_COLUMNS))

    out = df.copy()
    out.columns = out.columns.astype(str).str.strip()

    # Map mirror-specific column names (case-insensitive)
    spec = GAIA_MIRROR_SPECS.get(mirror_key, {})
    spec_cols = spec.get("columns", list(GAIA_QUERY_COLUMNS))
    lower_to_target = {
        src.lower(): dst for src, dst in zip(spec_cols, GAIA_QUERY_COLUMNS)
    }
    rename_map: Dict[str, str] = {}
    for col in out.columns:
        low = col.lower()
        if low in lower_to_target and col != lower_to_target[low]:
            rename_map[col] = lower_to_target[low]
    if rename_map:
        out = out.rename(columns=rename_map)

    # IRSA TAP often returns generic positional column names ['col_0', ..., 'col_5']
    if "ra" not in out.columns and len(out.columns) == len(GAIA_QUERY_COLUMNS):
        out.columns = list(GAIA_QUERY_COLUMNS)

    return out


def _is_rate_limit_or_unavailable(exc: Exception) -> bool:
    """Return True if an exception indicates HTTP 429/503 or TAP queue exhaustion."""
    msg = str(exc).lower()
    markers = (
        "429",
        "too many requests",
        "maximum number of jobs",
        "503",
        "service unavailable",
        "quota",
    )
    return any(m in msg for m in markers)


def _is_sync_timeout_or_overflow(exc: Exception) -> bool:
    """Return True if a synchronous TAP call timed out or exceeded sync row limits."""
    msg = str(exc).lower()
    markers = (
        "timeout",
        "timed out",
        "504",
        "408",
        "overflow",
        "maxrec",
        "synchronous",
    )
    return any(m in msg for m in markers)


def _get_tap_client(mirror_key: str) -> Any:
    """Return a cached astroquery TapPlus client for a non-ESA Gaia DR3 mirror."""
    if mirror_key not in _TAP_CLIENTS:
        from astroquery.utils.tap.core import TapPlus
        spec = GAIA_MIRROR_SPECS[mirror_key]
        _TAP_CLIENTS[mirror_key] = TapPlus(url=spec["url"])
    return _TAP_CLIENTS[mirror_key]


def _execute_esa_query(
    adql_sync: str,
    adql_async: str,
    gaia_user: Optional[str] = None,
    gaia_password: Optional[str] = None,
    gaia_credentials_file: Optional[Union[str, Path]] = None,
    prefer_sync: bool = True,
) -> pd.DataFrame:
    """
    Execute a Gaia DR3 query against the ESA Gaia Archive.

    - Authenticates once via `ensure_gaia_login` when credentials are supplied.
    - Prefers synchronous `Gaia.launch_job` (does not occupy async job queue slots).
    - Falls back to `Gaia.launch_job_async` on sync timeout/overflow and immediately
      removes the server-side async job via `Gaia.remove_jobs` so the user's queue
      never fills up.
    """
    from astroquery.gaia import Gaia

    ensure_gaia_login(
        gaia_user=gaia_user,
        gaia_password=gaia_password,
        gaia_credentials_file=gaia_credentials_file,
        gaia_client=Gaia,
    )

    if prefer_sync:
        try:
            job = Gaia.launch_job(adql_sync, dump_to_file=False)
            res = job.get_results()
            return res.to_pandas()
        except Exception as sync_exc:
            if not _is_sync_timeout_or_overflow(sync_exc):
                raise
            logger.info(
                f"ESA Gaia synchronous query hit timeout/limit ({sync_exc}); "
                "retrying via async job with immediate cleanup..."
            )

    job = Gaia.launch_job_async(adql_async, dump_to_file=False)
    try:
        res = job.get_results()
        return res.to_pandas()
    finally:
        job_id = getattr(job, "jobid", None)
        if job_id:
            try:
                Gaia.remove_jobs([job_id])
            except Exception as rm_exc:
                logger.debug(f"Could not remove ESA Gaia async job {job_id}: {rm_exc}")


def _execute_mirror_query(
    mirror_key: str,
    adql_sync: str,
    adql_async: str,
    prefer_sync: bool = True,
) -> pd.DataFrame:
    """Execute a Gaia DR3 cone query against an alternate TAP mirror (IRSA/ARI/VizieR)."""
    tap = _get_tap_client(mirror_key)
    if prefer_sync:
        try:
            job = tap.launch_job(adql_sync, dump_to_file=False)
            res = job.get_results()
            return res.to_pandas()
        except Exception as sync_exc:
            if not _is_sync_timeout_or_overflow(sync_exc):
                raise
            logger.info(
                f"Gaia mirror '{mirror_key}' sync query hit timeout/limit ({sync_exc}); "
                "retrying async..."
            )
    job = tap.launch_job_async(adql_async, dump_to_file=False)
    res = job.get_results()
    return res.to_pandas()


def query_gaia_cone_tap(
    ra_deg: float,
    dec_deg: float,
    radius_deg: float,
    mag_limit: float = 20.0,
    mirror: str = "auto",
    gaia_user: Optional[str] = None,
    gaia_password: Optional[str] = None,
    gaia_credentials_file: Optional[Union[str, Path]] = None,
    prefer_sync: bool = True,
    max_retries: int = 3,
    delay_seconds: float = 0.0,
    active_mirror_state: Optional[Dict[str, Optional[str]]] = None,
) -> Tuple[pd.DataFrame, str]:
    """
    Query Gaia DR3 sources within a celestial cone using ESA Gaia (authenticated if
    credentials are available) with optional automatic sticky failover across TAP mirrors.

    Parameters
    ----------
    ra_deg, dec_deg, radius_deg : float
        Cone center and radius in degrees (ICRS).
    mag_limit : float, default 20.0
        Faintest Gaia G magnitude (`phot_g_mean_mag <= mag_limit`).
    mirror : str, default "auto"
        TAP mirror selection: 'auto', 'esa', 'irsa', 'ari', or 'vizier'.
    gaia_user, gaia_password, gaia_credentials_file : optional
        ESA Gaia Archive credentials (fall back to GAIA_USER, GAIA_PASSWORD,
        GAIA_CREDENTIALS_FILE environment variables).
    prefer_sync : bool, default True
        Use synchronous TAP queries first to avoid consuming async queue slots.
    max_retries : int, default 3
        Retries per mirror on transient failures.
    delay_seconds : float, default 0.0
        Polite delay before issuing the TAP request.
    active_mirror_state : dict, optional
        Mutable dict shared across tile fetches (`{"mirror": ...}`) so failover in
        'auto' mode sticks to the working mirror for subsequent tiles.

    Returns
    -------
    Tuple[pd.DataFrame, str]
        (sanitized_dataframe, mirror_used)
    """
    mirror_norm = (mirror or "auto").strip().lower()
    if mirror_norm not in VALID_GAIA_MIRRORS:
        raise ValueError(
            f"Unsupported Gaia TAP mirror '{mirror}'. Valid options: {VALID_GAIA_MIRRORS}"
        )

    if mirror_norm == "auto":
        sticky = active_mirror_state.get("mirror") if active_mirror_state else None
        if sticky in DEFAULT_MIRROR_ORDER:
            candidates = [sticky] + [m for m in DEFAULT_MIRROR_ORDER if m != sticky]
        else:
            candidates = list(DEFAULT_MIRROR_ORDER)
    else:
        candidates = [mirror_norm]

    last_exc: Optional[Exception] = None
    is_auto = mirror_norm == "auto"

    for mirror_key in candidates:
        adql_sync = _build_cone_adql(
            mirror_key, ra_deg, dec_deg, radius_deg, mag_limit=mag_limit, include_top=True
        )
        adql_async = _build_cone_adql(
            mirror_key, ra_deg, dec_deg, radius_deg, mag_limit=mag_limit, include_top=False
        )

        # In auto mode, avoid burning retries on a rate-limited mirror — fail over right away
        attempts_for_mirror = max(1, int(max_retries))
        for attempt in range(attempts_for_mirror):
            try:
                if delay_seconds > 0:
                    time.sleep(delay_seconds)

                if mirror_key == "esa":
                    raw_df = _execute_esa_query(
                        adql_sync=adql_sync,
                        adql_async=adql_async,
                        gaia_user=gaia_user,
                        gaia_password=gaia_password,
                        gaia_credentials_file=gaia_credentials_file,
                        prefer_sync=prefer_sync,
                    )
                else:
                    raw_df = _execute_mirror_query(
                        mirror_key=mirror_key,
                        adql_sync=adql_sync,
                        adql_async=adql_async,
                        prefer_sync=prefer_sync,
                    )

                norm_df = _normalize_tap_dataframe(raw_df, mirror_key)
                clean_df = sanitize_source_catalog(norm_df, mag_col="phot_g_mean_mag")

                if active_mirror_state is not None:
                    prev = active_mirror_state.get("mirror")
                    if prev != mirror_key:
                        active_mirror_state["mirror"] = mirror_key
                return clean_df, mirror_key

            except FileNotFoundError:
                # Missing credentials file is a user configuration error; surface immediately
                raise
            except Exception as exc:
                last_exc = exc
                is_rl = _is_rate_limit_or_unavailable(exc)

                if is_auto and is_rl and mirror_key != candidates[-1]:
                    next_m = candidates[candidates.index(mirror_key) + 1]
                    logger.warning(
                        f"Gaia TAP mirror '{mirror_key}' rate-limited/unavailable ({exc}). "
                        f"Failing over to '{next_m}'..."
                    )
                    break

                if attempt + 1 < attempts_for_mirror:
                    wait_backoff = 30.0 if is_rl else (attempt + 1) * 5.0
                    hint = ""
                    if mirror_key == "esa" and is_rl:
                        hint = (
                            " (Tip: authenticate with ESA Gaia via GAIA_USER/GAIA_PASSWORD or "
                            "--gaia-credentials-file, or use --gaia-mirror auto / irsa.)"
                        )
                    logger.warning(
                        f"Gaia TAP query failed on mirror '{mirror_key}' "
                        f"(attempt {attempt + 1}/{attempts_for_mirror}): {exc}.{hint} "
                        f"Retrying in {wait_backoff:.1f}s..."
                    )
                    time.sleep(wait_backoff)
                else:
                    if is_auto and mirror_key != candidates[-1]:
                        next_m = candidates[candidates.index(mirror_key) + 1]
                        logger.warning(
                            f"Gaia TAP mirror '{mirror_key}' failed after {attempts_for_mirror} "
                            f"attempts ({exc}). Failing over to '{next_m}'..."
                        )
                    else:
                        logger.error(
                            f"Gaia TAP query failed on mirror '{mirror_key}' after "
                            f"{attempts_for_mirror} attempts: {exc}"
                        )

    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Gaia TAP query failed across all configured mirrors.")


class GaiaSpatialManager:
    """
    Manages spatial partitioning, disk caching, and rate-limited acquisition
    of Gaia DR3 astrometric/photometric catalogs for Roman WFI footprints.
    """

    def __init__(
        self,
        cache_dir: Union[str, Path] = "cache/gaia_healpix",
        nside: int = 128,
        precomputed_catalog: Optional[Union[str, Path]] = None,
        mag_col: str = "mag_lambda",
        gaia_user: Optional[str] = None,
        gaia_password: Optional[str] = None,
        gaia_credentials_file: Optional[Union[str, Path]] = None,
        gaia_tap_mirror: str = "auto",
    ):
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.nside = int(nside)
        self.precomputed_catalog = Path(precomputed_catalog) if precomputed_catalog else None
        self.mag_col = mag_col
        self.gaia_user = gaia_user
        self.gaia_password = gaia_password
        self.gaia_credentials_file = Path(gaia_credentials_file) if gaia_credentials_file else None
        self.gaia_tap_mirror = (gaia_tap_mirror or "auto").strip().lower()

        if ah is not None:
            self._hpx = ah.HEALPix(nside=self.nside, order="ring", frame="icrs")
        else:
            self._hpx = None

    def ang2pix(self, ra_deg: float, dec_deg: float) -> int:
        """Convert RA/Dec in degrees to HEALPix pixel index (RING ordering)."""
        if self._hpx is not None:
            return int(self._hpx.lonlat_to_healpix(ra_deg * u.deg, dec_deg * u.deg))
        else:
            theta = np.radians(90.0 - dec_deg)
            phi = np.radians(ra_deg)
            return int(hp.ang2pix(self.nside, theta, phi, nest=False))

    def query_disc_tiles(self, ra_deg: float, dec_deg: float, radius_deg: float) -> List[int]:
        """Find all HEALPix tile indices intersecting a celestial cone."""
        if self._hpx is not None:
            pix = self._hpx.cone_search_lonlat(ra_deg * u.deg, dec_deg * u.deg, radius_deg * u.deg)
            return [int(p) for p in pix]
        else:
            vec = hp.ang2vec(ra_deg, dec_deg, lonlat=True)
            pix = hp.query_disc(self.nside, vec, np.radians(radius_deg), inclusive=True, nest=False)
            return [int(p) for p in pix]

    def get_tile_path(self, tile_id: int) -> Path:
        """Standardized Parquet path for a given HEALPix tile."""
        return self.cache_dir / f"gaia_dr3_nside{self.nside}_{tile_id}.parquet"

    def is_tile_cached(self, tile_id: int) -> bool:
        """Check if a tile is already present on local disk."""
        return self.get_tile_path(tile_id).is_file()

    def get_missing_tiles(self, tile_ids: Sequence[int]) -> List[int]:
        """Return subset of tile IDs not yet in local cache."""
        unique_ids = sorted(set(tile_ids))
        return [t for t in unique_ids if not self.is_tile_cached(t)]

    def partition_from_master_catalog(
        self,
        master_catalog_path: Optional[Union[str, Path]] = None,
        target_tiles: Optional[Sequence[int]] = None,
        mag_limit: float = 20.0,
    ) -> int:
        """
        Slices a local master catalog (CSV or Parquet) into HEALPix Parquet tiles.
        Runs entirely offline in memory with zero API calls.
        """
        cat_path = Path(master_catalog_path) if master_catalog_path else self.precomputed_catalog
        if not cat_path or not cat_path.is_file():
            return 0

        logger.info(f"Partitioning local master catalog into HEALPix tiles: {cat_path}")
        if cat_path.suffix.lower() == ".parquet":
            df = pd.read_parquet(cat_path)
        else:
            df = pd.read_csv(cat_path, low_memory=False)

        df = sanitize_source_catalog(df, mag_col=self.mag_col)
        eff_mag = self.mag_col if self.mag_col in df.columns else "phot_g_mean_mag"
        if eff_mag in df.columns:
            df = df[df[eff_mag] <= mag_limit].copy()

        # Compute pixel index for all stars
        ra = df["ra"].to_numpy(dtype=float)
        dec = df["dec"].to_numpy(dtype=float)

        if self._hpx is not None:
            pix_arr = self._hpx.lonlat_to_healpix(ra * u.deg, dec * u.deg)
        else:
            theta = np.radians(90.0 - dec)
            phi = np.radians(ra)
            pix_arr = hp.ang2pix(self.nside, theta, phi, nest=False)

        df["_healpix_tile"] = pix_arr

        target_set = set(target_tiles) if target_tiles is not None else None
        created_count = 0

        for tile_id, group in df.groupby("_healpix_tile"):
            tile_int = int(tile_id)
            if target_set is not None and tile_int not in target_set:
                continue

            tile_file = self.get_tile_path(tile_int)
            clean_tile = group.drop(columns=["_healpix_tile"]).reset_index(drop=True)
            clean_tile.to_parquet(tile_file, index=False)
            created_count += 1

        logger.info(f"Created {created_count} local HEALPix Parquet tiles from master catalog.")
        return created_count

    def fetch_missing_tiles_polite(
        self,
        missing_tiles: Sequence[int],
        mag_limit: float = 20.0,
        delay_seconds: float = 1.5,
        max_retries: int = 3,
        gaia_user: Optional[str] = None,
        gaia_password: Optional[str] = None,
        gaia_credentials_file: Optional[Union[str, Path]] = None,
        gaia_tap_mirror: Optional[str] = None,
    ) -> int:
        """
        Download missing HEALPix tiles using single-threaded rate-limited TAP queries.
        Supports ESA Gaia authentication (avoiding anonymous queue limits), synchronous
        TAP queries with async cleanup, and automatic sticky mirror failover.
        """
        if not missing_tiles:
            return 0

        # Try offline partition first if master catalog is available
        if self.precomputed_catalog and self.precomputed_catalog.is_file():
            self.partition_from_master_catalog(target_tiles=missing_tiles, mag_limit=mag_limit)
            missing_tiles = self.get_missing_tiles(missing_tiles)
            if not missing_tiles:
                return 0

        try:
            import astroquery  # noqa: F401
        except ImportError:
            logger.error("astroquery is required for online Gaia DR3 TAP querying.")
            return 0

        eff_user = gaia_user if gaia_user is not None else self.gaia_user
        eff_pass = gaia_password if gaia_password is not None else self.gaia_password
        eff_cred_file = (
            gaia_credentials_file
            if gaia_credentials_file is not None
            else self.gaia_credentials_file
        )
        eff_mirror = (gaia_tap_mirror or self.gaia_tap_mirror or "auto").strip().lower()

        res_user, res_pass, res_cred = resolve_gaia_credentials(
            gaia_user=eff_user,
            gaia_password=eff_pass,
            gaia_credentials_file=eff_cred_file,
        )
        auth_desc = (
            f"credentials_file={res_cred}"
            if res_cred is not None
            else (f"user='{res_user}'" if (res_user and res_pass) else "anonymous")
        )
        logger.info(
            f"Pre-fetching {len(missing_tiles)} HEALPix tiles from Gaia DR3 TAP "
            f"(mirror={eff_mirror}, auth={auth_desc}, delay={delay_seconds:.1f}s)..."
        )

        # Share sticky mirror state across tiles so a single ESA 429 switches cleanly to IRSA/ARI
        active_mirror_state: Dict[str, Optional[str]] = {}
        fetched = 0
        total_missing = len(missing_tiles)

        for i, tile_id in enumerate(missing_tiles):
            tile_path = self.get_tile_path(tile_id)
            if tile_path.is_file():
                continue

            # Compute tile center and bounding radius using fast spherical CIRCLE
            # (ADQL POLYGON triggers unindexed full-table scans causing timeouts;
            # CIRCLE uses the indexed Q3C/pg_sphere engine).
            if self._hpx is not None:
                lon_c, lat_c = self._hpx.healpix_to_lonlat([tile_id])
                ra_c = float(lon_c.deg[0])
                dec_c = float(lat_c.deg[0])
            else:
                theta, phi = hp.pix2ang(self.nside, tile_id, nest=False)
                ra_c = float(np.degrees(phi))
                dec_c = float(90.0 - np.degrees(theta))

            approx_radius = 0.35  # covers NSIDE=128 tile (~0.46 deg diameter) with margin

            try:
                df_res, mirror_used = query_gaia_cone_tap(
                    ra_deg=ra_c,
                    dec_deg=dec_c,
                    radius_deg=approx_radius,
                    mag_limit=mag_limit,
                    mirror=eff_mirror,
                    gaia_user=eff_user,
                    gaia_password=eff_pass,
                    gaia_credentials_file=eff_cred_file,
                    prefer_sync=True,
                    max_retries=max_retries,
                    delay_seconds=delay_seconds,
                    active_mirror_state=active_mirror_state,
                )

                # Keep stars that belong to this HEALPix tile
                if not df_res.empty:
                    ras = df_res["ra"].to_numpy(dtype=float)
                    decs = df_res["dec"].to_numpy(dtype=float)
                    if self._hpx is not None:
                        pix_arr = self._hpx.lonlat_to_healpix(ras * u.deg, decs * u.deg)
                    else:
                        thetas = np.radians(90.0 - decs)
                        phis = np.radians(ras)
                        pix_arr = hp.ang2pix(self.nside, thetas, phis, nest=False)
                    df_res = df_res[pix_arr == tile_id].reset_index(drop=True)

                df_res.to_parquet(tile_path, index=False)
                fetched += 1
                logger.info(
                    f"[{i + 1}/{total_missing}] Cached Gaia tile {tile_id} "
                    f"({len(df_res)} stars via {mirror_used})."
                )
            except FileNotFoundError:
                raise
            except Exception as exc:
                logger.error(
                    f"Failed to fetch Gaia tile {tile_id} after {max_retries} attempts: {exc}"
                )

        logger.info(f"Gaia pre-fetch complete. Fetched {fetched} new tiles to {self.cache_dir}.")
        return fetched

    def get_catalog_for_bounds(
        self,
        ra_min: float,
        ra_max: float,
        dec_min: float,
        dec_max: float,
        mag_limit: float = 20.0,
    ) -> pd.DataFrame:
        """
        Fast local retrieval: loads cached Parquet tiles overlapping the bounding box
        and slices stars matching the bounds.
        Executes in < 2 milliseconds with zero network requests.
        """
        ra_cen = 0.5 * (ra_min + ra_max)
        dec_cen = 0.5 * (dec_min + dec_max)
        cos_dec = np.cos(np.radians(dec_cen))
        diag_deg = np.hypot((ra_max - ra_min) * cos_dec, dec_max - dec_min)
        radius_deg = 0.5 * diag_deg + 0.01

        tile_ids = self.query_disc_tiles(ra_cen, dec_cen, radius_deg)
        dfs = []

        for t in tile_ids:
            t_path = self.get_tile_path(t)
            if t_path.is_file():
                try:
                    tile_df = pd.read_parquet(t_path)
                    dfs.append(tile_df)
                except Exception as err:
                    logger.warning(f"Error reading cached tile {t_path}: {err}")

        if not dfs:
            return pd.DataFrame(columns=["source_id", "ra", "dec", "phot_g_mean_mag"])

        combined = pd.concat(dfs, ignore_index=True)
        if "source_id" in combined.columns:
            combined = combined.drop_duplicates(subset=["source_id"])

        # Spatial box filter
        in_box = (
            (combined["ra"] >= ra_min)
            & (combined["ra"] <= ra_max)
            & (combined["dec"] >= dec_min)
            & (combined["dec"] <= dec_max)
        )
        sub = combined[in_box].copy()

        eff_mag = self.mag_col if self.mag_col in sub.columns else "phot_g_mean_mag"
        if eff_mag in sub.columns:
            sub = sub[sub[eff_mag] <= mag_limit]

        return sub.reset_index(drop=True)
