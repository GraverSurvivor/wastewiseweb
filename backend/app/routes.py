from __future__ import annotations

import re
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from fastapi import APIRouter, File, Form, Header, HTTPException, UploadFile
from pydantic import BaseModel, Field

from . import supabase_rest as sb
from .auth_deps import auth_context
from .helpers import (
    is_admin,
    iso_today_for_request,
    student_on_leave,
    student_row_for_user,
    today_ist_iso,
)
from .meals import (
    MEALS,
    MEAL_KEYS,
    can_cancel_booking,
    get_active_serving_meal,
    is_booking_closed,
    meal_window_end_ist,
    now_ist,
)

router = APIRouter()


class MealDateBody(BaseModel):
    meal_type: str
    date: str | None = None


class LeaveBody(BaseModel):
    from_date: str
    to_date: str


class ProfileBody(BaseModel):
    name: str
    roll_number: str


class AnnouncementBody(BaseModel):
    message: str = Field(min_length=1)
    duration_days: int = Field(default=1, ge=1, le=365)


class WasteEntry(BaseModel):
    meal_type: str
    waste_kg: float = Field(ge=0)


class WasteLogBody(BaseModel):
    date: str | None = None
    entries: list[WasteEntry]


class ComplaintStatusBody(BaseModel):
    status: str


class ScannerStudentBody(BaseModel):
    roll_number: str
    meal_type: str
    date: str | None = None


async def reconcile_expired_bookings(
    access_token: str,
    *,
    student_id: str | None = None,
) -> int:
    now = now_ist()
    today = now.date().isoformat()
    updated_count = 0

    base_filters = ["status=eq.booked"]
    if student_id:
        base_filters.append(f"student_id=eq.{student_id}")

    def build_path(*extra_filters: str) -> str:
        joined = "&".join([*base_filters, *extra_filters])
        return f"bookings?{joined}"

    updated = await sb.rest_patch(
        build_path(f"date=lt.{today}"),
        access_token,
        {"status": "no_show"},
    )
    if isinstance(updated, list):
        updated_count += len(updated)
    elif updated:
        updated_count += 1

    for meal in MEALS:
        if now < meal_window_end_ist(meal.key, now.date()):
            continue

        updated = await sb.rest_patch(
            build_path(f"date=eq.{today}", f"meal_type=eq.{meal.key}"),
            access_token,
            {"status": "no_show"},
        )
        if isinstance(updated, list):
            updated_count += len(updated)
        elif updated:
            updated_count += 1

    return updated_count


@router.post("/bookings/book")
async def book_meal(body: MealDateBody, authorization: str | None = Header(None)):
    token, uid, _ = await auth_context(authorization)
    if body.meal_type not in MEAL_KEYS:
        raise HTTPException(400, "Invalid meal_type")

    day = iso_today_for_request(body.date)
    student = await student_row_for_user(token, uid)
    if not student:
        raise HTTPException(400, "Complete your student profile first.")
    if await student_on_leave(token, student["id"], day):
        raise HTTPException(400, "You are on leave for this date.")
    if is_booking_closed(body.meal_type, now_ist()):
        raise HTTPException(400, "Booking closed for this meal.")

    path = (
        "bookings?select=*"
        f"&student_id=eq.{student['id']}&date=eq.{day}&meal_type=eq.{body.meal_type}"
    )
    rows = await sb.rest_get(path, token)
    row = rows[0] if isinstance(rows, list) and rows else None

    if row and row.get("status") == "attended":
        raise HTTPException(400, "Meal already attended.")

    if row and row.get("id"):
        await sb.rest_patch(
            f"bookings?id=eq.{row['id']}",
            token,
            {
                "status": "booked",
                "roll_number": student["roll_number"],
            },
        )
        return {"ok": True, "id": row["id"]}

    inserted = await sb.rest_post(
        "bookings",
        token,
        {
            "student_id": student["id"],
            "roll_number": student["roll_number"],
            "meal_type": body.meal_type,
            "date": day,
            "status": "booked",
        },
    )
    record = inserted[0] if isinstance(inserted, list) else inserted
    return {"ok": True, "id": record.get("id") if isinstance(record, dict) else None}


@router.post("/bookings/reconcile")
async def reconcile_bookings(authorization: str | None = Header(None)):
    token, uid, _ = await auth_context(authorization)
    admin = await is_admin(token, uid)
    student_id = None
    if not admin:
        student = await student_row_for_user(token, uid)
        if not student:
            raise HTTPException(400, "Student profile not found.")
        student_id = student["id"]

    updated = await reconcile_expired_bookings(token, student_id=student_id)
    return {"ok": True, "updated": updated}


