"""MediSlot Milestone 6 workflow handlers.

All application identifiers are numeric or deterministic composite strings; no UUIDs.
The handlers are designed for Step Functions Standard executions and scheduled jobs.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

import boto3
import pymysql
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

LOG = logging.getLogger()
LOG.setLevel(logging.INFO)
_DDB = None
_DDB_CLIENT = None
_SSM = None
_EVENTS = None
_CW = None


def _region() -> str:
    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
    if not region:
        raise RuntimeError("AWS_REGION or AWS_DEFAULT_REGION must be configured")
    return region


def _ddb():
    global _DDB
    if _DDB is None:
        _DDB = boto3.resource("dynamodb", region_name=_region())
    return _DDB


def _table(env: str):
    name = os.environ.get(env)
    if not name:
        raise RuntimeError(f"Missing environment variable {env}")
    return _ddb().Table(name)


def _ssm():
    global _SSM
    if _SSM is None:
        _SSM = boto3.client("ssm", region_name=_region())
    return _SSM


def _events():
    global _EVENTS
    if _EVENTS is None:
        _EVENTS = boto3.client("events", region_name=_region())
    return _EVENTS


def _cw():
    global _CW
    if _CW is None:
        _CW = boto3.client("cloudwatch", region_name=_region())
    return _CW



def _av(value):
    from boto3.dynamodb.types import TypeSerializer
    return TypeSerializer().serialize(value)


def _av_map(values):
    return {key: _av(value) for key, value in values.items()}


def _transact(items):
    global _DDB_CLIENT
    if _DDB_CLIENT is None:
        _DDB_CLIENT = boto3.client("dynamodb", region_name=_region())
    _DDB_CLIENT.transact_write_items(TransactItems=items)


def _now() -> int:
    return int(time.time())


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _metric(name: str, value: float = 1) -> None:
    try:
        _cw().put_metric_data(Namespace="MediSlot/Workflow", MetricData=[{
            "MetricName": name, "Dimensions": [{"Name": "Environment", "Value": os.environ.get("ENVIRONMENT", "dev")}],
            "Unit": "Count", "Value": float(value), "Timestamp": datetime.now(timezone.utc),
        }])
    except Exception:
        LOG.exception("METRIC_PUBLISH_FAILED metric=%s", name)


def _db():
    env = os.environ.get("ENVIRONMENT", "dev")
    def parameter(key: str, default: str, decrypt: bool = False) -> str:
        name = os.environ.get(key, default)
        return _ssm().get_parameter(Name=name, WithDecryption=decrypt)["Parameter"]["Value"]
    return pymysql.connect(
        host=parameter("DB_HOST_PARAMETER", f"/medislot/{env}/db/host"),
        port=int(parameter("DB_PORT_PARAMETER", f"/medislot/{env}/db/port")),
        user=os.environ["DB_USER"],
        password=parameter("DB_PASSWORD_PARAMETER", f"/medislot/{env}/db/app-password", True),
        database=os.environ.get("DB_NAME", "medislot"),
        connect_timeout=5, read_timeout=15, write_timeout=15,
        autocommit=False, cursorclass=pymysql.cursors.DictCursor,
    )


def _insert_outbox(cursor, kind: str, detail: dict[str, Any]) -> None:
    if detail.get("appointmentId") and detail.get("eventOrInterval"):
        identity = f"{detail['appointmentId']}#{detail['eventOrInterval']}"
    elif detail.get("appointmentId") and detail.get("rescheduleId"):
        identity = f"{detail['appointmentId']}#{detail['rescheduleId']}"
    else:
        identity = detail.get("appointmentId") or detail.get("offerId") or detail.get("slotId") or str(detail.get("rescheduleId", "workflow"))
    event_key = f"{kind}#{identity}#{detail.get('reason', '')}"[:255]
    cursor.execute("INSERT INTO event_outbox (event_type,event_key,payload_json,status) VALUES (%s,%s,%s,'PENDING') ON DUPLICATE KEY UPDATE event_id=LAST_INSERT_ID(event_id)",
                   (kind, event_key, json.dumps(detail, default=str)))


def _emit(kind: str, detail: dict[str, Any]) -> None:
    """Persist event in the RDS outbox; dispatcher retries EventBridge publication."""
    conn = _db()
    try:
        with conn.cursor() as cur:
            _insert_outbox(cur, kind, detail)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _error(code: str, message: str):
    raise RuntimeError(f"{code}: {message}")


def claim_target(event: dict, context=None):
    """Atomically claim target capacity and persist its idempotency marker."""
    slot_id, rid = str(event["targetSlotId"]), str(event["rescheduleId"])
    marker = f"RESCHEDULE#{rid}#TARGET_CLAIMED"
    idem = _table("IDEMPOTENCY_TABLE")
    if idem.get_item(Key={"idemKey": marker}, ConsistentRead=True).get("Item"):
        return {**event, "targetClaimed": True}
    now = _now()
    try:
        _transact([
            {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": slot_id}),
                "UpdateExpression": "SET bookedCount=if_not_exists(bookedCount,:zero)+:one, pendingReservations=if_not_exists(pendingReservations,:zero)+:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now",
                "ConditionExpression": "attribute_exists(slotId) AND #st=:open AND bookedCount < #cap AND startUtc > :now AND (attribute_not_exists(heldOfferId) OR holdExpiresAt <= :epoch)",
                "ExpressionAttributeNames": {"#st": "status", "#cap": "capacity"}, "ExpressionAttributeValues": _av_map({":zero": 0, ":one": 1, ":open": "OPEN", ":now": _now_iso(), ":epoch": now})}},
            {"Put": {"TableName": os.environ["IDEMPOTENCY_TABLE"], "Item": _av_map({"idemKey": marker, "status": "CLAIMED", "createdAt": now, "expiresAt": now+604800}), "ConditionExpression": "attribute_not_exists(idemKey)"}},
        ])
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "TransactionCanceledException":
            if idem.get_item(Key={"idemKey": marker}, ConsistentRead=True).get("Item"):
                return {**event, "targetClaimed": True}
            _error("TARGET_UNAVAILABLE", "Target slot is not available")
        raise
    return {**event, "targetClaimed": True}


def update_appointment(event: dict, context=None):
    """Move the single RDS appointment row after target seat has been claimed."""
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT appointment_id, patient_user_id, doctor_user_id, slot_id,
                                  slot_start_utc, slot_end_utc, status, reschedule_count, last_reschedule_id,
                                  reschedule_in_progress, reschedule_request_id
                           FROM appointments WHERE appointment_id=%s AND patient_user_id=%s FOR UPDATE""",
                        (int(event["appointmentId"]), int(event["patientId"])))
            row = cur.fetchone()
            if not row:
                _error("APPOINTMENT_NOT_FOUND", "Appointment does not belong to this patient")
            if row["status"] not in ("booked", "confirmed"):
                _error("APPOINTMENT_CHANGED", "Appointment is no longer active")
            if not bool(row.get("reschedule_in_progress")) or row.get("reschedule_request_id") != event["rescheduleId"]:
                _error("RESCHEDULE_LOCK_LOST", "Reschedule request no longer owns the appointment lock")
            if row["slot_id"] == event["targetSlotId"]:
                if row.get("last_reschedule_id") == event["rescheduleId"]:
                    conn.commit()
                    return {**event, "appointmentUpdated": True}
                _error("APPOINTMENT_ALREADY_RESCHEDULED", "Another reschedule execution already moved this appointment")
            if row["slot_id"] != event["originalSlotId"] or row["status"] not in ("booked", "confirmed"):
                _error("APPOINTMENT_CHANGED", "Appointment changed before reschedule could complete")
            if int(row.get("reschedule_count", 0)) >= 2:
                _error("RESCHEDULE_LIMIT", "Maximum reschedule attempts reached")
            original_start = row["slot_start_utc"]
            if original_start.tzinfo is None:
                original_start = original_start.replace(tzinfo=timezone.utc)
            if original_start <= datetime.now(timezone.utc) + timedelta(hours=6):
                _error("RESCHEDULE_CUTOFF", "Rescheduling is allowed only more than six hours before start")
            target_start = datetime.fromisoformat(str(event["targetStartUtc"]).replace("Z", "+00:00"))
            if target_start <= datetime.now(timezone.utc):
                _error("TARGET_IN_PAST", "Target slot has already started")
            cur.execute("""UPDATE appointments
                           SET slot_id=%s, slot_start_utc=%s, slot_end_utc=%s,
                               reschedule_count=reschedule_count+1, last_reschedule_id=%s,
                               updated_at=CURRENT_TIMESTAMP(3)
                           WHERE appointment_id=%s AND patient_user_id=%s
                             AND slot_id=%s AND status IN ('booked','confirmed')
                             AND reschedule_count < 2""",
                        (event["targetSlotId"], event["targetStartUtc"].replace("Z", "").replace("T", " "),
                         event["targetEndUtc"].replace("Z", "").replace("T", " "), event["rescheduleId"],
                         int(event["appointmentId"]), int(event["patientId"]), event["originalSlotId"]))
            if cur.rowcount != 1:
                _error("RESCHEDULE_CONFLICT", "Appointment could not be moved")
        conn.commit()
        return {**event, "appointmentUpdated": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



def confirm_target_claim(event: dict, context=None):
    """Convert the target's pending reservation into a confirmed booked seat."""
    marker = f"RESCHEDULE#{event['rescheduleId']}#TARGET_CONFIRMED"
    idem = _table("IDEMPOTENCY_TABLE")
    if idem.get_item(Key={"idemKey": marker}, ConsistentRead=True).get("Item"):
        return {**event, "targetConfirmed": True}
    now = _now()
    _transact([
        {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": str(event["targetSlotId"])}),
            "UpdateExpression": "SET pendingReservations=pendingReservations-:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now",
            "ConditionExpression": "pendingReservations >= :one AND bookedCount <= #cap AND #st IN (:open,:full)",
            "ExpressionAttributeNames": {"#st": "status", "#cap": "capacity"},
            "ExpressionAttributeValues": _av_map({":one": 1, ":zero": 0, ":now": _now_iso(), ":open": "OPEN", ":full": "FULL"})}},
        {"Put": {"TableName": os.environ["IDEMPOTENCY_TABLE"],
            "Item": _av_map({"idemKey": marker, "status": "CONFIRMED", "createdAt": now, "expiresAt": now+604800}),
            "ConditionExpression": "attribute_not_exists(idemKey)"}},
    ])
    return {**event, "targetConfirmed": True}


