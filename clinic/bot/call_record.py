"""A readable record of each call: what was said, understood, looked up, and heard.

Each call gets a private folder on the server: index.html to read, audio.wav (caller
on the left, bot on the right), and record.json. Nothing here is served on the web.
Folders older than CALL_RECORD_DAYS are removed.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import time
import wave
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger

from language import NAMES, written_language

ROOT = Path(os.getenv("CALL_RECORDS_DIR", "/calls"))
KEEP_DAYS = int(os.getenv("CALL_RECORD_DAYS", "30"))
RATE = 16000
MAX_SECS = 1800
_FOLDER = re.compile(r"\d{4}-\d{2}-\d{2}")


def _clock(secs: float) -> str:
    return f"{int(secs) // 60}:{int(secs) % 60:02d}"


class CallRecord:
    def __init__(self, sid: str | None):
        self.sid = sid or "unknown"
        self.enabled = ROOT.is_dir() and os.access(ROOT, os.W_OK)
        self.started = datetime.now(ZoneInfo(os.getenv("CLINIC_TZ", "Asia/Riyadh")))
        self._t0 = time.monotonic()
        self.events: list[dict[str, Any]] = []
        self._caller = bytearray()
        self._bot = bytearray()
        self._caller_rate = self._bot_rate = RATE
        self._saved = False
        self.dollars = 0.0
        self.usage: list[dict[str, Any]] = []

    def add(self, kind: str, **data: Any) -> None:
        self.events.append({"at": round(time.monotonic() - self._t0, 1), "kind": kind, **data})

    def said(self, speaker: str, text: str, language: str | None) -> None:
        self.add("said", speaker=speaker, text=text, language=language)
        if speaker == "ai" and language:
            used = written_language(text)
            if used and used != language:
                self.add("problem", text=f"Replied in {NAMES.get(used, 'mixed languages')} "
                         f"while the caller was speaking {NAMES[language]}")

    def spent(self, dollars: float, counts: dict[str, Any]) -> None:
        self.dollars += dollars
        self.usage.append({"at": round(time.monotonic() - self._t0, 1), **counts})

    def caller_audio(self, pcm: bytes, rate: int) -> None:
        self._put(self._caller, pcm, rate, time.monotonic() - len(pcm) / 2 / rate)
        self._caller_rate = rate

    def bot_audio(self, pcm: bytes, rate: int, plays_at: float) -> None:
        self._put(self._bot, pcm, rate, plays_at)
        self._bot_rate = rate

    def bot_cut_off(self) -> None:
        """The caller interrupted: drop speech that was sent but never heard."""
        del self._bot[self._offset(self._bot_rate, time.monotonic()) :]
        self.add("note", text="Caller interrupted the bot")

    def _offset(self, rate: int, at: float) -> int:
        return max(0, int((at - self._t0) * rate)) * 2

    def _put(self, track: bytearray, pcm: bytes, rate: int, at: float) -> None:
        start = self._offset(rate, at)
        if not self.enabled or start > MAX_SECS * rate * 2:
            return
        if start - len(track) > rate // 5:  # more than 0.1 s late is a real silence
            track.extend(bytes(start - len(track)))
        track.extend(pcm)

    def save(self, language: str | None, outcome: str) -> None:
        """Write the folder. Blocking; run it in a thread."""
        if not self.enabled or self._saved:
            return
        self._saved = True
        try:
            name = f"{self.started:%H-%M-%S}_{language or 'none'}_{self.sid[-6:]}"
            folder = ROOT / f"{self.started:%Y-%m-%d}" / re.sub(r"[^\w-]", "", name)
            folder.mkdir(parents=True, exist_ok=True)
            details = {
                "call_id": self.sid,
                "started": self.started.isoformat(timespec="seconds"),
                "seconds": round(time.monotonic() - self._t0),
                "language": language,
                "outcome": outcome,
                "voice_cost_usd": round(self.dollars, 5),
                "voice_cost_usd_per_minute": round(
                    self.dollars * 60 / max(1, time.monotonic() - self._t0), 5
                ),
                "usage": self.usage,
                "events": sorted(self.events, key=lambda e: e["at"]),
            }
            text = json.dumps(details, ensure_ascii=False, indent=1, default=str)
            (folder / "record.json").write_text(text, encoding="utf-8")
            self._write_audio(folder / "audio.wav")
            (folder / "index.html").write_text(_page(details), encoding="utf-8")
            _remove_old()
            _write_list()
            logger.info(f"Call record saved: {folder.name}")
        except Exception as e:
            logger.warning(f"Call record not saved: {type(e).__name__}: {e}")

    def _write_audio(self, path: Path) -> None:
        import numpy as np
        import soxr

        tracks = []
        for data, rate in ((self._caller, self._caller_rate), (self._bot, self._bot_rate)):
            pcm = np.frombuffer(bytes(data[: len(data) // 2 * 2]), dtype=np.int16)
            tracks.append(soxr.resample(pcm, rate, RATE) if rate != RATE and len(pcm) else pcm)
        both = np.zeros((max(map(len, tracks)), 2), dtype=np.int16)
        for i, track in enumerate(tracks):
            both[: len(track), i] = track
        with wave.open(str(path), "wb") as out:
            out.setnchannels(2)
            out.setsampwidth(2)
            out.setframerate(RATE)
            out.writeframes(both.tobytes())


def _remove_old() -> None:
    oldest = f"{datetime.now() - timedelta(days=KEEP_DAYS):%Y-%m-%d}"
    for day in ROOT.iterdir():
        if day.is_dir() and _FOLDER.fullmatch(day.name) and day.name < oldest:
            shutil.rmtree(day, ignore_errors=True)


def _write_list() -> None:
    """ROOT/index.html: every kept call, newest first."""
    rows = []
    for path in sorted(ROOT.glob("*/*/record.json"), reverse=True):
        try:
            call = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        said = [e["text"] for e in call["events"] if e.get("speaker") == "patient"]
        problems = sum(e["kind"] == "problem" for e in call["events"])
        link = html.escape(path.parent.relative_to(ROOT).as_posix())
        cells = (
            f'<a href="{link}/index.html">{html.escape(call["started"][:16].replace("T", " "))}</a>',
            html.escape(NAMES.get(call["language"], "not clear")),
            _clock(call["seconds"]),
            str(problems or ""),
            f'<span dir="auto">{html.escape((said or ["(said nothing)"])[0][:80])}</span>',
        )
        rows.append("<tr>" + "".join(f"<td>{c}</td>" for c in cells) + "</tr>")
    (ROOT / "index.html").write_text(
        """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>NidahAI calls</title>