@router.post("/bookings/cancel")
async def cancel_meal(body: MealDateBody, authorization: str | None = Header(None)):
    token, uid, _ = await auth_context(authorization)
    if body.meal_type not in MEAL_KEYS:
        raise HTTPException(400, "Invalid meal_type")
    if not can_cancel_booking(body.meal_type, now_ist()):
        raise HTTPException(400, "Cancellation window closed.")

    day = iso_today_for_request(body.date)
    student = await student_row_for_user(token, uid)
    if not student:
        raise HTTPException(400, "Student profile not found.")

    path = (
        "bookings?select=*"
        f"&student_id=eq.{student['id']}&date=eq.{day}&meal_type=eq.{body.meal_type}"
    )
    rows = await sb.rest_get(path, token)
    row = rows[0] if isinstance(rows, list) and rows else None
    if not row or not row.get("id"):
        raise HTTPException(404, "No booking to cancel.")

    await sb.rest_patch(
        f"bookings?id=eq.{row['id']}",
        token,
        {"status": "cancelled"},
    )
    return {"ok": True}


@router.post("/leave")
async def apply_leave(body: LeaveBody, authorization: str | None = Header(None)):
    token, uid, _ = await auth_context(authorization)
    if body.from_date > body.to_date:
        raise HTTPException(400, "from_date must be on or before to_date.")

    student = await student_row_for_user(token, uid)
    if not student:
        raise HTTPException(400, "Student profile not found.")

    await sb.rest_post(
        "leave_requests",
        token,
        {
            "student_id": student["id"],
            "from_date": body.from_date,
            "to_date": body.to_date,
        },
    )

    filt = (
        f"and=(student_id.eq.{student['id']},date.gte.{body.from_date},"
        f"date.lte.{body.to_date})"
    )
    await sb.rest_patch(f"bookings?{filt}", token, {"status": "cancelled"})
    return {"ok": True}


@router.post("/complaints")
async def create_complaint(
    authorization: str | None = Header(None),
    title: str = Form(...),
    description: str = Form(""),
    photo: UploadFile | None = File(None),
):
    token, uid, _ = await auth_context(authorization)
    student = await student_row_for_user(token, uid)
    if not student:
        raise HTTPException(400, "Student profile not found.")

    photo_url = None
    if photo and photo.filename:
        raw = await photo.read()
        content_type = photo.content_type or "application/octet-stream"
        safe_name = f"{student['id']}/{uuid.uuid4()}_{photo.filename}"
        await sb.storage_upload(token, "complaint-photos", safe_name, raw, content_type)
        photo_url = sb.public_object_url("complaint-photos", safe_name)

    row = await sb.rest_post(
        "complaints",
        token,
        {
            "student_id": student["id"],
            "roll_number": student["roll_number"],
            "title": title.strip(),
            "description": (description or "-").strip(),
            "photo_url": photo_url,
            "status": "open",
        },
    )
    record = row[0] if isinstance(row, list) else row
    return {"ok": True, "complaint": record}


@router.post("/student/profile")
async def upsert_profile(body: ProfileBody, authorization: str | None = Header(None)):
    token, uid, auth_user = await auth_context(authorization)
    email = (auth_user.get("email") or "").strip().lower()
    if not email:
        raise HTTPException(400, "Missing email on account; sign in again.")

    existing = await sb.rest_get(
        f"students?select=id,face_registered&user_id=eq.{uid}",
        token,
    )
    previous = existing[0] if isinstance(existing, list) and existing else None
    normalized_roll_number = body.roll_number.strip()

    payload = {
        "user_id": uid,
        "email": email,
        "name": body.name.strip(),
        "roll_number": normalized_roll_number,
        "face_registered": previous.get("face_registered") if previous else False,
    }

    if previous:
        await sb.rest_patch(
            f"students?user_id=eq.{uid}",
            token,
            payload,
        )
    else:
        await sb.rest_post(
            "students",
            token,
            payload,
        )

    if previous and previous.get("id"):
        student_id = previous["id"]
        await sb.rest_patch(
            f"bookings?student_id=eq.{student_id}",
            token,
            {"roll_number": normalized_roll_number},
        )

    return {"ok": True}