def release_original(event: dict, context=None):
    """Release the original seat while holding the appointment row lock."""
    if os.environ.get("ENVIRONMENT") == "test" and event.get("testForceReleaseFailure"):
        _error("ORIGINAL_RELEASE_FAILED", "Forced release failure for CI Test 3")
    marker = f"RESCHEDULE#{event['rescheduleId']}#ORIGINAL_RELEASED"
    idem = _table("IDEMPOTENCY_TABLE")
    if idem.get_item(Key={"idemKey": marker}, ConsistentRead=True).get("Item"):
        return {**event, "originalReleased": True}
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT slot_id, status, reschedule_in_progress, reschedule_request_id
                           FROM appointments WHERE appointment_id=%s AND patient_user_id=%s FOR UPDATE""",
                        (int(event["appointmentId"]), int(event["patientId"])))
            row = cur.fetchone()
            if (not row or row["slot_id"] != event["targetSlotId"]
                    or row["status"] not in ("booked", "confirmed")
                    or not bool(row.get("reschedule_in_progress"))
                    or row.get("reschedule_request_id") != event["rescheduleId"]):
                _error("APPOINTMENT_CHANGED", "Appointment is no longer owned by this reschedule")
        now = _now()
        _transact([
            {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": str(event["originalSlotId"])}),
                "UpdateExpression": "SET bookedCount=bookedCount-:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now",
                "ConditionExpression": "attribute_exists(slotId) AND bookedCount >= :one",
                "ExpressionAttributeValues": _av_map({":one": 1, ":zero": 0, ":now": _now_iso()})}},
            {"Put": {"TableName": os.environ["IDEMPOTENCY_TABLE"],
                "Item": _av_map({"idemKey": marker, "status": "RELEASED", "createdAt": now, "expiresAt": now+604800}),
                "ConditionExpression": "attribute_not_exists(idemKey)"}},
        ])
        conn.commit()
        return {**event, "originalReleased": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def restore_original(event: dict, context=None):
    """Restore the original slot counter if the release task committed before timing out."""
    released_key = f"RESCHEDULE#{event['rescheduleId']}#ORIGINAL_RELEASED"
    restored_key = f"RESCHEDULE#{event['rescheduleId']}#ORIGINAL_RESTORED"
    idem = _table("IDEMPOTENCY_TABLE")
    released = idem.get_item(Key={"idemKey": released_key}, ConsistentRead=True).get("Item")
    if not released:
        return {**event, "originalRestored": True, "restoreWasNeeded": False}
    if idem.get_item(Key={"idemKey": restored_key}, ConsistentRead=True).get("Item"):
        return {**event, "originalRestored": True}
    now = _now()
    _transact([
        {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": str(event["originalSlotId"])}),
            "UpdateExpression": "SET bookedCount=if_not_exists(bookedCount,:zero)+:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now",
            "ConditionExpression": "attribute_exists(slotId) AND #st IN (:open,:full,:cancelling)",
            "ExpressionAttributeNames": {"#st": "status"},
            "ExpressionAttributeValues": _av_map({":zero": 0, ":one": 1, ":now": _now_iso(), ":open": "OPEN", ":full": "FULL", ":cancelling": "CANCELLING"})}},
        {"Put": {"TableName": os.environ["IDEMPOTENCY_TABLE"],
            "Item": _av_map({"idemKey": restored_key, "status": "RESTORED", "createdAt": now, "expiresAt": now+604800}),
            "ConditionExpression": "attribute_not_exists(idemKey)"}},
    ])
    return {**event, "originalRestored": True}


def revert_appointment(event: dict, context=None):
    """Restore the RDS appointment and clear its reschedule lock on any failed saga path."""
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT slot_id, last_reschedule_id, status,
                                  reschedule_in_progress, reschedule_request_id
                           FROM appointments WHERE appointment_id=%s AND patient_user_id=%s FOR UPDATE""",
                        (int(event["appointmentId"]), int(event["patientId"])))
            row = cur.fetchone()
            if not row:
                _error("APPOINTMENT_NOT_FOUND", "Appointment disappeared during compensation")
            if row.get("reschedule_request_id") == event["rescheduleId"] and bool(row.get("reschedule_in_progress")):
                if row["slot_id"] == event["targetSlotId"]:
                    if row["status"] not in ("booked", "confirmed"):
                        _error("APPOINTMENT_CANCELLED_DURING_SAGA", "Appointment became inactive during compensation")
                    cur.execute("""UPDATE appointments
                                   SET slot_id=%s, slot_start_utc=%s, slot_end_utc=%s,
                                       reschedule_count=GREATEST(reschedule_count-1,0), last_reschedule_id=%s,
                                       reschedule_in_progress=0, reschedule_request_id=NULL,
                                       updated_at=CURRENT_TIMESTAMP(3)
                                   WHERE appointment_id=%s AND patient_user_id=%s AND slot_id=%s""",
                                (event["originalSlotId"], event["originalStartUtc"].replace("Z", "").replace("T", " "),
                                 event["originalEndUtc"].replace("Z", "").replace("T", " "), event.get("originalLastRescheduleId"),
                                 int(event["appointmentId"]), int(event["patientId"]), event["targetSlotId"]))
                elif row["slot_id"] == event["originalSlotId"]:
                    cur.execute("""UPDATE appointments SET reschedule_in_progress=0, reschedule_request_id=NULL,
                                       updated_at=CURRENT_TIMESTAMP(3)
                                   WHERE appointment_id=%s AND patient_user_id=%s AND reschedule_request_id=%s""",
                                (int(event["appointmentId"]), int(event["patientId"]), event["rescheduleId"]))
                else:
                    _error("APPOINTMENT_CHANGED", "Appointment moved to an unexpected slot during compensation")
            elif row["slot_id"] == event["originalSlotId"] and row.get("last_reschedule_id") == event.get("originalLastRescheduleId"):
                # Idempotent retry after the lock was already cleared.
                pass
            else:
                _error("RESCHEDULE_LOCK_LOST", "Cannot safely compensate an appointment not owned by this saga")
        conn.commit()
        return {**event, "appointmentReverted": True}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def compensate_target(event: dict, context=None):
    """Release the target claim exactly once, including a still-pending drain reservation."""
    idem = _table("IDEMPOTENCY_TABLE")
    marker = f"RESCHEDULE#{event['rescheduleId']}#TARGET_COMPENSATED"
    if idem.get_item(Key={"idemKey": marker}, ConsistentRead=True).get("Item"):
        return {**event, "targetCompensated": True}
    claim = idem.get_item(Key={"idemKey": f"RESCHEDULE#{event['rescheduleId']}#TARGET_CLAIMED"}, ConsistentRead=True).get("Item")
    if not claim:
        return {**event, "targetCompensated": True, "targetClaimWasAbsent": True}
    confirmed = idem.get_item(Key={"idemKey": f"RESCHEDULE#{event['rescheduleId']}#TARGET_CONFIRMED"}, ConsistentRead=True).get("Item")
    now = _now()
    if confirmed:
        update_expression = "SET bookedCount=bookedCount-:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now"
        condition_expression = "bookedCount >= :one"
    else:
        update_expression = "SET bookedCount=bookedCount-:one, pendingReservations=pendingReservations-:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now"
        condition_expression = "bookedCount >= :one AND pendingReservations >= :one"
    _transact([
        {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": str(event["targetSlotId"])}),
            "UpdateExpression": update_expression, "ConditionExpression": condition_expression,
            "ExpressionAttributeValues": _av_map({":one": 1, ":zero": 0, ":now": _now_iso()})}},
        {"Put": {"TableName": os.environ["IDEMPOTENCY_TABLE"],
            "Item": _av_map({"idemKey": marker, "status": "COMPENSATED", "createdAt": now, "expiresAt": now+604800}),
            "ConditionExpression": "attribute_not_exists(idemKey)"}},
    ])
    _metric("ReschedulesCompensated")
    return {**event, "targetCompensated": True}


