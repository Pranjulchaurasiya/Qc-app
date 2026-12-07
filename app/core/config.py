from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Garment QC Video Inspection"
    database_url: str = "sqlite:///./qc.db"
    # Connection pool per API / agent process (not used for in-memory SQLite). A check holds a connection only
    # for short reads / writes, never while the AI answers, so a small pool serves many vendors: 4 processes x
    # (5 + 10) handled 200 vendors at once and peaked at 21 PostgreSQL connections (load test 2026-12-02).
    # Rule: processes x (size + overflow) must stay below the database's max_connections (PostgreSQL default
    # 100, Supabase plans less - use its pooler URL); 4 x (10 + 20) = 120 failed with "too many clients".
    db_pool_size: int = 5
    db_max_overflow: int = 10
    db_pool_timeout: float = 30
    # Worker threads for blocking requests (photo checks wait for the AI in one). More threads = more checks at
    # once per API process; each waiting check uses little CPU.
    api_threads: int = 80
    db_schema: str = ""                 # PostgreSQL / Supabase only: schema for the QC tables, e.g. "qc"
    db_auto_migrate: bool = True        # apply database migrations at start-up (set false to run them by hand)
    # False = no login: the page picks a role (X-Role header) and acts as that demo user. Testing only!
    auth_enabled: bool = False
    # Browser origins allowed to call the API (comma-separated). "*" = all (testing); production: the SRM domains.
    cors_origins: str = "*"
    jwt_secret: str = "change-me"
    jwt_expire_minutes: int = 480
    storage_dir: str = "./storage"
    max_upload_mb: float = 10.0          # largest photo accepted (evidence frame or reference)
    max_image_pixels: int = 40_000_000   # larger images are refused before decoding (decompression bombs)

    ai_provider: str = "mock"  # "mock" | "claude" | "gemini"
    anthropic_api_key: str = ""        # read from .env here: the Anthropic SDK itself does not read .env
    anthropic_model: str = "claude-opus-5-5"
    gemini_api_key: str = ""           # AI_PROVIDER=gemini; read from .env, sent only in a request header
    gemini_model: str = "gemini-3.8-flash"   # chosen on real design-8040 photos (2026-12-01)
    gemini_max_output_tokens: int = 8192   # includes the model's thinking; stops runaway answers
    # Per AI call; a hung call must not block the inspection. 25 s x (1 + 1 retry) = ~50 s at worst - with 60 s and
    # 2 retries one photo waited 3 minutes (phone test 2026-12-07). A normal answer takes 5-20 s.
    ai_timeout_s: float = 25.0
    ai_max_retries: int = 1            # retries on network errors, timeouts, 429 and 5xx
    ai_confidence_threshold: float = 0.80
    # BRD section 10: add automated decisions only after validation against real inspections. While false,
    # an AI Pass / Fail is shown to QC as a suggestion (Manual Review). Rule-based results (barcode match,
    # Delta-E, measurements, counts, non-nominated supplier code) are not affected.
    ai_auto_decide: bool = False
    # Root cause + suggestion on the first failure (same AI call for AI checks, one background call for rule checks)
    ai_rca_enabled: bool = True
    # Anti-fraud, automatic (services/integrity.py): every capture is compared with the captures of other
    # inspections (reused photo) and, by the AI in the background, with the garment shown at check 1.
    integrity_check_enabled: bool = True
    # Also ask the vendor to keep the inspection's code on a slip in every photo. Off: it is extra work for
    # the vendor on every photo (user, 2026-12-05). Turn on only where a vendor is not trusted.
    session_code_required: bool = False
    # Geofence (services/geofence.py): the vendor's phone shares its location; each capture is compared with the
    # vendor's factory point. Radius in metres (the phone's own GPS accuracy is added); a fix older than
    # GEOFENCE_STALE_SECONDS counts as "not shared".
    geofence_enabled: bool = True
    geofence_radius_m: float = 300.0
    geofence_stale_seconds: int = 300
    # After the pilot, switch AI decisions on one check at a time, e.g. "2,3,5" (see the AI-vs-QC agreement report).
    ai_auto_decide_checks: str = ""
    # Pilot report: a check is "ready" for automatic decisions at this many QC-confirmed samples and agreement,
    # and only with no case where the system said Pass but QC said Fail.
    pilot_min_samples: int = 30
    pilot_min_agreement: float = 0.95

    color_delta_e_max: float = 3.0

    # Autopilot (senior-approved safe version): when QC is not available, a fully clean submitted inspection
    # is approved by the system after AUTOPILOT_WAIT_HOURS without QC action. Fail / Manual Review / critical
    # always wait for QC. Enable only after the pilot on real garments.
    # Escalation (BRD 4C): POST a message here when a critical check fails, e.g. a Teams / Slack incoming webhook.
    alert_webhook_url: str = ""
    # SRM label API (SRM PR #527): fetch a PO's TXT, barcode tag PDF and taffeta PDF by PO number. Read-only.
    # The key is the QC app's own key (SRM secret QC_APP_LABEL_KEY); keep it in .env only.
    srm_label_api_url: str = ""
    srm_label_api_key: str = ""
    srm_api_timeout_s: float = 90.0

    autopilot_enabled: bool = False
    autopilot_wait_hours: float = 24.0
    autopilot_check_minutes: float = 10.0

    livekit_url: str = ""
    livekit_api_key: str = ""
    livekit_api_secret: str = ""

    # Live agents: "embedded" = the API process runs them (dev / one server), "service" = run
    # `python -m app.agent.service` separately (production), "off" = only queue jobs.
    agent_runner: str = "embedded"
    # "tap" = the agent waits until the vendor taps Capture now (nothing is captured while they get ready -
    # no faces / rooms as evidence or sent to the AI); "auto" = it takes the sharpest frame a few seconds
    # after each instruction.
    agent_capture: str = "tap"
    # tap mode: seconds between the tap and the photo, so the vendor can put the phone down / hold the item up
    # (a photo taken at the tap shows a moving hand). A second tap during the countdown takes it at once.
    agent_capture_delay_s: float = 3
    # After "done" the agent stays in the call so a tap on a check (goto) can redo it; it leaves when the
    # inspection is submitted / decided or after this many seconds without a tap (frees the runner slot).
    agent_idle_after_done_s: float = 600
    agent_max_concurrent: int = 4       # agents one runner runs at the same time
    agent_stale_seconds: float = 60     # a runner silent this long is considered gone; its agents restart
    agent_max_attempts: int = 3         # restarts per job before it is marked failed
    agent_poll_seconds: float = 2

    # Background jobs (AI root cause, critical alerts) are kept in the database so a restart never loses them.
    # "embedded" = every API process also polls for due / left-over jobs; "off" = only the instant run after saving.
    job_runner: str = "embedded"
    job_poll_seconds: float = 15
    job_stale_seconds: float = 300      # "running" this long = its process died; run it again (> AI timeout x tries)
    job_max_attempts: int = 5
    job_retry_seconds: float = 30       # first retry after an error; doubles each time (max 1 h)

    log_level: str = "INFO"
    log_format: str = "text"             # "text" or "json" (one JSON object per line, for log collectors)

    seed_demo_data: bool = True


    @property
    def cors_origin_list(self) -> list[str]:
        origins = [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]
        return ["*"] if not origins or "*" in origins else origins


settings = Settings()
