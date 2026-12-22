"""Gemini Live: one model that hears and speaks, in any language the caller uses.

Selected with VOICE_ENGINE=gemini. The default engine is still AWS
Transcribe -> Claude -> Polly, which only handles Arabic and English.
"""

from __future__ import annotations

import os

from loguru import logger
from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService, GeminiVADParams
from pipecat.transcriptions.language import Language


def gemini_enabled() -> bool:
    if os.getenv("VOICE_ENGINE", "aws").lower().strip() != "gemini":
        return False
    if not os.getenv("GEMINI_API_KEY"):
        logger.warning("VOICE_ENGINE=gemini but GEMINI_API_KEY is empty; using the AWS voice")
        return False
    return True


# US dollars per million tokens for gemini-live-1: (input, cached input, output).
PRICES = {"TEXT": (0.75, 0.0375, 4.50), "AUDIO": (3.00, 0.15, 12.00)}


def _by_kind(details) -> dict[str, int]:
    """Tokens per modality ("AUDIO", "TEXT")."""
    counts: dict[str, int] = {}
    for part in details or []:
        kind = getattr(part.modality, "value", str(part.modality))
        counts[kind] = counts.get(kind, 0) + (part.token_count or 0)
    return counts


def usage_cost(usage) -> tuple[float, dict]:
    """Estimated dollars for one usage report, and the counts behind it."""
    sent, cached, made = (
        _by_kind(usage.prompt_tokens_details),
        _by_kind(usage.cache_tokens_details),
        _by_kind(usage.response_tokens_details),
    )
    made["TEXT"] = made.get("TEXT", 0) + (usage.thoughts_token_count or 0)
    cost = 0.0
    for kind, (full, cheap, out) in PRICES.items():
        hit = min(cached.get(kind, 0), sent.get(kind, 0))
        cost += (sent.get(kind, 0) - hit) * full + hit * cheap + made.get(kind, 0) * out
    return cost / 1e6, {"sent": sent, "cached": cached, "made": made}


class ClinicGeminiLive(GeminiLiveLLMService):
    record = None  # the call's CallRecord, when one is kept

    async def _handle_msg_usage_metadata(self, message):
        if self.record and message.usage_metadata:
            self.record.spent(*usage_cost(message.usage_metadata))
        await super()._handle_msg_usage_metadata(message)

    # Tells the end_call tool that the model has already said goodbye itself.
    speaks_directly = True

    @property
    def _is_gemini_3(self) -> bool:
        # pipecat 1.5 recognises only "gemini-3" names; newer models follow 3.x rules.
        return "2.5" not in str(self._settings.model)

    def _get_history_config(self):
        return None  # gemini-live-1 rejects this field and closes the call


def build_gemini(
    system_instruction: str, lang: str | None, greet_live: bool = True
) -> ClinicGeminiLive:
    model = os.getenv("GEMINI_MODEL", "gemini-live-1")
    voice = os.getenv("GEMINI_VOICE", "Kore")
    logger.info(f"Voice engine: Gemini Live {model} voice={voice}")
    return ClinicGeminiLive(
        api_key=os.environ["GEMINI_API_KEY"],
        inference_on_context_initialization=greet_live,
        settings=ClinicGeminiLive.Settings(
            model=f"models/{model.removeprefix('models/')}",
            voice=voice,
            language=Language.AR if lang == "ar" else Language.EN_US,
            system_instruction=system_instruction,
            # Silence that ends the caller's turn. Google's default is about 800 ms;
            # below 500 ms it starts cutting people off mid-sentence.
            vad=GeminiVADParams(silence_duration_ms=int(os.getenv("GEMINI_SILENCE_MS", "700"))),
        ),
    )