def finalize_reschedule(event: dict, context=None):
    """Clear the appointment lock and atomically persist success events in the RDS outbox."""
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT slot_id, status, last_reschedule_id,
                                  reschedule_in_progress, reschedule_request_id
                           FROM appointments WHERE appointment_id=%s AND patient_user_id=%s FOR UPDATE""",
                        (int(event["appointmentId"]), int(event["patientId"])))
            row = cur.fetchone()
            if not row:
                _error("APPOINTMENT_NOT_FOUND", "Appointment not found during finalization")
            if row["slot_id"] != event["targetSlotId"] or row["status"] not in ("booked", "confirmed") or row.get("last_reschedule_id") != event["rescheduleId"]:
                _error("RESCHEDULE_FINALIZE_CONFLICT", "Appointment does not match the completed reschedule")
            if bool(row.get("reschedule_in_progress")):
                if row.get("reschedule_request_id") != event["rescheduleId"]:
                    _error("RESCHEDULE_LOCK_LOST", "Another request owns the appointment lock")
                cur.execute("""UPDATE appointments SET reschedule_in_progress=0, reschedule_request_id=NULL,
                                   updated_at=CURRENT_TIMESTAMP(3)
                               WHERE appointment_id=%s AND patient_user_id=%s AND reschedule_request_id=%s""",
                            (int(event["appointmentId"]), int(event["patientId"]), event["rescheduleId"]))
            rescheduled_detail = {
                "appointmentId": int(event["appointmentId"]), "patientId": int(event["patientId"]),
                "doctorId": int(event["doctorId"]), "oldSlotId": event["originalSlotId"],
                "newSlotId": event["targetSlotId"], "newStartUtc": event["targetStartUtc"],
                "newEndUtc": event["targetEndUtc"], "rescheduleCount": int(event["rescheduleCount"]),
                "rescheduleId": str(event["rescheduleId"]), "eventOrInterval": f"RESCHEDULE_{int(event['rescheduleCount'])}",
            }
            seat_freed_detail = {"slotId": event["originalSlotId"], "doctorId": int(event["doctorId"]),
                "appointmentId": int(event["appointmentId"]), "rescheduleId": str(event["rescheduleId"]),
                "startUtc": event["originalStartUtc"], "reason": "APPOINTMENT_RESCHEDULED"}
            _insert_outbox(cur, "AppointmentRescheduled", rescheduled_detail)
            _insert_outbox(cur, "SlotSeatFreed", seat_freed_detail)
        conn.commit()
        return {**event, "rescheduleStatus": "SUCCEEDED"}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()



def _ensure_waitlist_counter(patient_id: str):
    counters = _table("WAITLIST_COUNTERS_TABLE")
    existing = counters.get_item(Key={"patientId": str(patient_id)}, ConsistentRead=True).get("Item")
    if existing:
        return int(existing.get("waitlistCount", 0))
    rows = []
    query = _table("WAITLIST_TABLE").query(IndexName="gsi-patient",
        KeyConditionExpression=Key("patientId").eq(str(patient_id)),
        FilterExpression=Attr("status").is_in(["WAITING", "OFFERED"]))
    rows.extend(query.get("Items", []))
    while query.get("LastEvaluatedKey"):
        query = _table("WAITLIST_TABLE").query(IndexName="gsi-patient",
            KeyConditionExpression=Key("patientId").eq(str(patient_id)),
            FilterExpression=Attr("status").is_in(["WAITING", "OFFERED"]),
            ExclusiveStartKey=query["LastEvaluatedKey"])
        rows.extend(query.get("Items", []))
    try:
        counters.put_item(Item={"patientId": str(patient_id), "waitlistCount": len(rows)},
                          ConditionExpression=Attr("patientId").not_exists())
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "ConditionalCheckFailedException":
            raise
    current = counters.get_item(Key={"patientId": str(patient_id)}, ConsistentRead=True).get("Item") or {}
    return int(current.get("waitlistCount", len(rows)))


def _waiters(slot_id: str):
    table = _table("WAITLIST_TABLE")
    response = table.query(KeyConditionExpression=Key("slotId").eq(slot_id))
    rows = list(response.get("Items", []))
    while response.get("LastEvaluatedKey"):
        response = table.query(KeyConditionExpression=Key("slotId").eq(slot_id), ExclusiveStartKey=response["LastEvaluatedKey"])
        rows.extend(response.get("Items", []))
    return sorted((x for x in rows if x.get("status") == "WAITING"), key=lambda x: x.get("joinedAt", ""))


def promote_waitlist(event: dict, context=None):
    """Acquire the slot's single hold marker before creating an offer; concurrent promoters lose safely."""
    slot_id = str(event["slotId"])
    now = _now()
    slots = _table("SLOTS_TABLE")
    offers = _table("HOLD_OFFERS_TABLE")
    slot = slots.get_item(Key={"slotId": slot_id}, ConsistentRead=True).get("Item")
    if not slot or slot.get("status") != "OPEN" or int(slot.get("bookedCount", 0)) >= int(slot.get("capacity", 0)):
        return {"slotId": slot_id, "offerIssued": False, "reason": "NO_FREE_SEAT"}
    if slot.get("heldOfferId") and int(slot.get("holdExpiresAt", 0)) > now:
        live_offer = offers.get_item(Key={"offerId": slot["heldOfferId"]}, ConsistentRead=True).get("Item") or {}
        if live_offer.get("status") == "ACTIVE":
            # Recreate the notification outbox event safely if the previous attempt
            # committed the hold but failed before writing the event.
            _emit("WaitlistOfferIssued", {"offerId": live_offer["offerId"], "slotId": slot_id,
                                           "patientId": int(live_offer["patientId"]), "expiresAt": int(live_offer["expiresAt"])})
            return {"slotId": slot_id, "offerId": slot["heldOfferId"], "alreadyLive": True}
    duration = int(os.environ.get("HOLD_DURATION_SECONDS", "900"))
    for entry in _waiters(slot_id):
        offer_id = f"O#{slot_id}#{entry['patientId']}#{now}"
        expires = now + duration
        offer_created = False
        try:
            slots.update_item(
                Key={"slotId": slot_id},
                UpdateExpression="SET heldOfferId=:offer, heldBucket=:bucket, holdExpiresAt=:expiry",
                ConditionExpression="#st=:open AND bookedCount < #cap AND (attribute_not_exists(heldOfferId) OR holdExpiresAt <= :now)",
                ExpressionAttributeNames={"#st": "status", "#cap": "capacity"},
                ExpressionAttributeValues={":offer": offer_id, ":bucket": "ACTIVE", ":expiry": expires, ":open": "OPEN", ":now": now},
            )
            offers.put_item(Item={"offerId": offer_id, "slotId": slot_id, "patientId": str(entry["patientId"]),
                                  "waitlistKey": entry["waitlistKey"], "status": "ACTIVE", "activeBucket": "ACTIVE",
                                  "issuedAt": now, "expiresAt": expires, "ttlAt": expires + 604800}, ConditionExpression=Attr("offerId").not_exists())
            offer_created = True
            _table("WAITLIST_TABLE").update_item(
                Key={"slotId": slot_id, "waitlistKey": entry["waitlistKey"]},
                UpdateExpression="SET #s=:offered, offerId=:offer, offerExpiresAt=:expiry",
                ConditionExpression="#s=:waiting", ExpressionAttributeNames={"#s": "status"},
                ExpressionAttributeValues={":offered": "OFFERED", ":waiting": "WAITING", ":offer": offer_id, ":expiry": expires},
            )
            _metric("WaitlistPromotions")
            _emit("WaitlistOfferIssued", {"offerId": offer_id, "slotId": slot_id,
                                           "patientId": int(entry["patientId"]), "expiresAt": expires})
            return {"slotId": slot_id, "offerId": offer_id, "patientId": int(entry["patientId"]), "expiresAt": expires}
        except ClientError:
            # Roll back a partially-created offer and only release our own marker;
            # never clear a concurrent winner's hold.
            if offer_created:
                try:
                    offers.update_item(Key={"offerId": offer_id},
                        UpdateExpression="SET #s=:failed, ttlAt=:ttl REMOVE activeBucket",
                        ConditionExpression="#s=:active", ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":failed": "FAILED", ":active": "ACTIVE", ":ttl": _now()+604800})
                except ClientError:
                    LOG.exception("WAITLIST_OFFER_COMPENSATION_FAILED offerId=%s", offer_id)
            try:
                slots.update_item(Key={"slotId": slot_id}, UpdateExpression="REMOVE heldOfferId, heldBucket, holdExpiresAt",
                                  ConditionExpression="heldOfferId=:offer", ExpressionAttributeValues={":offer": offer_id})
            except ClientError:
                pass
            continue
    return {"slotId": slot_id, "offerIssued": False, "reason": "WAITLIST_EMPTY"}


