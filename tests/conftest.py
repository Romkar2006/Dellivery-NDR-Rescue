"""Isolate pytest runs from local .env secrets and live service keys."""

import os

os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for _var in (
    "TMS_API_KEY",
    "OPS_API_KEY",
    "WHATSAPP_APP_SECRET",
    "WHATSAPP_SEND_URL",
    "WHATSAPP_ACCESS_TOKEN",
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "VOICE_WEBHOOK_URL",
):
    os.environ.pop(_var, None)
os.environ.setdefault("LLM_PROVIDER", "deterministic")
