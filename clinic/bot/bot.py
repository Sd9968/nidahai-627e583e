"""NidahAI — bilingual (Arabic Gulf + English) appointment voice agent.

Latency notes
-------------
True <300ms speech-end → first-audio is NOT achievable on Twilio PSTN with
Bedrock Sonnet + Polly batch + ngrok. Your measured Bedrock TTFB alone was ~1.1s.

This file is tuned for the lowest practical latency on the current stack
(~600–1200ms on phone after optimizations). For a real <300ms budget you must
switch transport (WebRTC), STT (Deepgram/Assembly), LLM (Haiku/Flash/Groq),
and streaming TTS (Cartesia/Aura) — see LATENCY_MODE env and README.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import threading
import time
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from loguru import logger
from pipecat.audio.vad.silero import SileroVADAnalyzer
from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.frames.frames import (
    AudioRawFrame,
    InputAudioRawFrame,
    LLMRunFrame,
    InterruptionFrame,
    OutputAudioRawFrame,
    TTSSpeakFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.runner import PipelineRunner
from pipecat.pipeline.task import PipelineParams, PipelineTask
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.runner.types import RunnerArguments
from pipecat.runner.utils import create_transport, parse_telephony_websocket
from pipecat.serializers import twilio as twilio_serializer
from pipecat.serializers.twilio import TwilioFrameSerializer
from pipecat.services.tts_service import TextAggregationMode
from pipecat.transports.base_transport import BaseTransport, TransportParams
from pipecat.transports.websocket import fastapi as fastapi_ws
from pipecat.transports.websocket.fastapi import FastAPIWebsocketParams

# Load this service's configuration before modules read environment settings.
# Explicit process/container variables take precedence over the local file.
load_dotenv(Path(__file__).resolve().parents[1] / ".env", override=False)
# Pipecat also calls load_dotenv; keep it from loading an unrelated ancestor file.
os.environ["PYTHON_DOTENV_DISABLED"] = "1"

from call_logger import CallSession, CallTurnProbe
from instructions import PRODUCT, WELCOME, build_greeting, build_system_prompt
from greeting_audio import RATE, load_greeting
from gemini_voice import build_gemini, gemini_enabled
from language_gate import CallState, LanguageGate
from messaging import call_is_live
from safety import SafetyProcessor
from stt_router import build_stt
from tools import clinic_facts, register_tools
from tts_router import build_tts


CLINIC_ID = os.getenv("CLINIC_ID", "")
# "fast" = Haiku + aggressive VAD + short replies
LATENCY_MODE = os.getenv("LATENCY_MODE", "fast").lower().strip()


def _build_llm():
    """Prefer a small fast model for voice TTFB; override via BEDROCK_MODEL_ID."""
    use_bedrock = os.getenv("USE_BEDROCK", "false").lower() == "true"
    # Haiku is ~3–5× faster TTFB than Sonnet — required for voice
    default_model = (
        "global.anthropic.claude-haiku-4-5-20251001"
        if LATENCY_MODE == "fast"
        else "global.anthropic.claude-sonnet-4-6"
    )
    model = os.getenv("BEDROCK_MODEL_ID", default_model)
    # Must leave room for a tool call after the spoken sentence: at 80 the call was
    # cut off, so the bot said "let me check" and never did. The prompt keeps it brief.
    max_tokens = int(os.getenv("LLM_MAX_TOKENS", "400"))
    temperature = float(os.getenv("LLM_TEMPERATURE", "0.2"))

    if use_bedrock:
        from pipecat.services.aws.llm import AWSBedrockLLMService

        # Bedrock "optimized" latency mode is NOT supported for every model/region
        # (e.g. Haiku 4.5 in ap-south-1 → ConverseStream ValidationException). Default
        # to "standard"; opt in with BEDROCK_LATENCY=optimized only where supported.
        bedrock_latency = os.getenv("BEDROCK_LATENCY", "standard").lower().strip()
        settings = AWSBedrockLLMService.Settings(
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        if bedrock_latency == "optimized":
            settings.latency = "optimized"
        logger.info(
            f"LLM: Bedrock {model} max_tokens={max_tokens} "
            f"latency={bedrock_latency} (latency_mode={LATENCY_MODE})"
        )
        return AWSBedrockLLMService(
            aws_access_key=os.getenv("AWS_ACCESS_KEY_ID"),
            aws_secret_key=os.getenv("AWS_SECRET_ACCESS_KEY"),
            aws_region=os.getenv("AWS_REGION", "ap-south-1"),
            settings=settings,
        )

    from pipecat.services.anthropic.llm import AnthropicLLMService

    # Direct Anthropic often beats Bedrock TTFB from India
    anthropic_model = os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001")
    logger.info(f"LLM: Anthropic {anthropic_model} max_tokens={max_tokens}")
    return AnthropicLLMService(
        api_key=os.getenv("ANTHROPIC_API_KEY"),
        settings=AnthropicLLMService.Settings(
            model=anthropic_model,
            temperature=temperature,
            max_tokens=max_tokens,
        ),
    )


def _vad() -> SileroVADAnalyzer:
    # Slightly longer stop window so turn-end + STT final align better
    stop = float(os.getenv("VAD_STOP_SECS", "0.2" if LATENCY_MODE == "fast" else "0.25"))
    start = float(os.getenv("VAD_START_SECS", "0.1"))
    return SileroVADAnalyzer(params=VADParams(start_secs=start, stop_secs=stop))


_facts: dict[str, Any] = {"text": "", "at": 0.0}
FACTS_MAX_AGE = 300  # seconds; slots and bookings are always checked live


def _refresh_facts() -> str:
    try:
        _facts.update(text=clinic_facts(CLINIC_ID), at=time.monotonic())
    except Exception as exc:  # the lookup tools still work without it
        logger.warning(f"Could not load the clinic facts: {exc}")
    return _facts["text"]


async def _load_roster() -> str:
    """Clinic facts for the prompt. Answers at once and refreshes in the background."""
    if not _facts["text"]:
        return await asyncio.to_thread(_refresh_facts)
    if time.monotonic() - _facts["at"] > FACTS_MAX_AGE:
        threading.Thread(target=_refresh_facts, daemon=True).start()
    return _facts["text"]


# Load once at startup so the first caller does not wait for it.
threading.Thread(target=_refresh_facts, daemon=True).start()


async def run_gemini_bot(transport, runner_args, chosen_lang, from_number, call_sid):
    """Speech-to-speech call: Gemini replaces the STT, LLM, and TTS stages."""
    hd = (call_sid or "").startswith(HD_PREFIX)
    lang = chosen_lang or "en"
    clip = load_greeting(lang, WELCOME[lang])
    instruction = build_system_prompt(multilingual=True) + await _load_roster()
    if clip:
        instruction += (
            "\n\n# Already said\n\nThe caller has just heard you say this opening, so do not "
            f"greet or repeat the recording notice:\n{WELCOME[lang]}"
        )
    llm = build_gemini(instruction, chosen_lang, greet_live=not clip)
    call_session = CallSession(
        clinic_id=CLINIC_ID, twilio_call_sid=call_sid, from_number=from_number
    )
    tools = register_tools(
        llm,
        clinic_id=CLINIC_ID,
        caller_number=from_number,
        call_sid=call_sid,
        call=call_session,
    )
    llm.record = call_session.record
    output = transport.output()
    if isinstance(output, _SendAheadOutput):
        output.record = output.serializer.record = call_session.record
    opening = (
        "[Call connected. The caller has not spoken yet. Open the call yourself by saying exactly "
        "the following, word for word, including the notice that the call may be recorded, then "
        f"stop and listen.]\n{WELCOME[chosen_lang or 'en']}"
    )
    context = LLMContext(
        messages=[] if clip else [{"role": "user", "content": opening}], tools=tools
    )
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(context)
    task = PipelineTask(
        Pipeline(
            [
                transport.input(),
                user_aggregator,
                # Gemini sends caller transcripts upstream and the aggregator consumes them.
                CallTurnProbe(call_session, mode="user"),
                llm,
                CallTurnProbe(call_session, mode="ai"),
                transport.output(),
                assistant_aggregator,
            ]
        ),
        params=PipelineParams(
            audio_in_sample_rate=HD_IN_RATE if hd else 8000,
            audio_out_sample_rate=HD_OUT_RATE if hd else 8000,
            enable_metrics=True,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        if clip:
            # Plays to the end even if the caller talks: it carries the recording notice.
            await task.queue_frames(
                [OutputAudioRawFrame(audio=clip, sample_rate=RATE, num_channels=1), LLMRunFrame()]
            )
            await call_session.start()
            await call_session.log_turn("ai", WELCOME[lang])
            return
        await call_session.start()
        await task.queue_frames([LLMRunFrame()])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        await call_session.finish()
        await task.cancel()

    try:
        await PipelineRunner(handle_sigint=getattr(runner_args, "handle_sigint", True)).run(task)
    finally:
        await call_session.finish()  # also when the bot hangs up first
        await call_session.save_record()


async def run_bot(transport: BaseTransport, runner_args: RunnerArguments):
    logger.info(f"Starting {PRODUCT} bot (clinic={CLINIC_ID or 'unset'} latency={LATENCY_MODE})")

    # Call identity (needed before building tools so the WhatsApp confirmation can
    # go to the caller's own number / caller ID).
    call_data = getattr(runner_args, "call_data", None)
    twilio_sid = getattr(call_data, "call_id", None) if call_data else None
    from_number = getattr(call_data, "from_number", None) if call_data else None
    logger.info(f"Call context: sid={twilio_sid} from={from_number or '(resolve via Twilio)'}")

    # Set by the website from its own language switch; phone callers have none.
    chosen_lang = (getattr(call_data, "body", None) or {}).get("language")
    if chosen_lang not in ("ar", "en"):
        chosen_lang = None

    if gemini_enabled():
        await run_gemini_bot(transport, runner_args, chosen_lang, from_number, twilio_sid)
        return

    stt = build_stt(chosen_lang)
    llm = _build_llm()
    # SENTENCE mode: buffer a full sentence, then synthesize it in one Polly call.
    # Polly is a batch synthesizer, so TOKEN mode calls it per word and the speech
    # comes out choppy ("I ... am ... good"). SENTENCE gives natural prosody for a
    # small (~200-300ms) first-audio cost. Override with TTS_AGGREGATION=token.
    _agg = (
        TextAggregationMode.TOKEN
        if os.getenv("TTS_AGGREGATION", "sentence").lower().strip() == "token"
        else TextAggregationMode.SENTENCE
    )
    tts = build_tts(text_aggregation_mode=_agg)
    safety = SafetyProcessor()
    tools = register_tools(
        llm, clinic_id=CLINIC_ID, caller_number=from_number, call_sid=twilio_sid
    )

    # STT starts here to hear the language choice, then the gate re-points it at
    # whatever the caller picks (Transcribe accepts ar-AE at Twilio's 8 kHz).
    default_lang = chosen_lang or os.getenv("STT_DEFAULT_LANG", "en").lower().strip()
    if default_lang not in ("ar", "en"):
        default_lang = "en"
    call_state = CallState(language=chosen_lang, selected=chosen_lang is not None)
    language_gate = LanguageGate(state=call_state, stt=stt, initial_lang=default_lang)

    call_session = CallSession(
        clinic_id=CLINIC_ID,
        twilio_call_sid=twilio_sid,
        from_number=from_number,
    )
    user_probe = CallTurnProbe(call_session, mode="user")
    ai_probe = CallTurnProbe(call_session, mode="ai")

    roster = await _load_roster()

    # Built per call so the date, time and time-of-day greeting are current.
    # default_lang is what STT is listening in — the prompt and greeting must
    # use the same language or the bot invites speech it cannot recognise.
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": build_system_prompt() + roster},
    ]
    context = LLMContext(messages=messages, tools=tools)
    user_aggregator, assistant_aggregator = LLMContextAggregatorPair(
        context,
        user_params=LLMUserAggregatorParams(vad_analyzer=_vad()),
    )

    pipeline = Pipeline(
        [
            transport.input(),
            stt,
            language_gate,
            safety,
            user_probe,
            user_aggregator,
            llm,
            ai_probe,
            tts,
            transport.output(),
            assistant_aggregator,
        ]
    )

    task = PipelineTask(
        pipeline,
        params=PipelineParams(
            audio_in_sample_rate=8000,
            audio_out_sample_rate=8000,
            enable_metrics=True,
            enable_usage_metrics=True,
        ),
    )

    @transport.event_handler("on_client_connected")
    async def on_client_connected(transport, client):
        await call_session.start()
        # One short line in the STT's language: greet, name the clinic, disclose
        # recording, invite the caller to talk. No language menu.
        await task.queue_frames([TTSSpeakFrame(text=WELCOME[chosen_lang] if chosen_lang else build_greeting())])

    @transport.event_handler("on_client_disconnected")
    async def on_client_disconnected(transport, client):
        call_session.set_language(default_lang)
        await call_session.finish()
        await task.cancel()

    runner = PipelineRunner(handle_sigint=getattr(runner_args, "handle_sigint", True))
    await runner.run(task)


# Inbound WhatsApp replies from patients (Twilio posts here). Registered on the
# pipecat runner's FastAPI app, which is already public via the same ngrok tunnel.
# Point the Twilio WhatsApp sandbox "when a message comes in" webhook at:
#   https://<your-ngrok-domain>/whatsapp   (POST)
try:
    from fastapi import Request, Response
    from pipecat.runner.run import app as _runner_app

    from messaging import handle_inbound

    def _xml_escape(s: str) -> str:
        return (
            s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        )

    @_runner_app.post("/whatsapp")
    async def whatsapp_inbound(request: Request):  # noqa: D401
        form = await request.form()
        reply = await handle_inbound(form.get("From"), form.get("Body"))
        twiml = (
            "<?xml version='1.0' encoding='UTF-8'?>"
            f"<Response><Message>{_xml_escape(reply)}</Message></Response>"
        )
        return Response(content=twiml, media_type="application/xml")

    logger.info("Registered inbound WhatsApp webhook at POST /whatsapp")
except Exception as _exc:  # pragma: no cover - keep the bot up even if this fails
    logger.warning(f"Could not register /whatsapp route: {_exc}")


HD_PREFIX = "web-hd-"
HD_IN_RATE = 16000
HD_OUT_RATE = 24000


class _WebAwareTwilioSerializer(TwilioFrameSerializer):
    """Browser calls use the same audio protocol but have no Twilio call to hang up."""

    def __init__(self, stream_sid, call_sid=None, account_sid=None, auth_token=None, **kwargs):
        # Without the account token Twilio ends the call itself when the stream closes.
        if (call_sid or "").startswith("web-") or not auth_token:
            kwargs["params"] = TwilioFrameSerializer.InputParams(auto_hang_up=False)
        super().__init__(stream_sid, call_sid, account_sid, auth_token, **kwargs)
        # The website sends and plays 16-bit PCM instead of 8 kHz phone audio.
        self._hd = (call_sid or "").startswith(HD_PREFIX)
        self.record = None

    async def serialize(self, frame):
        if not (self._hd and isinstance(frame, AudioRawFrame)):
            return await super().serialize(frame)
        pcm = await self._output_resampler.resample(frame.audio, frame.sample_rate, HD_OUT_RATE)
        if not pcm:
            return None
        payload = base64.b64encode(pcm).decode()
        return json.dumps(
            {"event": "media", "streamSid": self._stream_sid, "media": {"payload": payload}}
        )

    async def deserialize(self, data):
        message = json.loads(data) if self._hd else {}
        if message.get("event") == "stall":  # the browser ran out of speech to play
            if self.record:
                self.record.add("problem", text="The voice paused: the internet was too slow")
            return None
        if message.get("event") != "media":
            return await super().deserialize(data)
        pcm = await self._input_resampler.resample(
            base64.b64decode(message["media"]["payload"]), HD_IN_RATE, self._sample_rate
        )
        if not pcm:
            return None
        return InputAudioRawFrame(audio=pcm, num_channels=1, sample_rate=self._sample_rate)


# create_transport looks this class up by name when each call connects.
twilio_serializer.TwilioFrameSerializer = _WebAwareTwilioSerializer

# How far ahead of playback speech is sent. Sending in exact real time leaves the
# caller nothing to play when the network stalls, which sounds like a broken voice.
SEND_AHEAD_SECS = 1.0


class _SendAheadOutput(fastapi_ws.FastAPIWebsocketOutputTransport):
    """`_next_send_time` holds when the audio sent so far will finish playing."""

    record = None  # the call's CallRecord, when one is kept

    @property
    def serializer(self):
        return self._params.serializer

    async def write_audio_frame(self, frame):
        if self.record:
            plays_at = max(self._next_send_time, time.monotonic())
            self.record.bot_audio(frame.audio, self.sample_rate, plays_at)
        return await super().write_audio_frame(frame)

    async def process_frame(self, frame, direction):
        if (
            self.record
            and isinstance(frame, InterruptionFrame)
            and self._next_send_time > time.monotonic()
        ):
            self.record.bot_cut_off()
        await super().process_frame(frame, direction)

    async def _write_audio_sleep(self):
        now = time.monotonic()
        self._next_send_time = max(self._next_send_time, now) + self._send_interval
        await asyncio.sleep(max(0, self._next_send_time - now - SEND_AHEAD_SECS))

    async def stop(self, frame):
        # Let the caller hear the end of the goodbye before the line closes.
        await asyncio.sleep(max(0, self._next_send_time - time.monotonic()))
        await super().stop(frame)


fastapi_ws.FastAPIWebsocketOutputTransport = _SendAheadOutput


async def _call_allowed(runner_args: RunnerArguments) -> bool:
    """Calls through Twilio's public path must be live calls in our own account.

    Caddy sets x-call-route itself, so a caller cannot choose it.
    """
    websocket = getattr(runner_args, "websocket", None)
    route = websocket.headers.get("x-call-route") if websocket else None
    if route is None:  # reached directly on this machine
        return True
    try:
        _, data = await asyncio.wait_for(parse_telephony_websocket(websocket), 10)
        sid = data.get("call_id") or ""
        if route == "web":
            allowed = sid.startswith("web-")
        else:
            allowed = bool(re.fullmatch(r"CA[0-9a-f]{32}", sid)) and await asyncio.wait_for(
                asyncio.to_thread(call_is_live, sid), 8
            )
    except Exception as e:
        logger.warning(f"Could not check a {route} call: {type(e).__name__}")
        allowed = False
    if not allowed:
        logger.warning(f"Refused a {route} call that could not be verified")
        await websocket.close(code=1008)
    return allowed


async def bot(runner_args: RunnerArguments):
    if not await _call_allowed(runner_args):
        return
    vad = _vad()
    transport_params = {
        "twilio": lambda: FastAPIWebsocketParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            vad_analyzer=vad,
        ),
        # SmallWebRTC playground needs TransportParams (not FastAPIWebsocketParams).
        "webrtc": lambda: TransportParams(
            audio_in_enabled=True,
            audio_out_enabled=True,
            vad_analyzer=vad,
        ),
    }
    transport = await create_transport(runner_args, transport_params)
    await run_bot(transport, runner_args)


if __name__ == "__main__":
    from pipecat.runner.run import main

    main()