def expire_offers(event: dict, context=None):
    """Expire due offers, release only their matching slot marker, then promote the next patient."""
    now = _now()
    offers = _table("HOLD_OFFERS_TABLE")
    response = offers.query(IndexName="gsi-active", KeyConditionExpression=Key("activeBucket").eq("ACTIVE") & Key("expiresAt").lte(now))
    expired = list(response.get("Items", []))
    while response.get("LastEvaluatedKey"):
        response = offers.query(IndexName="gsi-active", KeyConditionExpression=Key("activeBucket").eq("ACTIVE") & Key("expiresAt").lte(now),
                                ExclusiveStartKey=response["LastEvaluatedKey"])
        expired.extend(response.get("Items", []))
    count = 0
    for item in expired:
        try:
            _ensure_waitlist_counter(str(item["patientId"]))
            # expiresAt <= now is terminal for acceptance, so recording this event
            # before the conditional state transition cannot announce a valid live offer.
            _emit("WaitlistOfferExpired", {"offerId": item["offerId"], "slotId": item["slotId"],
                                            "patientId": int(item["patientId"])})
            transaction = [
                {"Update": {"TableName": os.environ["HOLD_OFFERS_TABLE"], "Key": _av_map({"offerId": item["offerId"]}),
                    "UpdateExpression": "SET #s=:expired, ttlAt=:ttl REMOVE activeBucket",
                    "ConditionExpression": "#s=:active AND expiresAt <= :now",
                    "ExpressionAttributeNames": {"#s": "status"},
                    "ExpressionAttributeValues": _av_map({":expired": "EXPIRED", ":active": "ACTIVE", ":now": now, ":ttl": now+604800})}},
                {"Update": {"TableName": os.environ["WAITLIST_TABLE"],
                    "Key": _av_map({"slotId": item["slotId"], "waitlistKey": item["waitlistKey"]}),
                    "UpdateExpression": "SET #s=:expired REMOVE offerId, offerExpiresAt",
                    "ConditionExpression": "#s=:offered",
                    "ExpressionAttributeNames": {"#s": "status"},
                    "ExpressionAttributeValues": _av_map({":expired": "EXPIRED", ":offered": "OFFERED"})}},
                {"Update": {"TableName": os.environ["WAITLIST_COUNTERS_TABLE"],
                    "Key": _av_map({"patientId": str(item["patientId"])}),
                    "UpdateExpression": "SET waitlistCount=waitlistCount-:one",
                    "ConditionExpression": "waitlistCount >= :one",
                    "ExpressionAttributeValues": _av_map({":one": 1})}},
            ]
            current_slot = _table("SLOTS_TABLE").get_item(Key={"slotId": item["slotId"]}, ConsistentRead=True).get("Item") or {}
            if current_slot.get("heldOfferId") == item["offerId"]:
                transaction.insert(1, {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": item["slotId"]}),
                    "UpdateExpression": "REMOVE heldOfferId, heldBucket, holdExpiresAt",
                    "ConditionExpression": "heldOfferId=:offer AND holdExpiresAt <= :now",
                    "ExpressionAttributeValues": _av_map({":offer": item["offerId"], ":now": now})}})
            _transact(transaction)
            _metric("OffersExpired")
            count += 1
            promote_waitlist({"slotId": item["slotId"]})
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") != "TransactionCanceledException":
                raise
            LOG.info("OFFER_EXPIRY_RACE offerId=%s", item["offerId"])
    # Recover a process crash after a slot hold was claimed but before the offer row was written.
    slots = _table("SLOTS_TABLE")
    held = slots.query(IndexName="gsi-held-expiry", KeyConditionExpression=Key("heldBucket").eq("ACTIVE") & Key("holdExpiresAt").lte(now))
    for slot in held.get("Items", []):
        try:
            slots.update_item(Key={"slotId": slot["slotId"]}, UpdateExpression="REMOVE heldOfferId, heldBucket, holdExpiresAt",
                ConditionExpression="heldBucket=:active AND holdExpiresAt <= :now",
                ExpressionAttributeValues={":active": "ACTIVE", ":now": now})
            promote_waitlist({"slotId": slot["slotId"]})
        except ClientError:
            LOG.exception("ORPHANED_HOLD_RECOVERY_FAILED slotId=%s", slot.get("slotId"))
    return {"expiredCount": count}


