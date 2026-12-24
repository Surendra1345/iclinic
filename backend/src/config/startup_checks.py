"""Checks of the configuration at start-up. They only warn: a missing optional setting must not take the site down."""
import logging
from typing import List

from src.config.settings import Settings, settings as default_settings

logger = logging.getLogger(__name__)

MIN_SECRET_LENGTH = 32
MIN_PASSWORD_LENGTH = 10


def configuration_warnings(cfg: Settings = default_settings) -> List[str]:
    """Plain-language problems with the current settings, most serious first."""
    production = cfg.APP_ENV.lower() == "production"
    warnings: List[str] = []

    if production:
        if len(cfg.AUTH_SECRET) < MIN_SECRET_LENGTH:
            warnings.append(
                f"AUTH_SECRET is missing or shorter than {MIN_SECRET_LENGTH} characters. Front desk logins will stop working "
                "after every restart and cannot be shared between processes. Generate one with: openssl rand -base64 32"
            )
        if not cfg.TWILIO_AUTH_TOKEN:
            warnings.append("TWILIO_AUTH_TOKEN is not set, so Twilio webhooks cannot be verified and are refused.")
        if cfg.OUTBOUND_CALL_REQUIRE_ALLOWLIST and not cfg.OUTBOUND_CALL_ALLOWED_NUMBERS.strip():
            warnings.append(
                "OUTBOUND_CALL_ALLOWED_NUMBERS is empty, so no outbound call can be started. List the numbers the clinic may call."
            )
        if "*" in [origin.strip() for origin in cfg.CORS_ALLOWED_ORIGINS.split(",")]:
            warnings.append("CORS_ALLOWED_ORIGINS allows every website to call the API. List only your own address.")
        if not (cfg.DATABASE_URL or "").strip():
            warnings.append("DATABASE_URL is not set.")

    if not cfg.FRONTDESK_EMAIL or not cfg.FRONTDESK_PASSWORD:
        warnings.append("FRONTDESK_EMAIL or FRONTDESK_PASSWORD is not set, so nobody can log in to the front desk dashboard.")
    elif len(cfg.FRONTDESK_PASSWORD) < MIN_PASSWORD_LENGTH:
        warnings.append(f"FRONTDESK_PASSWORD is shorter than {MIN_PASSWORD_LENGTH} characters. Choose a stronger one.")

    if not (cfg.GEMINI_API_KEY or cfg.GROQ_API_KEY):
        warnings.append("Neither GEMINI_API_KEY nor GROQ_API_KEY is set, so the chat and voice assistant cannot answer.")
    if not all((cfg.SMTP_HOST, cfg.SMTP_USERNAME, cfg.SMTP_PASSWORD, cfg.SMTP_FROM_EMAIL)):
        warnings.append("SMTP settings are incomplete, so confirmation emails and front desk alerts will not be sent.")
    return warnings


def log_configuration_warnings(cfg: Settings = default_settings) -> None:
    for message in configuration_warnings(cfg):
        logger.warning("Configuration: %s", message)
