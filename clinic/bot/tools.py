"""Deterministic appointment tools backed by Supabase."""

from __future__ import annotations

import functools
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from loguru import logger
from pipecat.adapters.schemas.function_schema import FunctionSchema
from pipecat.adapters.schemas.tools_schema import ToolsSchema
from pipecat.frames.frames import EndTaskFrame, FunctionCallResultProperties, TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.llm_service import FunctionCallParams

from language import NAMES
from phone import is_unfinished, parse_phone, read_back_line, sms_enabled, whatsapp_enabled

_supabase = None

# Clinic-local timezone. The LLM speaks local time (e.g. "4 PM" in Riyadh); we
# must anchor naive datetimes to this tz before storing or they are treated as
# UTC and the appointment shifts by the offset (was booking 3 hours late).
CLINIC_TZ = os.getenv("CLINIC_TZ", "Asia/Riyadh")


def clean_phone(raw: str | None) -> str | None:
    """Normalize a spoken/typed phone number toward E.164.

    Callers say numbers loosely and the model passes them through verbatim
    ("+91 9347086545", "0934-708 6545"). Stored unnormalized, they never match a
    lookup and Twilio rejects them ("not a valid phone number"), so strip every
    separator and keep a single leading '+'.
    """
    if not raw:
        return None
    s = re.sub(r"[^\d+]", "", str(raw))
    if not s:
        return None
    if s.startswith("00"):
        s = "+" + s[2:]
    s = "+" + s.lstrip("+").replace("+", "") if s.startswith("+") else s
    return s or None


def phone_tail(raw: str | None, n: int = 9) -> str:
    """Last n digits — the part that's stable across +91 / 0 / local spellings."""
    digits = re.sub(r"\D", "", str(raw or ""))
    return digits[-n:] if len(digits) >= n else digits


def _normalize_scheduled_at(value: str | None) -> str | None:
    """Attach the clinic timezone to a naive ISO datetime; pass through otherwise."""
    if not value:
        return value
    try:
        dt = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        logger.warning(f"book_appointment: unparseable scheduled_at {value!r}; storing as-is")
        return value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(CLINIC_TZ))
    return dt.isoformat()


def is_uuid(value: str | None) -> bool:
    try:
        uuid.UUID(value or "")
        return True
    except ValueError:
        return False


def resolve_patient_id(sb, clinic_id: str, value: str | None, phone: str | None) -> str | None:
    """Accept a real record id, or a spoken P#### code only if the phone matches it.

    The model sometimes invents a code; the phone check stops a booking landing on
    a stranger's record.
    """
    if not value:
        return None
    column = "id" if is_uuid(value) else "ref_code"
    query = sb.table("patients").select("id,phone_primary").eq(column, value.strip())
    found = _clinic_filter(query, clinic_id).limit(1).execute().data
    if not found:
        return None
    if column == "ref_code" and phone_tail(found[0]["phone_primary"]) != phone_tail(phone):
        return None
    return found[0]["id"]


def same_person(a: str | None, b: str | None) -> bool:
    """Whether two spoken names fit one person: "Saad" and "Syed Saad" do,
    "Syed Saad" and "Syed Musharraf" do not. Spelling may differ a little."""
    from difflib import SequenceMatcher

    short, long = sorted(((a or "").lower().split(), (b or "").lower().split()), key=len)
    return bool(short) and all(
        any(SequenceMatcher(None, w, other).ratio() >= 0.75 for other in long) for w in short
    )


def patient_for_booking(
    sb, clinic_id: str, patient_id: str | None, phone: str | None, name: str | None
) -> str | None:
    """The record for this person, or None when a new one is needed.

    Families share a phone, so a matching number alone must not put a booking
    under somebody else's name.
    """
    if not name:
        return patient_id
    query = sb.table("patients").select("id,name")
    if phone:
        query = query.eq("phone_primary", phone)
    elif patient_id:
        query = query.eq("id", patient_id)
    else:
        return None
    found = _clinic_filter(query, clinic_id).order("created_at", desc=True).execute().data or []
    matches = [p["id"] for p in found if same_person(p["name"], name)]
    if patient_id in matches:
        return patient_id
    if matches:
        return matches[0]
    # Without a phone a new record could never be reached, so keep the one they gave.
    return None if phone else patient_id