@router.post("/admin/announcements")
async def post_announcement(
    body: AnnouncementBody,
    authorization: str | None = Header(None),
):
    token, uid, _ = await auth_context(authorization)
    if not await is_admin(token, uid):
        raise HTTPException(403, "Admin only.")

    expires_at = datetime.now(timezone.utc) + timedelta(days=body.duration_days)
    data = await sb.rest_post(
        "announcements",
        token,
        {
            "message": body.message.strip(),
            "created_by": uid,
            "duration_days": body.duration_days,
            "expires_at": expires_at.isoformat(),
        },
    )
    row = data[0] if isinstance(data, list) else data
    return {"ok": True, "announcement": row}


@router.delete("/admin/announcements/{announcement_id}")
async def delete_announcement(
    announcement_id: str,
    authorization: str | None = Header(None),
):
    token, uid, _ = await auth_context(authorization)
    if not await is_admin(token, uid):
        raise HTTPException(403, "Admin only.")

    rows = await sb.rest_get(
        f"announcements?select=id,created_by&id=eq.{announcement_id}",
        token,
    )
    row = rows[0] if isinstance(rows, list) and rows else None
    if not row:
        raise HTTPException(404, "Announcement not found.")
    if row.get("created_by") != uid:
        raise HTTPException(403, "You can delete only your own announcements.")

    await sb.rest_delete(f"announcements?id=eq.{announcement_id}", token)
    return {"ok": True}


@router.post("/admin/waste-log")
async def post_waste_log(
    body: WasteLogBody,
    authorization: str | None = Header(None),
):
    token, uid, _ = await auth_context(authorization)
    if not await is_admin(token, uid):
        raise HTTPException(403, "Admin only.")

    day = body.date or today_ist_iso()
    for entry in body.entries:
        if entry.meal_type not in MEAL_KEYS:
            raise HTTPException(400, f"Invalid meal_type: {entry.meal_type}")

        await sb.rest_post(
            "waste_log?on_conflict=date,meal_type",
            token,
            {
                "date": day,
                "meal_type": entry.meal_type,
                "waste_kg": entry.waste_kg,
                "logged_by": uid,
            },
            merge=True,
        )

    return {"ok": True}


@router.patch("/admin/complaints/{complaint_id}/status")
async def patch_complaint_status(
    complaint_id: str,
    body: ComplaintStatusBody,
    authorization: str | None = Header(None),
):
    token, uid, _ = await auth_context(authorization)
    if not await is_admin(token, uid):
        raise HTTPException(403, "Admin only.")
    if body.status not in ("open", "acknowledged", "resolved"):
        raise HTTPException(400, "Invalid status.")

    await sb.rest_patch(
        f"complaints?id=eq.{complaint_id}",
        token,
        {"status": body.status},
    )
    return {"ok": True}


@router.post("/scanner/student")
async def scanner_student(
    body: ScannerStudentBody,
    authorization: str | None = Header(None),
):
    token, uid, _ = await auth_context(authorization)
    if not await is_admin(token, uid):
        raise HTTPException(403, "Admin only.")

    day = iso_today_for_request(body.date)
    if body.meal_type not in MEAL_KEYS:
        raise HTTPException(400, "Invalid meal_type.")

    roll_number = body.roll_number.strip().upper()
    rows = await sb.rest_get(
        f"students?select=id,name,roll_number&roll_number=ilike.{roll_number}",
        token,
    )
    student = rows[0] if isinstance(rows, list) and rows else None
    if not student:
        return {"ok": True, "granted": False, "message": "Student not found."}

    await reconcile_expired_bookings(token, student_id=student["id"])

    bookings = await sb.rest_get(
        "bookings?select=*"
        f"&student_id=eq.{student['id']}&date=eq.{day}&meal_type=eq.{body.meal_type}",
        token,
    )
    booking = bookings[0] if isinstance(bookings, list) and bookings else None
    label = body.meal_type

    if not booking or booking.get("status") == "cancelled":
        return {
            "ok": True,
            "granted": False,
            "message": f"Access denied - not booked for {label}.",
        }

    if booking.get("status") == "attended":
        return {
            "ok": True,
            "granted": True,
            "message": f"Already marked attended - {student['name']}.",
        }

    timestamp = datetime.now(timezone.utc).isoformat()
    await sb.rest_patch(
        f"bookings?id=eq.{booking['id']}",
        token,
        {"status": "attended", "attended_at": timestamp},
    )
    return {
        "ok": True,
        "granted": True,
        "message": f"Access granted - {student['name']} ({student['roll_number']})",
    }


# ─────────────── BioScan face scanner (scanner/bioscan.py) ───────────────
# The desktop scanner signs in as an admin account and sends that session's
# access token, so these endpoints run under the same RLS admin policies as
# the web /scanner page and need no service-role key.

