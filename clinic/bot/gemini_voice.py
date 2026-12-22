"""Gemini Live: one model that hears and speaks, in any language the caller uses.

Selected with VOICE_ENGINE=gemini. The default engine is still AWS
Transcribe -> Claude -> Polly, which only handles Arabic and English.
"""

from __future__ import annotations

import os

from loguru import logger
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
from pipecat.transcriptions.language import Language


def gemini_enabled() -> bool:
    if os.getenv("VOICE_ENGINE", "aws").lower().strip() != "gemini":
        return False
    if not os.getenv("GEMINI_API_KEY"):
        logger.warning("VOICE_ENGINE=gemini but GEMINI_API_KEY is empty; using the AWS voice")
        return False
    return True


class ClinicGeminiLive(GeminiLiveLLMService):
    # Tells the end_call tool that the model has already said goodbye itself.
    speaks_directly = True

    @property
    def _is_gemini_3(self) -> bool:
        # pipecat 1.5 recognises only "gemini-3" names; newer models follow 3.x rules.
        return "2.5" not in str(self._settings.model)

    def _get_history_config(self):
        return None  # gemini-live-1 rejects this field and closes the call


def build_gemini(system_instruction: str, lang: str | None) -> ClinicGeminiLive:
    model = os.getenv("GEMINI_MODEL", "gemini-live-1")
    voice = os.getenv("GEMINI_VOICE", "Kore")
    logger.info(f"Voice engine: Gemini Live {model} voice={voice}")
    return ClinicGeminiLive(
        api_key=os.environ["GEMINI_API_KEY"],
        settings=ClinicGeminiLive.Settings(
            model=f"models/{model.removeprefix('models/')}",
            voice=voice,
            language=Language.AR if lang == "ar" else Language.EN_US,
            system_instruction=system_instruction,
        ),
    )