def waitlist_event_consumer(event: dict, context=None):
    """SQS consumer for SlotSeatFreed events; promotion is isolated from notifications."""
    failures = []
    for record in event.get("Records", []):
        try:
            payload = json.loads(record.get("body") or "{}")
            detail = payload.get("detail") or payload
            if (payload.get("detail-type") or detail.get("eventType")) == "SlotSeatFreed" or detail.get("slotId"):
                promote_waitlist({"slotId": str(detail["slotId"])})
        except Exception:
            LOG.exception("WAITLIST_PROMOTION_FAILED messageId=%s", record.get("messageId"))
            failures.append({"itemIdentifier": record.get("messageId")})
    return {"batchItemFailures": failures}


def _appointment_email(patient_id: int):
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT email, name FROM users WHERE user_id=%s AND role='patient'", (patient_id,))
            return cur.fetchone() or {}
    finally:
        conn.close()


def _patient_ids_for_email(email: str, fallback_patient_id: int) -> list[str]:
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM users WHERE role='patient' AND LOWER(email)=LOWER(%s)", (email,))
            ids = [str(int(row["user_id"])) for row in cur.fetchall()]
        if str(fallback_patient_id) not in ids:
            ids.append(str(fallback_patient_id))
        return sorted(set(ids), key=int)
    finally:
        conn.close()


