"""MediSlot slot materializer.

Generates idempotent slots for a requested local-date range (30 days by
default). It validates each doctor's effective schedule across ALL active
consultation types before writing. Reconciliation is restricted to the same
requested local-date range and only cancels unbooked OPEN materialized slots.
"""
import json
import logging
import os
import time
from datetime import date, datetime, time as dt_time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import boto3
import pymysql
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

try:
    from .availability_rules import effective_windows, validate_doctor_day
except ImportError:  # Lambda handler imports this file as top-level module
    from availability_rules import effective_windows, validate_doctor_day

log = logging.getLogger()
log.setLevel(logging.INFO)

ssm = boto3.client("ssm")
ddb = boto3.resource("dynamodb")


def param(name, decrypt=False):
    return ssm.get_parameter(Name=name, WithDecryption=decrypt)["Parameter"]["Value"]


def connection():
    env = os.environ["ENVIRONMENT"]
    return pymysql.connect(
        host=param(os.environ.get("DB_HOST_PARAMETER", f"/medislot/{env}/db/host")),
        port=int(param(os.environ.get("DB_PORT_PARAMETER", f"/medislot/{env}/db/port"))),
        user=os.environ["DB_USER"],
        password=param(os.environ.get("DB_PASSWORD_PARAMETER", f"/medislot/{env}/db/app-password"), True),
        database=os.environ.get("DB_NAME", "medislot"),
        connect_timeout=8,
        read_timeout=20,
        write_timeout=20,
        autocommit=True,
        cursorclass=pymysql.cursors.DictCursor,
    )


def utc_iso(value):
    return value.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def mysql_time(value):
    if isinstance(value, dt_time):
        return value
    if isinstance(value, timedelta):
        seconds = int(value.total_seconds()) % 86400
        return dt_time(seconds // 3600, (seconds % 3600) // 60, seconds % 60)
    return dt_time.fromisoformat(str(value))


def localize_candidates(naive, zone):
    """Return all valid instants for a local wall-clock time.

    Non-existent DST wall times return no candidates. Ambiguous fall-back
    wall times return both folds, so each real instant can be materialized.
    """
    candidates = []
    for fold in (0, 1):
        aware = naive.replace(tzinfo=zone, fold=fold)
        round_trip = aware.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None)
        if round_trip == naive and all(
            item.astimezone(timezone.utc) != aware.astimezone(timezone.utc)
            for item in candidates
        ):
            candidates.append(aware)
    return candidates