_USN_RE = re.compile(r"^[A-Z0-9]{4,20}$")


class FaceRecognizeBody(BaseModel):
    usn: str
    name: str = ""
    status: str = "recognized"
    message: str = ""
    timestamp: str = ""


class ScannerEnrollBody(BaseModel):
    usn: str
    name: str = ""


def _normalize_usn(raw: str) -> str:
    usn = (raw or "").strip().upper()
    if not _USN_RE.match(usn):
        raise HTTPException(400, f"Invalid USN '{raw}'.")
    return usn


async def _scanner_admin_token(authorization: str | None) -> str:
    token, uid, _ = await auth_context(authorization)
    if not await is_admin(token, uid):
        raise HTTPException(403, "Scanner account is not an admin.")
    return token


async def _student_by_usn(token: str, usn: str) -> dict | None:
    rows = await sb.rest_get(
        "students?select=id,name,roll_number,face_registered"
        f"&roll_number=ilike.{quote(usn, safe='')}",
        token,
    )
    return rows[0] if isinstance(rows, list) and rows else None


@router.post("/scanner/face-recognize")
async def face_recognize(
    body: FaceRecognizeBody,
    authorization: str | None = Header(None),
):
    """Called by the BioScan desktop scanner when it recognizes a face."""
    token = await _scanner_admin_token(authorization)
    usn = _normalize_usn(body.usn)

    current_meal = get_active_serving_meal(now_ist())
    if not current_meal:
        return {
            "ok": True,
            "granted": False,
            "reason": "no_meal",
            "message": "No meal is being served right now",
        }

    try:
        stu = await _student_by_usn(token, usn)
        if not stu:
            return {
                "ok": True,
                "granted": False,
                "reason": "not_found",
                "message": f"{usn} is not registered on WasteWiseWeb",
            }

        await reconcile_expired_bookings(token, student_id=stu["id"])
        brows = await sb.rest_get(
            "bookings?select=id,status"
            f"&student_id=eq.{stu['id']}&date=eq.{today_ist_iso()}"
            f"&meal_type=eq.{current_meal}",
            token,
        )
        booking = brows[0] if isinstance(brows, list) and brows else None

        if not booking or booking.get("status") in ("cancelled", "no_show"):
            return {
                "ok": True,
                "granted": False,
                "reason": "not_booked",
                "meal": current_meal,
                "message": f"{stu['name']} has not booked {current_meal}",
            }

        if booking.get("status") == "attended":
            return {
                "ok": True,
                "granted": True,
                "reason": "already_attended",
                "meal": current_meal,
                "message": f"{stu['name']} already entered for {current_meal}",
            }

        await sb.rest_patch(
            f"bookings?id=eq.{booking['id']}",
            token,
            {"status": "attended", "attended_at": datetime.now(timezone.utc).isoformat()},
        )
    except RuntimeError as exc:
        raise HTTPException(502, f"Database error: {exc}") from exc

    return {
        "ok": True,
        "granted": True,
        "reason": "granted",
        "meal": current_meal,
        "message": f"Welcome {stu['name']}! Enjoy your {current_meal}",
    }


@router.post("/scanner/enroll")
async def scanner_enroll(
    body: ScannerEnrollBody,
    authorization: str | None = Header(None),
):
    """Checks the USN belongs to a registered student and marks their face as registered."""
    token = await _scanner_admin_token(authorization)
    usn = _normalize_usn(body.usn)
    try:
        stu = await _student_by_usn(token, usn)
        if not stu:
            raise HTTPException(
                404,
                f"No student with USN {usn} has registered on WasteWiseWeb yet.",
            )
        await sb.rest_patch(
            f"students?id=eq.{stu['id']}",
            token,
            {"face_registered": True},
        )
    except RuntimeError as exc:
        raise HTTPException(502, f"Database error: {exc}") from exc
    return {"ok": True, "name": stu["name"], "roll_number": stu["roll_number"]}


@router.post("/scanner/unenroll")
async def scanner_unenroll(
    body: ScannerEnrollBody,
    authorization: str | None = Header(None),
):
    token = await _scanner_admin_token(authorization)
    usn = _normalize_usn(body.usn)
    try:
        stu = await _student_by_usn(token, usn)
        if stu:
            await sb.rest_patch(
                f"students?id=eq.{stu['id']}",
                token,
                {"face_registered": False},
            )
    except RuntimeError as exc:
        raise HTTPException(502, f"Database error: {exc}") from exc
    return {"ok": True, "found": bool(stu)}