def never_silent(handler, call=None):
    """A failed tool must still answer the model, or the caller hears dead air.

    With `call`, the lookup is also recorded, and the answer names the language to
    reply in: tool data full of names and codes otherwise pulls the model into another.
    """

    @functools.wraps(handler)
    async def wrapped(params: FunctionCallParams):
        if call:
            began, answer = time.monotonic(), params.result_callback

            async def recorded(result, **kwargs):
                if call.language and isinstance(result, dict):
                    result = {**result, "reply_in": NAMES[call.language]}
                call.record.add(
                    "tool",
                    name=handler.__name__,
                    asked=dict(params.arguments or {}),
                    answer=result,
                    ms=round((time.monotonic() - began) * 1000),
                )
                await answer(result, **kwargs)

            params.result_callback = recorded
        try:
            await handler(params)
        except Exception as exc:
            logger.exception(f"Tool {handler.__name__} failed: {exc}")
            await params.result_callback(
                {
                    "ok": False,
                    "error": "system_error",
                    "message": "Nothing was saved. Apologise briefly, then try once more or offer a callback.",
                }
            )

    return wrapped


def resolve_doctor_id(sb, clinic_id: str, value: str | None) -> str | None:
    """The model often passes "Ahmed" or "Dr. Ahmed" where an id is expected."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return str(uuid.UUID(value))
    except ValueError:
        pass
    words = [
        w
        for w in re.sub(r"[^\w\s]", " ", value.lower()).split()
        if w not in ("dr", "doctor", "د", "دكتور", "دكتورة", "الدكتور", "الدكتورة")
    ]
    docs = _clinic_filter(sb.table("doctors").select("id,name_en,name_ar"), clinic_id)
    matches = [
        d["id"]
        for d in docs.eq("active", True).execute().data or []
        if words and all(w in f"{d['name_en']} {d['name_ar']}".lower() for w in words)
    ]
    return matches[0] if len(matches) == 1 else None


def doctor_roster(clinic_id: str) -> str:
    """Prompt section listing the real doctors, so the model never guesses at them."""
    sb = get_supabase()
    if not sb:
        return ""
    docs = _clinic_filter(
        sb.table("doctors").select(
            "id,name_en,name_ar,specialty,doctor_availability(day_of_week,start_time,end_time)"
        ),
        clinic_id,
    )
    lines = []
    for d in docs.eq("active", True).execute().data or []:
        days: dict[int, list[str]] = {}
        for a in d["doctor_availability"]:
            days.setdefault(a["day_of_week"], []).append(f"{a['start_time'][:5]}-{a['end_time'][:5]}")
        names = ("Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat")
        hours = "; ".join(f"{names[k]} {', '.join(sorted(v))}" for k, v in sorted(days.items()))
        lines.append(
            f"- {d['name_en']} / {d['name_ar']} | {d['specialty']} | doctor_id {d['id']} | {hours}"
        )
    if not lines:
        return ""
    return (
        "\n\n# Clinic doctors and weekly hours (Asia/Riyadh)\n\n"
        + "\n".join(lines)
        + "\n\nThis is the complete list. Pass the exact doctor_id to tools and never read it aloud. "
        "Still call get_available_slots to see which times are already booked."
    )


def clinic_facts(clinic_id: str) -> str:
    """Everything callers commonly ask about, so those answers need no lookup."""
    sb = get_supabase()
    if not sb:
        return ""
    rows = (
        sb.table("clinics")
        .select("name_en,name_ar,address_en,address_ar,city,working_hours")
        .eq("id", clinic_id)
        .limit(1)
        .execute()
        .data
    )
    if not rows:
        return doctor_roster(clinic_id)
    c = rows[0]
    hours = c.get("working_hours") or {}
    week = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
    opening = "; ".join(f"{d.title()} {hours.get(d) or 'closed'}" for d in week)
    return (
        "\n\n# Clinic facts\n\n"
        f"- Name: {c['name_en']} / {c['name_ar']}\n"
        f"- Address: {c['address_en']} / {c['address_ar']}\n"
        f"- Reception hours: {opening}\n"
        "- Appointments follow each doctor's own hours below, which can run later."
        + doctor_roster(clinic_id)
    )


def free_times(day: datetime, windows: list[dict], booked: list[str], visit: int) -> list[str]:
    """Exact bookable start times, so the model never has to work them out."""
    step = max(visit, 30)  # callers think in hours and half hours
    now = datetime.now(day.tzinfo)
    taken = [datetime.combine(day.date(), datetime.strptime(b, "%H:%M").time(), day.tzinfo) for b in booked]
    out = []
    for w in windows:
        t = datetime.combine(day.date(), datetime.fromisoformat(f"2000-01-01T{w['start_time']}").time(), day.tzinfo)
        end = datetime.combine(day.date(), datetime.fromisoformat(f"2000-01-01T{w['end_time']}").time(), day.tzinfo)
        while t < end:
            if t > now and all(abs((t - b).total_seconds()) >= visit * 60 for b in taken):
                out.append(t.strftime("%H:%M"))
            t += timedelta(minutes=step)
    return out


def slot_problem(sb, doctor_id: str | None, scheduled_at: str | None) -> str | None:
    """Why this doctor cannot be booked at this time, or None if the time is fine."""
    try:
        when = datetime.fromisoformat(scheduled_at or "").astimezone(ZoneInfo(CLINIC_TZ))
    except ValueError:
        return "Invalid date or time; use YYYY-MM-DDTHH:MM."
    if when <= datetime.now(timezone.utc):
        return "That time is in the past; offer a future time."
    if not doctor_id:
        return "doctor_id is required; take it from get_available_slots."
    windows = (
        sb.table("doctor_availability")
        .select("start_time,end_time")
        .eq("doctor_id", doctor_id)
        .eq("day_of_week", when.isoweekday() % 7)  # 0 = Sunday
        .execute()
        .data
        or []
    )
    clock = when.strftime("%H:%M:%S")
    if any(w["start_time"] <= clock < w["end_time"] for w in windows):
        return None
    hours = ", ".join(f"{w['start_time'][:5]}-{w['end_time'][:5]}" for w in windows)
    return f"The doctor's hours on {when:%A %Y-%m-%d}: {hours or 'not working'}. Offer another time."


def get_supabase():
    global _supabase
    if _supabase is not None:
        return _supabase
    url = os.getenv("SUPABASE_URL")
    key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
    if not url or not key:
        logger.warning("Supabase not configured — tools will return mock data")
        return None
    from supabase import create_client

    _supabase = create_client(url, key)
    return _supabase


def _clinic_filter(query, clinic_id: str):
    if clinic_id:
        return query.eq("clinic_id", clinic_id)
    return query


def register_tools(
    llm,
    clinic_id: str = "",
    caller_number: str | None = None,
    call_sid: str | None = None,
    call=None,
) -> ToolsSchema:
    """Build ToolsSchema and register handlers on the LLM.

    caller_number / call_sid identify the phone the patient is calling from, so the
    WhatsApp confirmation goes to the caller's own number (resolved via Twilio if the
    transport didn't provide it).
    """

    def _norm_ref(v: str | None) -> str:
        return (v or "").strip().upper().replace(" ", "").replace("-", "")

    def _resolve_appt_id(sb, args) -> str | None:
        """Appointment UUID from an explicit id or a spoken booking code (B####)."""
        if is_uuid(args.get("appointment_id")):
            return args.get("appointment_id")
        ref = _norm_ref(args.get("appointment_ref") or args.get("appointment_id"))
        if not ref:
            return None
        r = _clinic_filter(sb.table("appointments").select("id").eq("ref_code", ref), clinic_id)
        d = r.limit(1).execute().data
        return d[0]["id"] if d else None

    # Numbers the model has been told to say aloud. A wrong digit would send the
    # confirmation text to a stranger, so booking needs the number to be in here.
    read_back_phones: set[str] = set()
    final_checks: dict[tuple[str | None, str | None], float] = {}  # when each was asked

    def ask_read_back(number: str | None) -> dict[str, str]:
        if not number or number in read_back_phones:
            return {}
        read_back_phones.add(number)
        return {
            "do_this_next": "Say exactly this and nothing else, slowly: "
            f"\"{read_back_line(number, call.language if call else None)}\" If the caller answers with digits, that is a "
            "correction: search again with the corrected number. Do not book before they agree."
        }

    async def search_patient(params: FunctionCallParams):
        args = params.arguments or {}
        phone = (args.get("phone") or "").strip()
        patient_ref = _norm_ref(args.get("patient_ref"))
        read_back = ask_read_back(parse_phone(phone)) if phone and not caller_number else {}
        sb = get_supabase()
        if not sb:
            await params.result_callback(
                {"found": False, "reason": "supabase_not_configured", "phone": phone}
            )
            return
        q = sb.table("patients").select("id,name,phone_primary,ref_code")
        if patient_ref:
            q = q.eq("ref_code", patient_ref)
        else:
            # Match on the last digits, not the exact string: the caller may say
            # "9347086545", "+91 9347086545" or "0934 708 6545" for the number
            # stored as "+919347086545". An exact match misses all but one.
            tail = phone_tail(phone)
            if not tail:
                await params.result_callback({"found": False, "phone": phone or None})
                return
            q = q.ilike("phone_primary", f"%{tail}")
        q = _clinic_filter(q, clinic_id)
        res = q.order("created_at", desc=True).limit(1).execute()
        if res.data:
            await params.result_callback({"found": True, "patient": res.data[0], **read_back})
        elif phone and not patient_ref and is_unfinished(phone):
            await params.result_callback(
                {
                    "found": False,
                    "error": "number_unfinished",
                    "message": "The caller is still saying the number. Say only a tiny \"mm-hm\" and wait. "
                    "Do not apologise. Join the next digits to these and search again.",
                    "digits_so_far": phone,
                }
            )
        elif phone and not patient_ref and not parse_phone(phone):
            await params.result_callback(
                {
                    "found": False,
                    "error": "invalid_phone",
                    "message": "This number has the wrong length or format for its country. If the "
                    "caller is still saying it, let them finish; otherwise ask for it again.",
                }
            )
        else:
            await params.result_callback(
                {
                    "found": False,
                    "phone": phone or None,
                    "patient_ref": patient_ref or None,
                    **read_back,
                }
            )

    async def get_available_slots(params: FunctionCallParams):
        args = params.arguments or {}
        date = args.get("date")
        doctor_id = args.get("doctor_id")
        specialty = args.get("specialty")
        sb = get_supabase()
        if not sb:
            await params.result_callback(
                {
                    "date": date,
                    "slots": [
                        {
                            "doctor_id": "mock-doc-1",
                            "doctor_name": "Dr. Ahmed",
                            "time": f"{date}T10:00:00+03:00",
                        },
                        {
                            "doctor_id": "mock-doc-1",
                            "doctor_name": "Dr. Ahmed",
                            "time": f"{date}T11:00:00+03:00",
                        },
                    ],
                }
            )
            return

        dq = sb.table("doctors").select(
            "id,name_en,name_ar,specialty,consultation_duration_mins"
        )
        dq = _clinic_filter(dq, clinic_id)
        # An unrecognised name lists every doctor so the bot can offer real ones.
        doctor_id = resolve_doctor_id(sb, clinic_id, doctor_id)
        if doctor_id:
            dq = dq.eq("id", doctor_id)
        elif specialty:
            dq = dq.ilike("specialty", f"%{specialty}%")
        doctors = dq.eq("active", True).execute().data or []

        # A specialty we don't have must not look like a fully-booked day.
        # Returning bare empty slots here made the bot tell a caller "no
        # psychiatrist slots available tomorrow" when there is no psychiatry
        # department at all. Say so, and hand back what the clinic DOES offer.
        if specialty and not doctors:
            aq = _clinic_filter(sb.table("doctors").select("specialty"), clinic_id)
            offered = sorted(
                {d["specialty"] for d in (aq.eq("active", True).execute().data or []) if d.get("specialty")}
            )
            await params.result_callback(
                {
                    "slots": [],
                    "error": "unknown_specialty",
                    "requested_specialty": specialty,
                    "available_specialties": offered,
                    "note": "This clinic has no such specialty. Tell the caller plainly and offer the listed ones.",
                }
            )
            return

        try:
            day = datetime.strptime(date or "", "%Y-%m-%d").replace(tzinfo=ZoneInfo(CLINIC_TZ))
        except ValueError:
            await params.result_callback({"slots": [], "error": "date must be YYYY-MM-DD"})
            return

        slots: list[dict[str, Any]] = []
        for doc in doctors:
            taken = (
                sb.table("appointments")
                .select("scheduled_at")
                .eq("doctor_id", doc["id"])
                .in_("status", ["confirmed", "pending_confirmation"])
                .gte("scheduled_at", day.isoformat())
                .lt("scheduled_at", (day + timedelta(days=1)).isoformat())
                .execute()
                .data
                or []
            )
            booked = [
                datetime.fromisoformat(t["scheduled_at"])
                .astimezone(ZoneInfo(CLINIC_TZ))
                .strftime("%H:%M")
                for t in taken
            ]
            avail = (
                sb.table("doctor_availability").select("*").eq("doctor_id", doc["id"]).eq("day_of_week", day.isoweekday() % 7).order("start_time").execute().data
                or []
            )
            visit = int(doc.get("consultation_duration_mins") or 30)
            times = free_times(day, avail, booked, visit)
            if avail:
                slots.append(
                    {
                        "doctor_id": doc["id"],
                        "doctor_name": doc.get("name_en") or doc.get("name_ar"),
                        "specialty": doc.get("specialty"),
                        "free_times": times,
                        "already_booked": booked,
                    }
                )
        await params.result_callback({
                "date": date,
                "weekday": day.strftime("%A"),
                "slots": slots,
                "note": "These are 24-hour Riyadh times. If the caller's wished time is in "
                "free_times it IS free: say so. Otherwise offer the nearest two or three."
                if slots
                else "No doctor works that day. Offer another day.",
            })

    async def book_appointment(params: FunctionCallParams):
        args = params.arguments or {}
        spoken_phone = parse_phone(args.get("patient_phone"))
        if (
            not caller_number
            and spoken_phone
            and not (args.get("phone_read_back") and spoken_phone in read_back_phones)
        ):
            await params.result_callback(
                {"ok": False, "error": "phone_not_read_back", **ask_read_back(spoken_phone)}
            )
            return
        scheduled_at = _normalize_scheduled_at(args.get("scheduled_at"))
        sb = get_supabase()
        if not sb:
            await params.result_callback(
                {
                    "ok": True,
                    "mock": True,
                    "status": "confirmed",
                    "scheduled_at": scheduled_at,
                }
            )
            return

        # The agent is autonomous: a free slot is booked AND confirmed immediately.
        # Guard against double-booking so an "available slot" is genuinely free.
        doctor_id = resolve_doctor_id(sb, clinic_id, args.get("doctor_id"))
        if problem := slot_problem(sb, doctor_id, scheduled_at):
            await params.result_callback({"ok": False, "error": "bad_time", "message": problem})
            return
        if doctor_id and scheduled_at:
            conflict = (
                sb.table("appointments")
                .select("id")
                .eq("doctor_id", doctor_id)
                .eq("scheduled_at", scheduled_at)
                .in_("status", ["confirmed", "pending_confirmation"])
                .limit(1)
                .execute()
            )
            if conflict.data:
                await params.result_callback(
                    {"ok": False, "error": "slot_taken", "message": "That time was just taken; offer another slot."}
                )
                return

        # The caller must hear the doctor and time and agree before anything is booked.
        # Asking takes seconds, so an instant second call has not been answered yet.
        final = (doctor_id, scheduled_at)
        asked_at = final_checks.setdefault(final, time.monotonic())
        waited = time.monotonic() - asked_at
        if waited < 3 or not args.get("confirmed_by_patient"):
            await params.result_callback(
                {
                    "ok": False,
                    "error": "ask_before_booking",
                    "scheduled_at": scheduled_at,
                    "do_this_next": "Nothing is booked yet. In one short sentence, in the caller's "
                    "language, say the doctor, the day, this exact time, and the patient's name, and ask "
                    "if you should book it. Stop and wait. After a clear yes, call this again.",
                }
            )
            return

        # Prefer the number they called from; fall back to what they told us.
        # Always normalize: an unnormalized number is unusable for WhatsApp and
        # never matches a later lookup.
        patient_phone = parse_phone(caller_number) or parse_phone(args.get("patient_phone"))
        patient_id = resolve_patient_id(sb, clinic_id, args.get("patient_id"), patient_phone)
        if not patient_phone and not patient_id:
            await params.result_callback(
                {
                    "ok": False,
                    "error": "invalid_phone",
                    "message": "Not booked: that phone number does not fit its country's format. "
                    "Ask for the country code and the full number again, then read it back.",
                }
            )
            return
        patient_id = patient_for_booking(
            sb, clinic_id, patient_id, patient_phone, args.get("patient_name")
        )

        if not patient_id:
            insert = {
                "clinic_id": clinic_id or None,
                "name": args.get("patient_name") or "Unknown",
                "phone_primary": patient_phone,
            }
            created = sb.table("patients").insert(insert).execute()
            patient_id = created.data[0]["id"] if created.data else None

        row = {
            "clinic_id": clinic_id or None,
            "patient_id": patient_id,
            "doctor_id": doctor_id,
            "scheduled_at": scheduled_at,
            "status": "confirmed",
            "source": "voice_ai",
        }
        res = sb.table("appointments").insert(row).execute()
        appointment = res.data[0] if res.data else None
        booking_ref = appointment.get("ref_code") if appointment else None
        patient_ref = None
        if patient_id:
            pr = sb.table("patients").select("ref_code").eq("id", patient_id).limit(1).execute()
            if pr.data:
                patient_ref = pr.data[0].get("ref_code")
        # Fire a WhatsApp confirmation to the patient (non-blocking; never delays
        # the voice turn). The patient can reply YES or send a corrected name.
        async def _notify():
            import asyncio as _a

            from messaging import (
                resolve_caller_number,
                send_booking_confirmation,
            )

            if not (sms_enabled() or whatsapp_enabled()):
                return
            doctor_name = doctor_name_ar = None
            did = doctor_id
            if did:
                dq = await _a.to_thread(
                    lambda: sb.table("doctors").select("name_en,name_ar").eq("id", did).limit(1).execute()
                )
                if dq.data:
                    doctor_name = dq.data[0].get("name_en") or dq.data[0].get("name_ar")
                    doctor_name_ar = dq.data[0].get("name_ar")
            patient_name = args.get("patient_name")
            if not patient_name and patient_id:
                pq = await _a.to_thread(
                    lambda: sb.table("patients").select("name").eq("id", patient_id).limit(1).execute()
                )
                if pq.data:
                    patient_name = pq.data[0].get("name")
            # Prefer the caller's own number (caller ID); resolve via Twilio if needed.
            recipient = caller_number
            if not recipient and not (call_sid or "").startswith("web-"):
                recipient = await _a.to_thread(resolve_caller_number, None, call_sid)
            recipient = clean_phone(recipient) or patient_phone
            # Key the patient record to the number they called from so WhatsApp
            # replies (which arrive from that number) match this exact patient.
            if recipient and str(recipient).startswith("+") and patient_id:
                await _a.to_thread(
                    lambda: sb.table("patients")
                    .update({"phone_primary": recipient})
                    .eq("id", patient_id)
                    .execute()
                )
            return await send_booking_confirmation(
                recipient, patient_name or "there", scheduled_at, doctor_name,
                booking_ref, patient_ref, doctor_name_ar,
            )

        # Usually done in under half a second, so the bot can say truthfully whether a
        # text is coming. A slow send carries on by itself and counts as sent.
        import asyncio

        sending = asyncio.create_task(_notify())
        await asyncio.wait({sending}, timeout=2.5)
        failed = sending.done() and (sending.exception() is not None or sending.result() is False)
        if failed and call:
            call.record.add("problem", text="The confirmation text could not be sent")
        await params.result_callback(
            {
                "ok": True,
                "status": "confirmed",
                "booking_id": booking_ref,
                "patient_id": patient_ref,
                "appointment": appointment,
                "text_message": "could not be sent; read out the booking_id instead"
                if failed
                else "on its way",
            }
        )

    async def cancel_appointment(params: FunctionCallParams):
        args = params.arguments or {}
        if not args.get("patient_confirmed"):
            await params.result_callback({"ok": False, "error": "patient_confirmation_required"})
            return
        sb = get_supabase()
        if not sb:
            await params.result_callback({"ok": True, "mock": True, "status": "cancelled"})
            return
        appt_id = _resolve_appt_id(sb, args)
        if not appt_id:
            await params.result_callback({"ok": False, "error": "appointment_not_found"})
            return
        res = (
            sb.table("appointments")
            .update({"status": "cancelled", "updated_at": datetime.now(timezone.utc).isoformat()})
            .eq("id", appt_id)
            .execute()
        )
        await params.result_callback({"ok": True, "appointment": res.data[0] if res.data else None})

    async def reschedule_appointment(params: FunctionCallParams):
        args = params.arguments or {}
        if not args.get("patient_confirmed"):
            await params.result_callback({"ok": False, "error": "patient_confirmation_required"})
            return
        new_at = _normalize_scheduled_at(args.get("new_scheduled_at"))
        sb = get_supabase()
        if not sb:
            await params.result_callback(
                {"ok": True, "mock": True, "status": "confirmed", "scheduled_at": new_at}
            )
            return
        appt_id = _resolve_appt_id(sb, args)
        if not appt_id:
            await params.result_callback({"ok": False, "error": "appointment_not_found"})
            return

        # Target doctor: the new one if changing, else the appointment's current doctor.
        doctor_id = resolve_doctor_id(sb, clinic_id, args.get("doctor_id"))
        if not doctor_id and appt_id:
            cur = sb.table("appointments").select("doctor_id").eq("id", appt_id).limit(1).execute()
            if cur.data:
                doctor_id = cur.data[0].get("doctor_id")

        if problem := slot_problem(sb, doctor_id, new_at):
            await params.result_callback({"ok": False, "error": "bad_time", "message": problem})
            return

        # Ensure the new time is free (ignoring this appointment itself).
        if doctor_id and new_at:
            conflict = (
                sb.table("appointments")
                .select("id")
                .eq("doctor_id", doctor_id)
                .eq("scheduled_at", new_at)
                .in_("status", ["confirmed", "pending_confirmation"])
                .neq("id", appt_id)
                .limit(1)
                .execute()
            )
            if conflict.data:
                await params.result_callback(
                    {"ok": False, "error": "slot_taken", "message": "That new time is taken; offer another."}
                )
                return

        update = {
            "scheduled_at": new_at,
            "status": "confirmed",
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        if args.get("doctor_id"):
            update["doctor_id"] = doctor_id
        res = sb.table("appointments").update(update).eq("id", appt_id).execute()
        await params.result_callback(
            {"ok": True, "status": "confirmed", "appointment": res.data[0] if res.data else None}
        )

    async def get_patient_appointments(params: FunctionCallParams):
        args = params.arguments or {}
        sb = get_supabase()
        if not sb:
            await params.result_callback({"appointments": []})
            return
        patient_id = args.get("patient_id")
        patient_ref = _norm_ref(args.get("patient_ref"))
        if patient_id and not is_uuid(patient_id):
            patient_ref, patient_id = patient_ref or _norm_ref(patient_id), None
        if not patient_id and patient_ref:
            pq = _clinic_filter(
                sb.table("patients").select("id").eq("ref_code", patient_ref).limit(1), clinic_id
            )
            found = pq.execute().data
            patient_id = found[0]["id"] if found else None
        if not patient_id and args.get("phone"):
            pq = (
                sb.table("patients")
                .select("id")
                .ilike("phone_primary", f"%{phone_tail(args['phone'])}")
                .limit(1)
            )
            pq = _clinic_filter(pq, clinic_id)
            found = pq.execute().data
            patient_id = found[0]["id"] if found else None
        if not patient_id:
            await params.result_callback({"appointments": []})
            return
        aq = (
            sb.table("appointments")
            .select("id,ref_code,scheduled_at,status,doctor_id")
            .eq("patient_id", patient_id)
            .in_("status", ["pending_confirmation", "confirmed"])
            .order("scheduled_at")
        )
        aq = _clinic_filter(aq, clinic_id)
        await params.result_callback({"appointments": aq.execute().data or []})

    async def get_clinic_info(params: FunctionCallParams):
        info_type = (params.arguments or {}).get("info_type", "all")
        sb = get_supabase()
        if not sb or not clinic_id:
            await params.result_callback(
                {
                    "name": "NidahAI Pilot Clinic",
                    "hours": "Sun–Thu 9:00–17:00",
                    "location": "Riyadh",
                    "doctors": ["Dr. Ahmed (GP)", "Dr. Fatima (Dermatology)"],
                    "services": ["General Practice", "Dermatology", "Pediatrics"],
                    "info_type": info_type,
                    "mock": True,
                }
            )
            return
        clinic = sb.table("clinics").select("*").eq("id", clinic_id).single().execute().data
        doctors = []
        # Fetch doctors whenever the caller wants doctors, services/specialties, or all.
        if info_type in ("doctors", "services", "all"):
            doctors = (
                sb.table("doctors")
                .select("name_en,name_ar,specialty,gender")
                .eq("clinic_id", clinic_id)
                .eq("active", True)
                .execute()
                .data
                or []
            )
        services = sorted({d.get("specialty") for d in doctors if d.get("specialty")})
        await params.result_callback(
            {"clinic": clinic, "doctors": doctors, "services": services, "info_type": info_type}
        )

    async def escalate_to_human(params: FunctionCallParams):
        args = params.arguments or {}
        reason = args.get("reason", "other")
        notes = args.get("notes", "")
        sb = get_supabase()
        if sb and clinic_id:
            sb.table("escalations").insert(
                {
                    "clinic_id": clinic_id,
                    "reason_code": reason,
                    "notes": notes,
                    "status": "callback_queued",
                }
            ).execute()
        logger.info(f"Escalation queued: {reason} — {notes}")
        await params.result_callback(
            {
                "ok": True,
                "message": "Staff will call the patient back. Confirm this to the patient.",
                "reason": reason,
            }
        )

    async def end_call(params: FunctionCallParams):
        """Speak a farewell and hang up.

        Without this the line stays open after goodbye: minutes later the
        recognizer picks up stray noise ("3"), the bot re-engages, and Twilio +
        Transcribe keep billing an empty room.
        """
        goodbye = ((params.arguments or {}).get("goodbye") or "").strip() or "Goodbye!"
        logger.info(f"end_call: hanging up after farewell {goodbye!r}")
        # run_llm=False — the call is over; do not generate another turn.
        await params.result_callback(
            {"ok": True}, properties=FunctionCallResultProperties(run_llm=False)
        )
        # Farewell flows downstream through TTS; EndTaskFrame then ends the task
        # gracefully, so the EndFrame drains behind the goodbye audio.
        if not getattr(params.llm, "speaks_directly", False):
            await params.llm.push_frame(TTSSpeakFrame(goodbye))
        await params.llm.push_frame(EndTaskFrame(), FrameDirection.UPSTREAM)

    schemas = [
        FunctionSchema(
            name="search_patient",
            description="Look up a returning patient by phone number or by their Patient ID (e.g. P1001).",
            properties={
                "phone": {"type": "string", "description": "Patient phone in E.164 or local format"},
                "patient_ref": {"type": "string", "description": "Patient ID code like P1001, if given"},
            },
            required=[],
            handler=search_patient,
        ),
        FunctionSchema(
            name="get_available_slots",
            description="Fetch real open appointment slots for a doctor or specialty on a date.",
            properties={
                "date": {"type": "string", "description": "ISO date YYYY-MM-DD"},
                "doctor_id": {"type": "string", "description": "Doctor UUID if known"},
                "specialty": {"type": "string", "description": "Specialty if doctor unknown"},
            },
            required=["date"],
            handler=get_available_slots,
        ),
        FunctionSchema(
            name="book_appointment",
            description=(
                "Book AND confirm an appointment in an available slot after explicit "
                "patient confirmation. Confirmed immediately (no staff step). Returns "
                "'slot_taken' if the time is no longer free, and a booking_id (B####) "
                "plus patient_id (P####) to read back to the caller."
            ),
            properties={
                "patient_id": {"type": "string"},
                "patient_name": {"type": "string"},
                "patient_phone": {"type": "string"},
                "doctor_id": {"type": "string"},
                "scheduled_at": {
                    "type": "string",
                    "description": (
                        "ISO datetime in clinic-local time (Asia/Riyadh). Prefer including "
                        "the offset, e.g. 2026-07-14T16:00:00+03:00 for 4 PM."
                    ),
                },
                "confirmed_by_patient": {"type": "boolean"},
                "phone_read_back": {
                    "type": "boolean",
                    "description": "True only if you said the whole phone number aloud in this "
                    "call and the caller then agreed that it is correct.",
                },
            },
            required=[
                "doctor_id",
                "scheduled_at",
                "confirmed_by_patient",
                "patient_phone",
                "phone_read_back",
            ],
            handler=book_appointment,
        ),
        FunctionSchema(
            name="cancel_appointment",
            description="Cancel an appointment by its internal id or the caller's Booking ID (e.g. B1005), after explicit confirmation.",
            properties={
                "appointment_id": {"type": "string", "description": "Internal UUID if known"},
                "appointment_ref": {"type": "string", "description": "Booking ID code like B1005"},
                "patient_confirmed": {"type": "boolean"},
            },
            required=["patient_confirmed"],
            handler=cancel_appointment,
        ),
        FunctionSchema(
            name="reschedule_appointment",
            description=(
                "Move an existing appointment to a new available time (and optionally a "
                "new doctor). Confirmed immediately. Requires explicit patient confirmation; "
                "returns 'slot_taken' if the new time is not free."
            ),
            properties={
                "appointment_id": {"type": "string", "description": "Internal UUID if known"},
                "appointment_ref": {"type": "string", "description": "Booking ID code like B1005"},
                "new_scheduled_at": {
                    "type": "string",
                    "description": "New ISO datetime in Asia/Riyadh, e.g. 2026-07-15T10:00:00+03:00",
                },
                "doctor_id": {"type": "string", "description": "Only if changing the doctor"},
                "patient_confirmed": {"type": "boolean"},
            },
            required=["new_scheduled_at", "patient_confirmed"],
            handler=reschedule_appointment,
        ),
        FunctionSchema(
            name="get_patient_appointments",
            description="List upcoming appointments (with their Booking IDs) for a patient by phone, patient_id, or Patient ID code (P####).",
            properties={
                "phone": {"type": "string"},
                "patient_id": {"type": "string"},
                "patient_ref": {"type": "string", "description": "Patient ID code like P1001"},
            },
            required=[],
            handler=get_patient_appointments,
        ),
        FunctionSchema(
            name="get_clinic_info",
            description="Retrieve clinic hours, location, doctor list, or services/specialties offered.",
            properties={
                "info_type": {
                    "type": "string",
                    "enum": ["hours", "location", "doctors", "services", "all"],
                },
            },
            required=["info_type"],
            handler=get_clinic_info,
        ),
        FunctionSchema(
            name="escalate_to_human",
            description="Escalate the call to staff / callback queue.",
            properties={
                "reason": {
                    "type": "string",
                    "enum": [
                        "emergency",
                        "patient_request",
                        "max_turns",
                        "low_confidence",
                        "complex_request",
                        "booking_conflict",
                        "other",
                    ],
                },
                "notes": {"type": "string"},
            },
            required=["reason"],
            handler=escalate_to_human,
        ),
        FunctionSchema(
            name="end_call",
            description=(
                "Hang up the call. Use when the caller indicates they are finished "
                "(goodbye, 'that's all', 'nothing else, thank you'). Pass a short "
                "farewell in the caller's language; it is spoken and the call ends."
            ),
            properties={
                "goodbye": {
                    "type": "string",
                    "description": "One short farewell sentence in the caller's language",
                },
            },
            required=["goodbye"],
            handler=end_call,
        ),
    ]

    for schema in schemas:
        schema._handler = never_silent(schema.handler, call)
    tools = ToolsSchema(standard_tools=schemas)
    return tools