def fetch_data(doctor_id=None):
    """Load all consultation schedules so cross-type overlaps can be checked."""
    conn = connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT d.user_id, d.timezone,
                       ct.consultation_type_id, ct.duration_min,
                       ct.capacity, ct.is_active
                FROM doctors d
                JOIN consultation_types ct ON ct.doctor_user_id = d.user_id
                WHERE (%s IS NULL OR d.user_id = %s)
                ORDER BY d.user_id, ct.consultation_type_id
                """,
                (doctor_id, doctor_id),
            )
            types = cur.fetchall()
            result = []
            doctor_blackouts = {}

            for item in types:
                did = item["user_id"]
                cid = item["consultation_type_id"]
                cur.execute(
                    """
                    SELECT day_of_week, start_time, end_time
                    FROM availability_patterns
                    WHERE doctor_user_id=%s AND consultation_type_id=%s
                    ORDER BY day_of_week, start_time
                    """,
                    (did, cid),
                )
                patterns = cur.fetchall()

                if did not in doctor_blackouts:
                    cur.execute(
                        "SELECT blackout_date, is_full_day, start_time, end_time FROM blackout_dates WHERE doctor_user_id=%s",
                        (did,),
                    )
                    doctor_blackouts[did] = cur.fetchall()

                result.append({
                    **item,
                    "patterns": patterns,
                    "blackouts": doctor_blackouts[did],
                })
            return result
    finally:
        conn.close()


def _schedule_slots_for_day(schedule, target_day):
    """Pure slot generation for one consultation type and local date."""
    if not schedule.get("is_active", True):
        return []

    # Blackout days still generate slots, but they are marked BLACKOUT so they
    # show as unavailable and can never be booked (booking requires OPEN).
    def blackout_matches(item):
        raw_date = item["blackout_date"] if isinstance(item, dict) else item
        day = raw_date.date() if isinstance(raw_date, datetime) else (
            date.fromisoformat(raw_date[:10]) if isinstance(raw_date, str) else raw_date
        )
        return day == target_day

    day_blackouts = [item for item in (schedule.get("blackouts") or []) if blackout_matches(item)]
    full_day_blackout = any(
        not isinstance(item, dict) or bool(item.get("is_full_day", 1))
        for item in day_blackouts
    )
    slot_status = "BLACKOUT" if full_day_blackout else "OPEN"

    windows = effective_windows(
        schedule.get("patterns", []),
        [],  # Slots are still materialised but marked BLACKOUT below.
        target_day,
    )
    if not windows:
        return []

    timezone_name = schedule.get("timezone") or "Asia/Kolkata"
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"Unknown doctor timezone: {timezone_name}") from exc

    duration = int(schedule["duration_min"])
    capacity = int(schedule["capacity"])
    if duration <= 0 or capacity <= 0:
        raise ValueError("Consultation duration and capacity must be positive")

    slots = []
    for start_value, end_value in windows:
        start_time = mysql_time(start_value)
        end_time = mysql_time(end_value)
        local_start = datetime.combine(target_day, start_time)
        local_end = datetime.combine(target_day, end_time)

        end_candidates = localize_candidates(local_end, zone)
        if not end_candidates:
            # An end boundary inside a DST spring-forward gap is invalid.
            continue
        end_limit = max(candidate.astimezone(timezone.utc) for candidate in end_candidates)

        cursor = local_start
        while cursor + timedelta(minutes=duration) <= local_end:
            for aware_start in localize_candidates(cursor, zone):
                end_instant = aware_start.astimezone(timezone.utc) + timedelta(minutes=duration)
                if end_instant <= end_limit:
                    start_utc = utc_iso(aware_start)
                    end_utc = utc_iso(end_instant)
                    doctor_id = str(schedule["user_id"])
                    consultation_id = int(schedule["consultation_type_id"])
                    slot_id = f"{doctor_id}#{consultation_id}#{start_utc}"
                    expiry = int(datetime.combine(
                        target_day + timedelta(days=90), dt_time.min,
                        tzinfo=timezone.utc
                    ).timestamp())
                    # A timed blackout disables any slot overlapping its interval.
                    slot_end_local = cursor + timedelta(minutes=duration)
                    timed_blocked = any(
                        isinstance(block, dict)
                        and not bool(block.get("is_full_day", 1))
                        and cursor.time() < mysql_time(block["end_time"])
                        and mysql_time(block["start_time"]) < slot_end_local.time()
                        for block in day_blackouts
                    )
                    slots.append({
                        "slotId": slot_id,
                        "doctorId": doctor_id,
                        "consultationTypeId": str(consultation_id),
                        "startUtc": start_utc,
                        "endUtc": end_utc,
                        "localDate": target_day.isoformat(),
                        "timezone": timezone_name,
                        "utcOffset": aware_start.strftime("%z"),
                        "localStartTime": cursor.strftime("%H:%M:%S"),
                        "durationMinutes": duration,
                        "capacity": capacity,
                        "bookedCount": 0,
            "version": 0,
                        "status": "BLACKOUT" if timed_blocked else slot_status,
                        "source": "MATERIALIZED",
                        "expiresAt": expiry,
                        "createdAt": int(time.time()),
                        "updatedAt": int(time.time()),
                    })
            cursor += timedelta(minutes=duration)
    return slots


def _query_slots_for_doctor(table, doctor_id, date_from, date_to):
    """Query only the UTC envelope that can contain the requested local dates."""
    lower = utc_iso(datetime.combine(date_from - timedelta(days=2), dt_time.min, tzinfo=timezone.utc))
    upper = utc_iso(datetime.combine(date_to + timedelta(days=2), dt_time.max, tzinfo=timezone.utc))
    result = table.query(
        IndexName="gsi-doctor-time",
        KeyConditionExpression=Key("doctorId").eq(doctor_id) & Key("startUtc").between(lower, upper),
    )
    items = list(result.get("Items", []))
    while result.get("LastEvaluatedKey"):
        result = table.query(
            IndexName="gsi-doctor-time",
            KeyConditionExpression=Key("doctorId").eq(doctor_id) & Key("startUtc").between(lower, upper),
            ExclusiveStartKey=result["LastEvaluatedKey"],
        )
        items.extend(result.get("Items", []))
    return items


def _put_slot(table, item):
    """Create once; reopen only a previously cancelled, still-unbooked slot."""
    try:
        table.put_item(Item=item, ConditionExpression="attribute_not_exists(slotId)")
        return "created"
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code")
        if code != "ConditionalCheckFailedException":
            raise

    # An existing unbooked generated slot may change between OPEN, BLACKOUT
    # and CANCELLED. Never overwrite booked/full/manual records.
    try:
        table.update_item(
            Key={"slotId": item["slotId"]},
            UpdateExpression=(
                "SET #st=:target, #cap=:capacity, #upd=:now, "
                "#exp=:expiry, #ld=:localDate, #tz=:timezone, "
                "#off=:offset, #lst=:localTime, #end=:end, #dur=:duration, "
                "#ver=if_not_exists(#ver,:zero)+:one REMOVE scheduleRetired"
            ),
            ConditionExpression=(
                "#bc=:zero AND #src=:source "
                "AND (attribute_not_exists(pendingReservations) OR pendingReservations=:zero) "
                "AND attribute_not_exists(heldOfferId) AND startUtc > :current "
                "AND (#st <> :target OR #cap <> :capacity OR #end <> :end OR #dur <> :duration "
                "OR attribute_not_exists(#end) OR attribute_not_exists(#dur)) "
                "AND #st IN (:open, :cancelled, :blackout)"
            ),
            ExpressionAttributeNames={
                "#st": "status", "#src": "source", "#cap": "capacity",
                "#upd": "updatedAt", "#exp": "expiresAt", "#ld": "localDate",
                "#tz": "timezone", "#off": "utcOffset",
                "#lst": "localStartTime", "#bc": "bookedCount",
                "#end": "endUtc", "#dur": "durationMinutes", "#ver": "version",
            },
            ExpressionAttributeValues={
                ":target": item["status"], ":capacity": item["capacity"],
                ":now": int(time.time()), ":expiry": item["expiresAt"],
                ":localDate": item["localDate"], ":timezone": item["timezone"],
                ":offset": item["utcOffset"], ":localTime": item["localStartTime"],
                ":end": item["endUtc"], ":duration": item["durationMinutes"],
                ":one": 1, ":current": utc_iso(datetime.now(timezone.utc)),
                ":zero": 0, ":source": "MATERIALIZED",
                ":open": "OPEN", ":cancelled": "CANCELLED", ":blackout": "BLACKOUT",
            },
        )
        return "reopened"
    except ClientError as update_exc:
        if update_exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return "existing"
        raise


def _reconcile_window(table, doctor_id, date_from, date_to, expected_ids):
    """Cancel stale open/unbooked generated slots inside this date range only."""
    cancelled = 0
    preserved_booked = 0
    now_iso = utc_iso(datetime.now(timezone.utc))
    now_epoch = int(time.time())

    for slot in _query_slots_for_doctor(table, doctor_id, date_from, date_to):
        local_date_value = slot.get("localDate")
        if not local_date_value:
            continue
        try:
            local_day = date.fromisoformat(str(local_date_value)[:10])
        except ValueError:
            continue
        if not date_from <= local_day <= date_to:
            continue
        if slot.get("source") != "MATERIALIZED":
            continue
        expected = expected_ids.get(slot["slotId"])
        if expected and slot.get("endUtc") == expected["endUtc"] and int(slot.get("durationMinutes", 0)) == int(expected["durationMinutes"]):
            continue
        # A same-start unbooked interval can be updated in place below.
        if expected and not int(slot.get("bookedCount", 0)):
            continue
        if slot.get("startUtc", "") < now_iso:
            continue
        if int(slot.get("bookedCount", 0)) > 0:
            preserved_booked += 1
        if slot.get("status") not in ("OPEN", "BLACKOUT"):
            continue

        try:
            table.update_item(
                Key={"slotId": slot["slotId"]},
                UpdateExpression="SET #st=:cancelled, #upd=:now, #ver=if_not_exists(#ver,:zero)+:one, scheduleRetired=:retired",
                ConditionExpression=(
                    "#st IN (:open, :blackout) AND #src=:source "
                    "AND (attribute_not_exists(pendingReservations) OR pendingReservations=:zero) "
                    "AND attribute_not_exists(heldOfferId) AND startUtc > :current"
                ),
                ExpressionAttributeNames={
                    "#st": "status", "#src": "source",
                    "#upd": "updatedAt", "#ver": "version",
                },
                ExpressionAttributeValues={
                    ":cancelled": "CANCELLED", ":now": now_epoch, ":retired": True,
                    ":one": 1, ":current": now_iso,
                    ":zero": 0, ":open": "OPEN", ":blackout": "BLACKOUT",
                    ":source": "MATERIALIZED",
                },
            )
            cancelled += 1
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
                raise
    return cancelled, preserved_booked


def _lambda_handler_impl(event, context):
    event = event or {}
    doctor_id = event.get("doctorId")

    # A request may explicitly scope a smaller/larger window, capped at 60 days.
    schedules = fetch_data(doctor_id)
    if event.get("dateFrom"):
        date_from = date.fromisoformat(event["dateFrom"])
    else:
        # Use the first doctor's local date where possible; otherwise UTC.
        if schedules:
            zone_name = schedules[0].get("timezone") or "Asia/Kolkata"
            date_from = datetime.now(ZoneInfo(zone_name)).date()
        else:
            date_from = datetime.now(timezone.utc).date()

    date_to = (
        date.fromisoformat(event["dateTo"])
        if event.get("dateTo")
        else date_from + timedelta(days=int(os.environ.get("SLOT_WINDOW_DAYS", "30")) - 1)
    )
    if date_to < date_from:
        raise ValueError("dateTo must be on or after dateFrom")
    if (date_to - date_from).days > 60:
        raise ValueError("Materialisation window cannot exceed 60 days")

    table = ddb.Table(os.environ["SLOTS_TABLE"])
    doctor_ids = sorted({str(row["user_id"]) for row in schedules})

    # Validate the entire requested date range before writing any slots.
    day = date_from
    while day <= date_to:
        validate_doctor_day(schedules, day)
        day += timedelta(days=1)

    expected_by_doctor = {did: {} for did in doctor_ids}
    generated = []
    day = date_from
    while day <= date_to:
        for schedule in schedules:
            if not schedule.get("is_active", True):
                continue
            for slot in _schedule_slots_for_day(schedule, day):
                generated.append(slot)
                expected_by_doctor[slot["doctorId"]][slot["slotId"]] = slot
        day += timedelta(days=1)

    cancelled = 0
    preserved_booked = 0
    for did in doctor_ids:
        removed, preserved = _reconcile_window(
            table, did, date_from, date_to, expected_by_doctor[did]
        )
        cancelled += removed
        preserved_booked += preserved

    # Refresh known slots from the base table: the doctor/time GSI is eventual.
    existing = {}
    for did in doctor_ids:
        existing[did] = {}
        for row in _query_slots_for_doctor(table, did, date_from, date_to):
            current = table.get_item(Key={"slotId": row["slotId"]}, ConsistentRead=True).get("Item")
            if current:
                existing[did][current["slotId"]] = current

    created = reopened = deferred = 0
    now_iso = utc_iso(datetime.now(timezone.utc))
    for item in sorted(generated, key=lambda row: (row["doctorId"], row["startUtc"])):
        if item["startUtc"] <= now_iso:
            continue
        known = existing[item["doctorId"]]
        # Do not open a new interval over a preserved booking, hold, manual
        # slot or other still-open interval. Retry on the next materialization.
        if item["status"] == "OPEN" and any(
            other["slotId"] != item["slotId"]
            and (other.get("status") in ("OPEN", "CANCELLING")
                 or int(other.get("bookedCount", 0)) > 0
                 or int(other.get("pendingReservations", 0)) > 0
                 or bool(other.get("heldOfferId")))
            and item["startUtc"] < other.get("endUtc", "")
            and other.get("startUtc", "") < item["endUtc"]
            for other in known.values()
        ):
            deferred += 1
            continue
        outcome = _put_slot(table, item)
        if outcome == "created":
            created += 1
        elif outcome == "reopened":
            reopened += 1
        current = table.get_item(Key={"slotId": item["slotId"]}, ConsistentRead=True).get("Item")
        if current:
            known[item["slotId"]] = current

    result = {
        "status": "ok",
        "doctorId": str(doctor_id) if doctor_id else None,
        "created": created,
        "reopened": reopened,
        "examined": len(generated),
        "deferredOverlaps": deferred,
        "cancelled": cancelled,
        "preservedBooked": preserved_booked,
        "windowStart": date_from.isoformat(),
        "windowEnd": date_to.isoformat(),
    }
    log.info(json.dumps({"event": "slot_materialisation_complete", **result}))
    return result

def lambda_handler(event, context):
    event = event or {}
    request_id = getattr(context, "aws_request_id", None)
    log.info(json.dumps({
        "event": "slot_materialisation_started",
        "service": "slot-materializer",
        "requestId": request_id,
        "doctorId": str(event.get("doctorId")) if event.get("doctorId") is not None else None,
        "dateFrom": event.get("dateFrom"),
        "dateTo": event.get("dateTo"),
    }))
    try:
        result = _lambda_handler_impl(event, context)
        log.info(json.dumps({
            "event": "slot_materialisation_succeeded",
            "service": "slot-materializer",
            "status": "SUCCEEDED",
            "statusCode": 200,
            "requestId": request_id,
            **result,
        }, default=str))
        return result
    except (ValueError, TypeError) as exc:
        log.warning(json.dumps({
            "event": "slot_materialisation_rejected",
            "service": "slot-materializer",
            "status": "REJECTED",
            "statusCode": 400,
            "requestId": request_id,
            "reasonType": type(exc).__name__,
            "reason": str(exc),
        }))
        raise
    except Exception as exc:
        log.exception(json.dumps({
            "event": "slot_materialisation_failed",
            "service": "slot-materializer",
            "status": "FAILED",
            "statusCode": 500,
            "requestId": request_id,
            "errorType": type(exc).__name__,
        }))
        raise

