import os
from dataclasses import dataclass
from math import isfinite
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
ORIGINS = ("http://localhost:5173", "http://127.0.0.1:5173")
LOCAL_HOSTS = ("localhost", "127.0.0.1", "[::1]")
TEN_MINUTE_LIVE_QUOTES_SEC = 600
PAPER_MIN_TRADE_ENV = "ASHARE_PAPER_MIN_REBALANCE_TRADE_RMB"
PAPER_MIN_DRIFT_ENV = "ASHARE_PAPER_MIN_REBALANCE_DRIFT_PCT"


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    shadow_dir: Path
    database: Path
    reports_dir: Path
    engine_lock: Path
    manifest: Path
    ops_lock: Path
    frontend_dist: Path
    cors_origins: tuple[str, ...] = ORIGINS
    api_read_only: bool = False
    allowed_hosts: tuple[str, ...] = LOCAL_HOSTS
    basic_auth_user: str = ""
    basic_auth_password: str = ""
    health_public: bool = False
    trust_proxy_headers: bool = False
    live_quotes_enabled: bool = False
    live_quotes_interval_sec: int = 20
    live_quotes_provider: str = "tencent_https"
    paper_rebalance_min_trade_rmb: float = 0.0
    paper_rebalance_min_drift_pct: float = 0.0

    def __post_init__(self):
        for name, value in ((PAPER_MIN_TRADE_ENV, self.paper_rebalance_min_trade_rmb),
                            (PAPER_MIN_DRIFT_ENV, self.paper_rebalance_min_drift_pct)):
            if not isfinite(value) or value < 0:
                raise ValueError(f"{name} must be finite and non-negative")

    @classmethod
    def from_env(cls):
        def path(key, default):
            return Path(os.environ.get(key, default)).resolve()

        def threshold(key):
            raw = os.environ.get(key, "0")
            try:
                return float(raw)
            except ValueError as exc:
                raise ValueError(f"{key} must be numeric") from exc

        shadow = path("PHASE7A_DIR", ROOT/"reports/phase7a_service_shadow")
        readonly = env_flag("PHASE7A_API_READ_ONLY") or env_flag("API_READ_ONLY")
        provider = os.getenv("PHASE12_LIVE_QUOTES_PROVIDER", "tencent_https")
        if provider not in ("tencent_https", "sina_https", "disabled"):
            provider = "disabled"
        try:
            interval = int(os.getenv("PHASE12_LIVE_QUOTES_INTERVAL", "20"))
        except ValueError:
            interval = 20
        return cls(
            shadow_dir=shadow,
            database=path("PHASE7A_DB", shadow/"shadow_v7a.sqlite3"),
            reports_dir=path("PHASE7A_REPORTS",ROOT/"reports"),
            engine_lock=path("PHASE7A_ENGINE_LOCK",ROOT/"engine_integrity.json"),
            manifest=path("PHASE7A_MANIFEST",shadow/"phase7a_manifest.json"),
            ops_lock=path("PHASE7A_OPS_LOCK",shadow/"ops"/"execution.lock"),
            frontend_dist=path("PHASE7A_FRONTEND_DIST",ROOT/"frontend/dist"),
            cors_origins=tuple(
                x.strip() for x in os.environ.get("PHASE7A_CORS_ORIGINS",",".join(ORIGINS)).split(",") if x.strip()
            ),
            api_read_only=readonly,
            allowed_hosts=tuple(
                host.strip().lower()
                for host in os.environ.get("PHASE7A_ALLOWED_HOSTS", ",".join(LOCAL_HOSTS)).split(",")
                if host.strip()
            ),
            basic_auth_user=os.environ.get("PHASE7A_BASIC_AUTH_USER", ""),
            basic_auth_password=os.environ.get("PHASE7A_BASIC_AUTH_PASS", ""),
            health_public=env_flag("PHASE7A_HEALTH_PUBLIC"),
            trust_proxy_headers=env_flag("PHASE7A_TRUST_PROXY_HEADERS"),
            live_quotes_enabled=not readonly and shadow == Path("/data/shadow") and Path("/.dockerenv").is_file()
                                and env_flag("PHASE12_DOCKER_INTERACTIVE")
                                and env_flag("PHASE12_LIVE_QUOTES") and provider != "disabled",
            live_quotes_interval_sec=max(10, min(TEN_MINUTE_LIVE_QUOTES_SEC, interval)),
            live_quotes_provider=provider,
            paper_rebalance_min_trade_rmb=threshold(PAPER_MIN_TRADE_ENV),
            paper_rebalance_min_drift_pct=threshold(PAPER_MIN_DRIFT_ENV),
        )
