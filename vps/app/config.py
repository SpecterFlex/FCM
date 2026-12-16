"""Application configuration from environment variables (spec section 13.3).

Everything the process needs at startup is read once into an immutable Env
object. Runtime settings (fee_bps and friends) live in the database and are
managed separately (spec section 6.9).
"""
import logging
import os
from dataclasses import dataclass

logger = logging.getLogger("crossmarket.config")

# Review N7: the example secrets shipped in .env.example. Running with any of
# them is allowed (local development), but the process warns loudly at
# startup because such values are guessable by anyone who read the repo.
_PLACEHOLDER_SECRETS = frozenset(
    {
        "change-me-to-a-long-random-string",
        "change-me-admin-password",
    }
)


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return int(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True)
class Env:
    # Secrets.
    admin_token: str
    admin_password: str
    database_url: str
    # Modes and tunables.
    test_mode: bool
    order_ttl_s: int
    cmd_retry_s: int
    max_active_lots: int
    daily_turnover_c: int
    new_farm_cooldown_s: int
    allow_same_server: bool
    sweep_interval_s: int
    # Rate limits (in-memory sliding windows, spec section 8.4).
    rate_register_per_hour: int
    rate_authfail_per_min: int
    rate_server_per_min: int
    rate_login_fails_per_15min: int
    # Public market page (web UI) per-IP limit, review N3.
    rate_market_per_min: int
    forwarded_allow_ips: str
    # Hard cap on request bodies (review F1); oversize -> 413.
    max_request_body_bytes: int
    # Deployment hints.
    app_bind: str
    site_address: str
    caddy_tls: str

    # Fixed lifecycle constants (spec sections 5 and 6).
    online_window_s: int = 120          # heartbeat newer than this = online
    inactive_after_days: int = 7        # silence -> inactive
    archive_after_days: int = 30        # silence -> archived, key revoked
    cleanup_after_days: int = 90        # drop old commands and processed ops
    max_events_per_request: int = 100
    max_acks_per_request: int = 200
    max_commands_per_pull: int = 100
    max_price_reports: int = 50
    max_name_len: int = 60
    max_save_uid_len: int = 64
    op_id_max_len: int = 64
    register_max_len: int = 2048
    name_min_len: int = 1
    # Input dimension caps (review F1): bound every unbounded string/list so
    # one valid key cannot store megabytes verbatim or fan out huge loops.
    max_farms_per_heartbeat: int = 500
    max_version_len: int = 200
    max_invite_len: int = 200
    max_sku_len: int = 100        # also caps each farm export entry
    max_exports_per_farm: int = 20
    max_reason_len: int = 200
    max_note_len: int = 200
    max_type_len: int = 50
    max_prices_per_event: int = 50
    max_server_id_len: int = 64   # uuid hex form is 36 chars; slack for safety


def load_env() -> Env:
    admin_token = os.environ.get("ADMIN_TOKEN", "")
    admin_password = os.environ.get("ADMIN_PASSWORD", "") or admin_token
    # Review M1: fail fast when no admin secret is configured at all. The
    # admin UI derives its session cookie from these secrets; with both
    # empty the old code fell back to a public literal, which let anyone
    # forge a valid admin session. Refuse to start instead.
    if not admin_token and not admin_password:
        raise RuntimeError(
            "ADMIN_TOKEN and ADMIN_PASSWORD are both empty: refusing to start. "
            "Set at least one of them in the environment (see .env.example)."
        )
    # Review N7: warn (do not fail) when a secret is still the example
    # placeholder from .env.example.
    for name, value in (("ADMIN_TOKEN", admin_token), ("ADMIN_PASSWORD", admin_password)):
        if value in _PLACEHOLDER_SECRETS:
            logger.warning(
                "%s is still the example placeholder from .env.example; "
                "set a real secret before exposing this server",
                name,
            )
    return Env(
        admin_token=admin_token,
        admin_password=admin_password,
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://crossmarket:crossmarket@localhost:5432/crossmarket"
        ),
        test_mode=_env_bool("TEST_MODE", False),
        order_ttl_s=_env_int("ORDER_TTL_S", 120),
        cmd_retry_s=_env_int("CMD_RETRY_S", 30),
        max_active_lots=_env_int("MAX_ACTIVE_LOTS", 20),
        daily_turnover_c=_env_int("DAILY_TURNOVER_C", 50_000_000),
        new_farm_cooldown_s=_env_int("NEW_FARM_COOLDOWN_S", 0),
        allow_same_server=_env_bool("ALLOW_SAME_SERVER", False),
        sweep_interval_s=_env_int("SWEEP_INTERVAL_S", 60),
        rate_register_per_hour=_env_int("RATE_REGISTER_PER_HOUR", 30),
        rate_authfail_per_min=_env_int("RATE_AUTHFAIL_PER_MIN", 30),
        rate_server_per_min=_env_int("RATE_SERVER_PER_MIN", 600),
        rate_login_fails_per_15min=_env_int("RATE_LOGIN_FAILS_PER_15MIN", 8),
        rate_market_per_min=_env_int("RATE_MARKET_PER_MIN", 120),
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        max_request_body_bytes=_env_int("MAX_REQUEST_BODY_BYTES", 2 * 1024 * 1024),
        app_bind=os.environ.get("APP_BIND", "0.0.0.0"),
        site_address=os.environ.get("SITE_ADDRESS", "localhost"),
        caddy_tls=os.environ.get("CADDY_TLS", "internal"),
    )


ENV = load_env()