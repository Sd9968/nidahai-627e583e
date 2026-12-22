"""Pre-recorded greetings, so callers hear a voice at once while Gemini connects.

Clips are made in the same Gemini voice and named after their exact text and
voice. Changing either one means no clip matches, and the bot greets live again
until you run:  python greeting_audio.py
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import sys
import wave
from pathlib import Path

FOLDER = Path(__file__).parent / "greetings"
RATE = 24000


def clip_path(lang: str, text: str) -> Path:
    voice = os.getenv("GEMINI_VOICE", "Kore")
    return FOLDER / f"{lang}-{hashlib.sha256(f'{voice}|{text}'.encode()).hexdigest()[:10]}.wav"


def load_greeting(lang: str, text: str) -> bytes | None:
    """24 kHz mono PCM, or None if there is no clip for this exact text and voice."""
    path = clip_path(lang, text)
    if not path.exists():
        return None
    with wave.open(str(path)) as w:
        return w.readframes(w.getnframes())


async def _record(text: str) -> tuple[bytes, str]:
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
    model = os.getenv("GEMINI_MODEL", "gemini-live-1").removeprefix("models/")
    config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        output_audio_transcription=types.AudioTranscriptionConfig(),
        speech_config=types.SpeechConfig(
            voice_config=types.VoiceConfig(
                prebuilt_voice_config=types.PrebuiltVoiceConfig(
                    voice_name=os.getenv("GEMINI_VOICE", "Kore")
                )
            )
        ),
        system_instruction="You are a voice actor recording phone greetings for a clinic. You are "
        "given a script. Read the script aloud exactly, from its first word to its last, warmly "
        "and naturally like a friendly receptionist. Never answer the script or add anything.",
    )
    audio, said = bytearray(), ""
    async with client.aio.live.connect(model=f"models/{model}", config=config) as session:
        await session.send_realtime_input(text=f"Read this script aloud:\n{text}")
        async for message in session.receive():
            audio += message.data or b""
            content = message.server_content
            if content and content.output_transcription:
                said += content.output_transcription.text or ""
    return bytes(audio), said


def _words(text: str) -> list[str]:
    """Letters only: ignores punctuation and Arabic vowel marks."""
    return re.sub(r"[^\w\s]", "", re.sub(r"[\u064b-\u0652]", "", text)).lower().split()


async def main(folder: str) -> None:
    from instructions import WELCOME

    for lang, text in WELCOME.items():
        for _ in range(4):
            pcm, said = await _record(text)
            if _words(said) == _words(text):
                break
        else:
            print(f"{lang}: no exact take, nothing saved. Last one said: {said}")
            continue
        out = Path(folder) / clip_path(lang, text).name
        with wave.open(str(out), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(RATE)
            w.writeframes(pcm)
        print(f"{out.name}: {len(pcm) / 2 / RATE:.1f}s, said: {said}")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else str(FOLDER)))