def _dispatch_one(event: dict):
    detail = event.get("detail") or event
    event_type = event.get("detail-type") or detail.get("eventType") or detail.get("notificationType")
    patient_id = detail.get("patientId")
    appointment_id = detail.get("appointmentId")
    offer_id = detail.get("offerId")
    interval = detail.get("eventOrInterval")
    recipient = str(patient_id or detail.get("recipientId") or "")
    identity = str(appointment_id or offer_id or detail.get("slotId") or detail.get("eventId") or "EVENT")
    if not event_type or not recipient:
        _error("INVALID_NOTIFICATION_EVENT", "event type and recipient are required")
    dispatch_key = f"{identity}#{interval or event_type}#{recipient}"
    log_table = _table("DISPATCH_LOG_TABLE")
    now = _now()
    existing = log_table.get_item(Key={"dispatchKey": dispatch_key}, ConsistentRead=True).get("Item")
    if existing and existing.get("status") == "SENT":
        return {"duplicate": True, "dispatchKey": dispatch_key}
    if existing and existing.get("status") == "PENDING" and int(existing.get("leaseUntil", 0)) > now:
        # Do not acknowledge this SQS message while another attempt owns the lease.
        # If that worker crashes, SQS redelivery will retry after the lease expires.
        raise RuntimeError(f"Notification dispatch is currently leased: {dispatch_key}")
    if existing:
        log_table.update_item(Key={"dispatchKey": dispatch_key},
            UpdateExpression="SET #s=:pending, leaseUntil=:lease, updatedAt=:now",
            ConditionExpression="#s=:failed OR (#s=:pending AND leaseUntil <= :now)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":pending": "PENDING", ":failed": "FAILED", ":lease": now+300, ":now": now})
    else:
        try:
            log_table.put_item(Item={"dispatchKey": dispatch_key, "appointmentId": int(appointment_id) if appointment_id else 0,
                                     "eventOrInterval": str(interval or event_type), "recipient": recipient,
                                     "status": "PENDING", "createdAt": now, "leaseUntil": now+300,
                                     "expiresAt": now + int(os.environ.get("DISPATCH_TTL_SECONDS", "7776000"))},
                               ConditionExpression=Attr("dispatchKey").not_exists())
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                return {"duplicate": True, "dispatchKey": dispatch_key}
            raise
    try:
        person = _appointment_email(int(patient_id))
        email = person.get("email")
        if not email:
            raise RuntimeError(f"Patient email not found for patientId={patient_id}")
        notification_copy = {
            "AppointmentBooked": ("Appointment confirmed", "Your MediSlot appointment is confirmed."),
            "AppointmentRescheduled": ("Appointment rescheduled", "Your MediSlot appointment has been rescheduled."),
            "AppointmentCancelled": ("Appointment cancelled", "Your MediSlot appointment has been cancelled. Please review the refund details in MediSlot."),
            "WaitlistOfferIssued": ("A waitlist seat is available", "A seat has opened for you. Open MediSlot to accept the offer before it expires."),
            "WaitlistOfferExpired": ("Waitlist offer expired", "Your waitlist offer has expired. You can join the waitlist again if you still need this slot."),
            "WaitlistOfferAccepted": ("Waitlist offer accepted", "Your waitlist offer was accepted and your appointment is confirmed."),
            "AppointmentReminder24H": ("Appointment reminder", "Your MediSlot appointment is scheduled in 24 hours."),
            "AppointmentReminder2H": ("Appointment reminder", "Your MediSlot appointment is scheduled in 2 hours."),
        }
        default_title, default_message = notification_copy.get(event_type, (f"MediSlot: {event_type}", f"Your MediSlot appointment has an update: {event_type}."))
        title = str(detail.get("title") or default_title)[:100]
        message = str(detail.get("message") or default_message)
        if patient_id:
            conn = _db()
            try:
                with conn.cursor() as cur:
                    cur.execute("""INSERT INTO patient_notifications
                                    (patient_user_id, appointment_id, notification_type, dispatch_key, title, message)
                                    VALUES (%s,%s,%s,%s,%s,%s)
                                    ON DUPLICATE KEY UPDATE notification_id=LAST_INSERT_ID(notification_id)""",
                                (int(patient_id), int(appointment_id) if appointment_id else None,
                                 str(event_type)[:50], dispatch_key, title, message))
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
        sns = boto3.client("sns", region_name=_region())
        topic = os.environ["PATIENT_NOTIFICATIONS_TOPIC_ARN"]
        endpoint = email.strip().lower()
        patient_ids = _patient_ids_for_email(endpoint, int(patient_id))
        filter_policy = json.dumps({"patientId": patient_ids})
        subscriptions = sns.list_subscriptions_by_topic(TopicArn=topic).get("Subscriptions", [])
        matching = [x for x in subscriptions if x.get("Endpoint", "").lower() == endpoint and x.get("Protocol") == "email"]
        LOG.info("NOTIFICATION_SNS_SUBSCRIPTIONS dispatchKey=%s patientId=%s endpoint=%s states=%s",
                 dispatch_key, patient_id, endpoint,
                 [("PENDING" if x.get("SubscriptionArn") == "PendingConfirmation" else "CONFIRMED") for x in matching] or "NONE_FOUND_WILL_SUBSCRIBE")
        if not matching:
            sns.subscribe(TopicArn=topic, Protocol="email", Endpoint=endpoint,
                          Attributes={"FilterPolicy": filter_policy,
                                      "FilterPolicyScope": "MessageAttributes"})
        else:
            for subscription in matching:
                arn = subscription.get("SubscriptionArn")
                if arn and arn != "PendingConfirmation":
                    sns.set_subscription_attributes(SubscriptionArn=arn, AttributeName="FilterPolicy", AttributeValue=filter_policy)
                    sns.set_subscription_attributes(SubscriptionArn=arn, AttributeName="FilterPolicyScope", AttributeValue="MessageAttributes")
        published = sns.publish(TopicArn=topic, Subject=title, Message=f"{title}\n\n{message}\n\nMediSlot",
                    MessageAttributes={"patientId": {"DataType": "String", "StringValue": str(int(patient_id))}})
        LOG.info("NOTIFICATION_SNS_PUBLISHED dispatchKey=%s patientId=%s eventType=%s messageId=%s filter=%s",
                 dispatch_key, patient_id, event_type, published.get("MessageId"), filter_policy)
        log_table.update_item(Key={"dispatchKey": dispatch_key}, UpdateExpression="SET #s=:sent, sentAt=:now REMOVE leaseUntil",
                              ExpressionAttributeNames={"#s": "status"},
                              ExpressionAttributeValues={":sent": "SENT", ":now": _now()})
        _metric("NotificationsDispatched")
        return {"sent": True, "dispatchKey": dispatch_key}
    except Exception:
        # Release a failed claim so SQS retry can try again. If the process dies after SNS
        # accepts the message, the PENDING record suppresses duplicates on redelivery.
        log_table.update_item(Key={"dispatchKey": dispatch_key}, UpdateExpression="SET #s=:failed, failedAt=:now REMOVE leaseUntil",
                              ExpressionAttributeNames={"#s": "status"},
                              ExpressionAttributeValues={":failed": "FAILED", ":now": _now()})
        raise


def dispatch_notification(event: dict, context=None):
    failures = []
    for record in event.get("Records", []):
        try:
            _dispatch_one(json.loads(record.get("body") or "{}"))
        except Exception:
            LOG.exception("NOTIFICATION_DISPATCH_FAILED messageId=%s", record.get("messageId"))
            failures.append({"itemIdentifier": record.get("messageId")})
    if not event.get("Records"):
        return _dispatch_one(event)
    return {"batchItemFailures": failures}


def reminder_dispatcher(event: dict, context=None):
    """Every five minutes, publish deterministic 24h and 2h reminder events from RDS."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    conn = _db()
    published = 0
    try:
        with conn.cursor() as cur:
            for label, low_minutes, high_minutes in (("REMINDER_24H", 23*60+55, 24*60+5), ("REMINDER_2H", 1*60+55, 2*60+5)):
                cur.execute("""SELECT a.appointment_id, a.patient_user_id, a.doctor_user_id,
                                      a.slot_start_utc, a.slot_end_utc, u.name AS patient_name
                               FROM appointments a JOIN users u ON u.user_id=a.patient_user_id
                               WHERE a.status IN ('booked','confirmed')
                                 AND a.slot_start_utc > %s AND a.slot_start_utc <= %s""",
                            (now + timedelta(minutes=low_minutes), now + timedelta(minutes=high_minutes)))
                rows = cur.fetchall()
                for row in rows:
                    reminder_type = "AppointmentReminder24H" if label == "REMINDER_24H" else "AppointmentReminder2H"
                    _emit(reminder_type, {
                        "appointmentId": int(row["appointment_id"]), "patientId": int(row["patient_user_id"]),
                        "doctorId": int(row["doctor_user_id"]), "eventOrInterval": label,
                        "eventType": reminder_type, "title": "Upcoming MediSlot appointment",
                        "message": f"Reminder: your appointment is scheduled in {'24 hours' if label == 'REMINDER_24H' else '2 hours'}.",
                    })
                    published += 1
        conn.commit()
    finally:
        conn.close()
    return {"published": published}


def no_show_sweeper(event: dict, context=None):
    """Every 15 minutes, mark appointments no-show after their slot end plus grace; no event per frozen catalogue."""
    grace = int(os.environ.get("NO_SHOW_GRACE_MINUTES", "30"))
    cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=grace)
    conn = _db()
    changed = 0
    try:
        with conn.cursor() as cur:
            cur.execute("""UPDATE appointments SET status='no_show', active_flag=NULL,
                              updated_at=CURRENT_TIMESTAMP(3)
                           WHERE status IN ('booked','confirmed') AND slot_end_utc <= %s""", (cutoff,))
            changed = int(cur.rowcount)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"markedNoShow": changed, "cutoffUtc": cutoff.isoformat() + "Z"}


def dispatch_outbox(event: dict, context=None):
    """Publish durable event_outbox rows; publication status is recorded only after EventBridge accepts."""
    conn = _db()
    sent = 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT event_id, event_type, payload_json FROM event_outbox WHERE status IN ('PENDING','FAILED') ORDER BY event_id LIMIT 100 FOR UPDATE SKIP LOCKED")
            rows = cur.fetchall()
            for row in rows:
                detail = row["payload_json"]
                if isinstance(detail, str): detail = json.loads(detail)
                detail.setdefault("eventId", int(row["event_id"]))
                detail.setdefault("eventType", str(row["event_type"]))
                detail.setdefault("version", 1)
                detail.setdefault("occurredAt", _now_iso())
                detail.setdefault("correlationId", str(detail.get("rescheduleId") or detail.get("appointmentId") or row["event_id"]))
                result = _events().put_events(Entries=[{
                    "EventBusName": os.environ.get("EVENT_BUS_NAME", "medislot-events"),
                    "Source": "medislot.appointments", "DetailType": row["event_type"],
                    "Time": datetime.now(timezone.utc), "Detail": json.dumps(detail, default=str),
                }])
                if result.get("FailedEntryCount", 0):
                    cur.execute("UPDATE event_outbox SET status='FAILED', attempts=attempts+1, last_error=%s WHERE event_id=%s",
                                (json.dumps(result.get("Entries"), default=str)[:1000], row["event_id"]))
                else:
                    cur.execute("UPDATE event_outbox SET status='SENT', attempts=attempts+1, sent_at=CURRENT_TIMESTAMP(3), last_error=NULL WHERE event_id=%s",
                                (row["event_id"],))
                    sent += 1
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    return {"sent": sent}