<style>body{font:16px/1.5 system-ui;max-width:900px;margin:2rem auto;padding:0 1rem;color:#1c1c1c;background:#fff}
table{width:100%;border-collapse:collapse}td,th{text-align:left;padding:.5rem;border-bottom:1px solid #ddd}</style>
<h1>Calls</h1><table><tr><th>When (Riyadh)<th>Language<th>Length<th>Problems<th>First thing said</tr>"""
        + "".join(rows)
        + "</table></html>",
        encoding="utf-8",
    )


def _page(call: dict[str, Any]) -> str:
    esc = lambda v: html.escape(str(v))  # noqa: E731
    rows = []
    for e in call["events"]:
        kind = e["kind"]
        if kind == "said":
            who = {"patient": "Caller", "ai": "Bot"}.get(e["speaker"], "System")
            body, css = f'<p dir="auto">{esc(e["text"])}</p>', e["speaker"]
        elif kind == "tool":
            who, css = "Lookup", "tool"
            body = (
                f'<details><summary>{esc(e["name"])} ({esc(e["ms"])} ms)</summary><pre>'
                f'asked: {esc(json.dumps(e["asked"], ensure_ascii=False, default=str))}\n'
                f'answer: {esc(json.dumps(e["answer"], ensure_ascii=False, default=str))}</pre></details>'
            )
        else:
            who, css, body = kind.capitalize(), kind, f'<p>{esc(e["text"])}</p>'
        rows.append(f'<li class="{css}"><b>{who}</b><time>{_clock(e["at"])}</time>{body}</li>')
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Call {esc(call["started"])}</title>
<style>body{{font:16px/1.5 system-ui;max-width:760px;margin:2rem auto;padding:0 1rem;color:#1c1c1c;background:#fff}}
ul{{list-style:none;padding:0}}li{{margin:.5rem 0;padding:.6rem .9rem;border-radius:8px;background:#f1f1ef}}
li.ai{{background:#e7effb}}li.problem{{background:#fde8e4}}li.tool,li.note{{background:none;color:#555;padding-block:.1rem}}
time{{float:right;color:#666;font-size:.85em}}p{{margin:.2rem 0}}pre{{white-space:pre-wrap;overflow-wrap:anywhere}}audio{{width:100%}}</style>
<h1>Call on {esc(call["started"][:16].replace("T", " at "))}</h1>
<p>Language: {esc(NAMES.get(call["language"], "not clear"))} · Length: {_clock(call["seconds"])} · Result: {esc(call["outcome"])}
· Voice cost: about US${call["voice_cost_usd"]:.3f} (US${call["voice_cost_usd_per_minute"]:.3f} a minute)</p>
<audio controls src="audio.wav"></audio><p>Caller on the left, bot on the right.</p>
<ul>{"".join(rows)}</ul></html>"""
