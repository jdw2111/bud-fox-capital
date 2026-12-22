"""Typed runtime settings loaded from environment / .env."""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Database ---
    postgres_host: str = Field(default="127.0.0.1", alias="POSTGRES_HOST")
    postgres_port: int = Field(default=5432, alias="POSTGRES_PORT")
    postgres_db: str = Field(default="budfox", alias="POSTGRES_DB")
    postgres_user: str = Field(default="budfox", alias="POSTGRES_USER")
    postgres_password: str = Field(default="", alias="POSTGRES_PASSWORD")
    bfc_app_db_user: str = Field(default="budfox_app", alias="BFC_APP_DB_USER")
    bfc_app_db_password: str = Field(default="", alias="BFC_APP_DB_PASSWORD")

    # --- Redis ---
    redis_host: str = Field(default="127.0.0.1", alias="REDIS_HOST")
    redis_port: int = Field(default=6379, alias="REDIS_PORT")
    redis_password: str = Field(default="", alias="REDIS_PASSWORD")

    # --- Market & Alternative Data APIs ---
    massive_api_key: str = Field(default="", alias="MASSIVE_API_KEY")
    thetadata_username: str = Field(default="", alias="THETADATA_USERNAME")
    thetadata_password: str = Field(default="", alias="THETADATA_PASSWORD")
    thetadata_base_url: str = Field(default="http://127.0.0.1:25510", alias="THETADATA_BASE_URL")
    fmp_api_key: str = Field(default="", alias="FMP_API_KEY")
    massive_api_key: str = Field(default="", alias="MASSIVE_API_KEY")
    unusual_whales_api_key: str = Field(default="", alias="UNUSUAL_WHALES_API_KEY")
    ortex_api_key: str = Field(default="", alias="ORTEX_API_KEY")
    tiingo_api_key: str = Field(default="", alias="TIINGO_API_KEY")
    fred_api_key: str = Field(default="", alias="FRED_API_KEY")
    finnhub_api_key: str = Field(default="", alias="FINNHUB_API_KEY")
    sec_edgar_user_agent: str = Field(
        default="BudFoxCapital research@budfoxcapital.local",
        alias="SEC_EDGAR_USER_AGENT",
    )

    # --- LLM Providers (Google Gemini 4 + DeepSeek V4 + Qwen 4 via OpenRouter; zero OpenAI/Claude) ---
    openrouter_api_key: str = Field(default="", alias="OPENROUTER_API_KEY")
    openrouter_fast_model: str = Field(default="deepseek/deepseek-v4.1-flash-1214", alias="BFC_OPENROUTER_FAST_MODEL")
    openrouter_reasoning_model: str = Field(default="google/gemini-4-carbon", alias="BFC_OPENROUTER_REASONING_MODEL")

    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    openai_api_key: str = Field(default="", alias="OPENAI_API_KEY")
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")

    fast_model: str = Field(default="gemini-2.5-flash", alias="BFC_FAST_MODEL")
    reasoning_model: str = Field(default="gemini-2.5-pro", alias="BFC_REASONING_MODEL")
    fallback_model: str = Field(default="gemini-2.5-flash", alias="BFC_FALLBACK_MODEL")

    # --- Trigger & Token Guardrails ---
    max_daily_triggers_core: int = Field(default=20, alias="BFC_MAX_DAILY_TRIGGERS_CORE")
    max_daily_triggers_biotech: int = Field(default=10, alias="BFC_MAX_DAILY_TRIGGERS_BIOTECH")
    ticker_budget_tokens: int = Field(default=250_000, alias="BFC_TICKER_BUDGET_TOKENS")
    cold_debounce_rounds: int = Field(default=6, alias="BFC_COLD_DEBOUNCE_ROUNDS")
    cold_min_block_size: int = Field(default=2, alias="BFC_COLD_MIN_BLOCK_SIZE")

    # --- Telegram Ops, Email Digest, Alpaca Paper & Web Auth ---
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    resend_api_key: str = Field(default="", alias="RESEND_API_KEY")
    email_from: str = Field(default="Bud Fox Capital <briefing@budfox.capital>", alias="BFC_EMAIL_FROM")
    alpaca_api_key: str = Field(default="", alias="ALPACA_API_KEY")
    alpaca_api_secret: str = Field(default="", alias="ALPACA_API_SECRET")
    alpaca_base_url: str = Field(default="https://paper-api.alpaca.markets", alias="ALPACA_BASE_URL")
    alpaca_slot_1_model: str = Field(default="big3_options_050", alias="ALPACA_SLOT_1_MODEL")
    alpaca_api_key_2: str = Field(default="", alias="ALPACA_API_KEY_2")
    alpaca_api_secret_2: str = Field(default="", alias="ALPACA_API_SECRET_2")
    alpaca_slot_2_model: str = Field(default="manual", alias="ALPACA_SLOT_2_MODEL")
    alpaca_api_key_3: str = Field(default="", alias="ALPACA_API_KEY_3")
    alpaca_api_secret_3: str = Field(default="", alias="ALPACA_API_SECRET_3")
    alpaca_slot_3_model: str = Field(default="all_models", alias="ALPACA_SLOT_3_MODEL")

    # --- Interactive Brokers (IBKR) Headless Gateway Execution ---
    ibkr_enabled: bool = Field(default=False, alias="IBKR_ENABLED")
    ibkr_host: str = Field(default="ib-gateway", alias="IBKR_HOST")
    ibkr_port: int = Field(default=4002, alias="IBKR_PORT")  # 4002=Paper, 4001=Live
    ibkr_client_id: int = Field(default=101, alias="IBKR_CLIENT_ID")
    ibkr_trading_mode: str = Field(default="paper", alias="IBKR_TRADING_MODE")  # 'paper' | 'live'
    ibkr_live_trading_enabled: bool = Field(default=False, alias="IBKR_LIVE_TRADING_ENABLED")
    ibkr_account_id: str = Field(default="", alias="IBKR_ACCOUNT_ID")
    ibkr_max_order_usd: float = Field(default=25000.0, alias="IBKR_MAX_ORDER_USD")
    ibkr_max_daily_orders: int = Field(default=40, alias="IBKR_MAX_DAILY_ORDERS")

    public_domain: str = Field(default="bfcap.ai", alias="BFC_PUBLIC_DOMAIN")
    public_base_url: str = Field(default="", alias="BFC_PUBLIC_BASE_URL")
    google_client_id: str = Field(default="", alias="GOOGLE_CLIENT_ID")
    google_client_secret: str = Field(default="", alias="GOOGLE_CLIENT_SECRET")
    session_secret: str = Field(default="", alias="BFC_SESSION_SECRET")
    vault_key: str = Field(default="", alias="BFC_VAULT_KEY")
    bootstrap_admin_email: str = Field(default="", alias="BFC_ADMIN_EMAIL")
    enable_postmortem_prompt_injection: bool = Field(default=False, alias="BFC_POSTMORTEM_INJECTION")

    @property
    def admin_dsn(self) -> str:
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def app_dsn(self) -> str:
        user = self.bfc_app_db_user or self.postgres_user
        pwd = self.bfc_app_db_password or self.postgres_password
        return f"postgresql://{user}:{pwd}@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"


def load_settings() -> Settings:
    return Settings()
