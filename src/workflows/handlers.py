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
    # Fence delayed executions against a recovered/replaced appointment lock.
    # Hold the row lock through the DynamoDB claim so recovery cannot race it.
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute("""SELECT slot_id, status, reschedule_in_progress, reschedule_request_id
                           FROM appointments WHERE appointment_id=%s AND patient_user_id=%s FOR UPDATE""",
                        (int(event["appointmentId"]), int(event["patientId"])))
            row = cur.fetchone()
            if (not row or not row.get("reschedule_in_progress")
                    or row.get("reschedule_request_id") != event["rescheduleId"]
                    or row.get("status") not in ("booked", "confirmed")
                    or row.get("slot_id") != event["originalSlotId"]):
                _error("RESCHEDULE_LOCK_LOST", "Reschedule no longer owns the original appointment")
            result = _claim_target_owned(event)
        conn.commit()
        return result
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _claim_target_owned(event: dict):
    slot_id, rid = str(event["targetSlotId"]), str(event["rescheduleId"])
    marker = f"RESCHEDULE#{rid}#TARGET_CLAIMED"
    idem = _table("IDEMPOTENCY_TABLE")
    if idem.get_item(Key={"idemKey": marker}, ConsistentRead=True).get("Item"):
        return {**event, "targetClaimed": True}
    now = _now()
    slot = _table("SLOTS_TABLE").get_item(Key={"slotId": slot_id}, ConsistentRead=True).get("Item") or {}
    version = int(slot.get("version", 0))
    if int(slot.get("capacity", 0)) - int(slot.get("bookedCount", 0)) <= len(_waiters(slot_id)):
        _error("TARGET_UNAVAILABLE", "Available seats are reserved for the waitlist")
    try:
        _transact([
            {"Update": {"TableName": os.environ["SLOTS_TABLE"], "Key": _av_map({"slotId": slot_id}),
                "UpdateExpression": "SET bookedCount=if_not_exists(bookedCount,:zero)+:one, pendingReservations=if_not_exists(pendingReservations,:zero)+:one, version=if_not_exists(version,:zero)+:one, updatedAt=:now",
                "ConditionExpression": "attribute_exists(slotId) AND #st=:open AND bookedCount < #cap AND startUtc > :now AND (attribute_not_exists(heldOfferId) OR holdExpiresAt <= :epoch) AND (attribute_not_exists(version) OR version=:expected)",
                "ExpressionAttributeNames": {"#st": "status", "#cap": "capacity"}, "ExpressionAttributeValues": _av_map({":zero": 0, ":one": 1, ":open": "OPEN", ":now": _now_iso(), ":epoch": now, ":expected": version})}},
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
            if "targetConsultationTypeId" in event:
                cur.execute("""SELECT fee_amount FROM consultation_types WHERE consultation_type_id=%s
                               AND doctor_user_id=%s AND is_active=1 FOR UPDATE""",
                            (event["targetConsultationTypeId"], event["doctorId"]))
                consultation = cur.fetchone()
                if not consultation or Decimal(str(consultation["fee_amount"])) != Decimal(event["targetFee"]):
                    _error("CONSULTATION_CHANGED", "Target consultation or fee changed")
                cur.execute("UPDATE appointments SET consultation_type_id=%s, fee_amount=%s WHERE appointment_id=%s",
                            (event["targetConsultationTypeId"], event["targetFee"], event["appointmentId"]))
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
                    if "originalConsultationTypeId" in event:
                        cur.execute("UPDATE appointments SET consultation_type_id=%s, fee_amount=%s WHERE appointment_id=%s",
                                    (event["originalConsultationTypeId"], event["originalFee"], event["appointmentId"]))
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
                "newEndUtc": event["targetEndUtc"], "oldStartUtc": event["originalStartUtc"], "oldEndUtc": event["originalEndUtc"], "rescheduleCount": int(event["rescheduleCount"]),
                "rescheduleId": str(event["rescheduleId"]), "eventOrInterval": f"RESCHEDULE_{int(event['rescheduleCount'])}",
            }
            if "targetFee" in event:
                delta = Decimal(event["targetFee"]) - Decimal(event["originalFee"])
                cur.execute("""INSERT INTO reschedule_fee_adjustments
                    (reschedule_id, appointment_id, original_fee, new_fee, adjustment_amount)
                    VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE reschedule_id=reschedule_id""",
                    (event["rescheduleId"], event["appointmentId"], event["originalFee"], event["targetFee"], str(delta)))
                rescheduled_detail.update({"originalConsultationName": event.get("originalConsultationName"),
                    "targetConsultationName": event.get("targetConsultationName"), "originalFee": event["originalFee"],
                    "feeAmount": event["targetFee"], "feeAdjustment": str(delta)})
            seat_freed_detail = {"slotId": event["originalSlotId"], "doctorId": int(event["doctorId"]),
                "appointmentId": int(event["appointmentId"]), "rescheduleId": str(event["rescheduleId"]),
                "startUtc": event["originalStartUtc"], "reason": "APPOINTMENT_RESCHEDULED"}
            _insert_outbox(cur, "AppointmentRescheduled", rescheduled_detail)
            _insert_outbox(cur, "SlotSeatFreed", seat_freed_detail)
        conn.commit()
        if bool(row.get("reschedule_in_progress")):
            _metric("ReschedulesCompleted")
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
    response = table.query(ConsistentRead=True, KeyConditionExpression=Key("slotId").eq(slot_id))
    rows = list(response.get("Items", []))
    while response.get("LastEvaluatedKey"):
        response = table.query(ConsistentRead=True, KeyConditionExpression=Key("slotId").eq(slot_id), ExclusiveStartKey=response["LastEvaluatedKey"])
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


def _user_email(user_id: int, role: str):
    """Resolve an email address only for the expected MediSlot account role."""
    conn = _db()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT email, name FROM users WHERE user_id=%s AND role=%s",
                (int(user_id), role),
            )
            return cur.fetchone() or {}
    finally:
        conn.close()


def _claim_dispatch(dispatch_key: str, appointment_id, event_type: str, recipient: str):
    """Acquire a recipient-specific dispatch lease; each recipient retries independently."""
    table = _table("DISPATCH_LOG_TABLE")
    now = _now()
    existing = table.get_item(Key={"dispatchKey": dispatch_key}, ConsistentRead=True).get("Item")
    if existing and existing.get("status") == "SENT":
        return False
    if existing and existing.get("status") == "PENDING" and int(existing.get("leaseUntil", 0)) > now:
        raise RuntimeError(f"Notification dispatch is currently leased: {dispatch_key}")
    if existing:
        table.update_item(
            Key={"dispatchKey": dispatch_key},
            UpdateExpression="SET #s=:pending, leaseUntil=:lease, updatedAt=:now",
            ConditionExpression="#s=:failed OR (#s=:pending AND leaseUntil <= :now)",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":pending": "PENDING", ":failed": "FAILED", ":lease": now + 300, ":now": now},
        )
    else:
        table.put_item(
            Item={
                "dispatchKey": dispatch_key,
                "appointmentId": int(appointment_id) if appointment_id else 0,
                "eventOrInterval": str(event_type),
                "recipient": recipient,
                "status": "PENDING",
                "createdAt": now,
                "leaseUntil": now + 300,
                "expiresAt": now + int(os.environ.get("DISPATCH_TTL_SECONDS", "7776000")),
            },
            ConditionExpression=Attr("dispatchKey").not_exists(),
        )
    return True


def _mark_dispatch(dispatch_key: str, status: str):
    table = _table("DISPATCH_LOG_TABLE")
    if status == "SENT":
        table.update_item(
            Key={"dispatchKey": dispatch_key},
            UpdateExpression="SET #s=:sent, sentAt=:now REMOVE leaseUntil",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":sent": "SENT", ":now": _now()},
        )
    else:
        table.update_item(
            Key={"dispatchKey": dispatch_key},
            UpdateExpression="SET #s=:failed, failedAt=:now REMOVE leaseUntil",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":failed": "FAILED", ":now": _now()},
        )


def _ensure_email_subscription(sns, topic, email, attribute, value):
    endpoint = email.strip().lower()
    found = False
    pending = False
    token = None
    while True:
        page = sns.list_subscriptions_by_topic(TopicArn=topic, **({"NextToken": token} if token else {}))
        for item in page.get("Subscriptions", []):
            address = str(item.get("Endpoint", "")).strip().lower()
            arn = item.get("SubscriptionArn", "")
            if not arn.startswith("arn:"):
                pending = pending or address == endpoint
                continue
            attrs = sns.get_subscription_attributes(SubscriptionArn=arn)["Attributes"]
            policy = json.loads(attrs.get("FilterPolicy", "{}"))
            values = policy.get(attribute)
            if (item.get("Protocol") != "email" or attrs.get("FilterPolicyScope", "MessageAttributes") != "MessageAttributes"
                    or set(policy) != {attribute} or not isinstance(values, list) or len(values) != 1
                    or not isinstance(values[0], str)):
                raise RuntimeError("Unsafe confirmed SNS subscription filter; review before publishing")
            if attribute == "doctorEmail" and values != [address]:
                raise RuntimeError("Doctor subscription filter does not match endpoint")
            if (address == endpoint) != (values == [value]):
                raise RuntimeError("SNS recipient filter does not match intended endpoint")
            found = found or address == endpoint
        token = page.get("NextToken")
        if not token:
            break
    if found:
        return
    if not pending:
        sns.subscribe(TopicArn=topic, Protocol="email", Endpoint=endpoint,
                      Attributes={"FilterPolicy": json.dumps({attribute: [value]}),
                                  "FilterPolicyScope": "MessageAttributes"}, ReturnSubscriptionArn=True)
    raise RuntimeError("Recipient SNS confirmation required; notification retained for retry")


def _ensure_patient_email_subscription(sns, topic, email, patient_id):
    _ensure_email_subscription(sns, topic, email, "patientId", str(int(patient_id)))


def _ensure_doctor_email_subscription(sns, topic, email):
    _ensure_email_subscription(sns, topic, email, "doctorEmail", email.strip().lower())


def _notification_details(event_type, detail):
    """Build plain-text SNS details from the event and authoritative RDS records."""
    slot_id = detail.get("newSlotId") or detail.get("slotId")
    appointment_id = detail.get("appointmentId")
    conn = _db()
    try:
        with conn.cursor() as cur:
            if appointment_id:
                cur.execute("""SELECT a.doctor_user_id, a.consultation_type_id, a.slot_start_utc,
                    a.slot_end_utc, a.fee_amount FROM appointments a WHERE a.appointment_id=%s""", (int(appointment_id),))
                row = cur.fetchone() or {}
            else:
                row = {}
            if slot_id:
                doctor_id, type_id, start = slot_id.split("#", 2)
            else:
                doctor_id, type_id, start = row.get("doctor_user_id"), row.get("consultation_type_id"), row.get("slot_start_utc")
            if not doctor_id or not type_id:
                raise RuntimeError("Notification appointment details unavailable")
            cur.execute("""SELECT d.full_name AS doctor_name, sp.name AS specialisation,
                h.name AS hospital, ct.name AS consultation_type, ct.duration_min, ct.fee_amount
                FROM doctors d LEFT JOIN specialisations sp ON sp.specialisation_id=d.specialisation_id
                LEFT JOIN hospitals h ON h.hospital_id=d.hospital_id
                JOIN consultation_types ct ON ct.consultation_type_id=%s WHERE d.user_id=%s""", (int(type_id), int(doctor_id)))
            info = cur.fetchone() or {}
            if not info:
                raise RuntimeError("Notification consultation details unavailable")
    finally:
        conn.close()
    def dt(value):
        result = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return result.replace(tzinfo=timezone.utc) if result.tzinfo is None else result
    ist = timezone(timedelta(hours=5, minutes=30))
    def timing(start, end):
        start, end = dt(start).astimezone(ist), dt(end).astimezone(ist)
        return [f"Date: {start:%A, %d %B %Y}", f"Start time: {start:%I:%M %p} IST", f"End time: {end:%I:%M %p} IST"]
    start = dt(detail.get("newStartUtc") or start)
    end = detail.get("newEndUtc") or (row.get("slot_end_utc") if not slot_id else None) or start + timedelta(minutes=int(info["duration_min"]))
    patient = _user_email(int(detail["patientId"]), "patient") if detail.get("patientId") else {}
    lines = [f"Patient: {patient.get('name') or 'Patient'}", f"Doctor: {info.get('doctor_name') or 'Doctor'}",
             f"Specialisation: {info.get('specialisation') or 'Not specified'}", f"Hospital: {info.get('hospital') or 'Not specified'}",
             f"Consultation type: {info.get('consultation_type') or 'Not specified'}"]
    if event_type == "AppointmentRescheduled":
        old_start = detail.get("oldStartUtc") or detail["oldSlotId"].split("#", 2)[2]
        old_end = detail.get("oldEndUtc") or dt(old_start) + timedelta(minutes=int(info["duration_min"]))
        lines += ["", "Previous appointment:"] + timing(old_start, old_end) + ["", "New appointment:"]
    lines += timing(start, end)
    fee = detail.get("feeAmount", row.get("fee_amount", info.get("fee_amount")))
    if fee is not None:
        lines.append(f"Consultation fee: ₹{Decimal(str(fee)):.2f}")
    if event_type == "AppointmentCancelled" and detail.get("refundAmount") is not None:
        lines.append(f"Refund: {detail.get('refundPercent', 0)}% (₹{Decimal(str(detail['refundAmount'])):.2f})")
    if event_type == "AppointmentRescheduled" and "feeAdjustment" in detail:
        delta = Decimal(detail["feeAdjustment"])
        lines.extend([f"Previous consultation: {detail.get('originalConsultationName') or 'Not specified'}",
                      f"New consultation: {detail.get('targetConsultationName') or 'Not specified'}",
                      f"Original fee: ₹{Decimal(detail['originalFee']):.2f}",
                      f"Additional payable (ledger): ₹{delta:.2f}" if delta > 0 else
                      f"Refund due (ledger): ₹{-delta:.2f}" if delta < 0 else "No fee adjustment"])
    if event_type == "AppointmentRescheduled" and detail.get("rescheduleCount") is not None:
        lines.append(f"Reschedule attempts remaining: {max(0, 2-int(detail['rescheduleCount']))}")
    if event_type == "WaitlistOfferIssued" and detail.get("expiresAt"):
        expiry = datetime.fromtimestamp(int(detail["expiresAt"]), timezone.utc).astimezone(ist)
        lines.append(f"Claim before: {expiry:%d %B %Y, %I:%M %p} IST")
    return "\n".join(lines)


def _dispatch_recipient(event_type: str, detail: dict, recipient_type: str, user_id: int,
                        title: str, message: str, sns) -> dict:
    appointment_id = detail.get("appointmentId")
    interval = detail.get("eventOrInterval")
    identity = str(appointment_id or detail.get("offerId") or detail.get("eventId") or detail.get("slotId") or "EVENT")
    dispatch_key = f"{identity}#{interval or event_type}#{recipient_type.upper()}#{int(user_id)}"
    if not _claim_dispatch(dispatch_key, appointment_id, event_type, f"{recipient_type}:{user_id}"):
        return {"duplicate": True, "dispatchKey": dispatch_key}

    try:
        role = "patient" if recipient_type == "patient" else "doctor"
        person = _user_email(int(user_id), role)
        email = str(person.get("email") or "").strip().lower()
        if not email:
            raise RuntimeError(f"{role.title()} email not found for userId={user_id}")

        if recipient_type == "patient":
            conn = _db()
            try:
                with conn.cursor() as cur:
                    cur.execute(
                        """INSERT INTO patient_notifications
                           (patient_user_id, appointment_id, notification_type, dispatch_key, title, message)
                           VALUES (%s,%s,%s,%s,%s,%s)
                           ON DUPLICATE KEY UPDATE notification_id=LAST_INSERT_ID(notification_id)""",
                        (int(user_id), int(appointment_id) if appointment_id else None,
                         str(event_type)[:50], dispatch_key, title, message),
                    )
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()
            topic = os.environ["PATIENT_NOTIFICATIONS_TOPIC_ARN"]
            # Ensure the patient subscription here: the registration flow does not
            # currently create it. SNS email delivery starts after recipient confirmation.
            _ensure_patient_email_subscription(sns, topic, email, int(user_id))
            sns.publish(
                TopicArn=topic, Subject=title[:100],
                Message=f"{title}\n\n{message}\n\nMediSlot",
                MessageAttributes={"patientId": {"DataType": "String", "StringValue": str(int(user_id))}},
            )
        else:
            topic = os.environ["DOCTOR_NOTIFICATIONS_TOPIC_ARN"]
            _ensure_doctor_email_subscription(sns, topic, email)
            sns.publish(TopicArn=topic, Subject=title[:100], Message=f"{title}\n\n{message}\n\nMediSlot",
                        MessageAttributes={"doctorEmail": {"DataType": "String", "StringValue": email}})

        _mark_dispatch(dispatch_key, "SENT")
        _metric("NotificationsDispatched")
        LOG.info("NOTIFICATION_SENT eventType=%s recipientType=%s userId=%s dispatchKey=%s",
                 event_type, recipient_type, user_id, dispatch_key)
        return {"sent": True, "dispatchKey": dispatch_key}
    except Exception:
        _mark_dispatch(dispatch_key, "FAILED")
        _metric("NotificationsFailed")
        raise


def _dispatch_one(event: dict):
    detail = event.get("detail") or event
    event_type = event.get("detail-type") or detail.get("eventType") or detail.get("notificationType")
    patient_id = detail.get("patientId")
    doctor_id = detail.get("doctorId")
    appointment_id = detail.get("appointmentId")
    if not event_type:
        _error("INVALID_NOTIFICATION_EVENT", "event type is required")

    notification_copy = {
        "AppointmentBooked": ("Appointment booked", "Your MediSlot appointment is confirmed."),
        "AppointmentRescheduled": ("Appointment rescheduled", "Your MediSlot appointment has been moved to the new selected slot."),
        "AppointmentCancelled": ("Appointment cancelled", "Your MediSlot appointment has been cancelled. Check your appointment history for refund details."),
        "ConsultationCompleted": ("Consultation completed", "Your consultation has been marked as completed."),
        "WaitlistJoined": ("Waitlist joined", "You have joined the waitlist. We will notify you if a seat becomes available."),
        "WaitlistLeft": ("Waitlist left", "You have been removed from the waitlist."),
        "WaitlistOfferIssued": ("A waitlist seat is available", "A seat has opened for you. Open MediSlot to accept the offer before it expires."),
        "WaitlistOfferExpired": ("Waitlist offer expired", "Your waitlist offer has expired. You can join the waitlist again if you still need this slot."),
        "WaitlistOfferAccepted": ("Waitlist offer accepted", "Your waitlist offer was accepted and your appointment is confirmed."),
        "AppointmentReminder24H": ("Appointment reminder", "Your MediSlot appointment is scheduled in 24 hours."),
        "AppointmentReminder2H": ("Appointment reminder", "Your MediSlot appointment is scheduled in 2 hours."),
    }
    default_title, default_message = notification_copy.get(
        event_type, (f"MediSlot: {event_type}", f"Your MediSlot appointment has an update: {event_type}.")
    )
    if event_type == "AppointmentCancelled" and detail.get("reason") == "DOCTOR_BLACKOUT":
        default_title = "Appointment cancelled - Doctor unavailable"
        default_message = "Your appointment was cancelled due to doctor unavailability. A 100% refund has been recorded; payment transfer is not processed by MediSlot."
    if event_type in ("WaitlistLeft", "WaitlistOfferExpired") and detail.get("reason") == "DOCTOR_BLACKOUT":
        default_title = "Waitlist closed - Doctor unavailable"
        default_message = "Your waitlist entry or reserved seat has been closed because the doctor is unavailable. Please choose another appointment."
    patient_title = str(detail.get("title") or default_title)[:100]
    patient_message = default_message + "\n\n" + _notification_details(event_type, detail)
    sns = boto3.client("sns", region_name=_region())
    results = []
    errors = []

    # Every configured event is a patient notification.
    if patient_id:
        try:
            results.append(_dispatch_recipient(event_type, detail, "patient", int(patient_id), patient_title, patient_message, sns))
        except Exception as exc:
            LOG.exception("PATIENT_NOTIFICATION_FAILED")
            errors.append(exc)

    # Doctors receive only appointment lifecycle events, including the completion
    # action. They never receive waitlist or reminder messages.
    doctor_events = {"AppointmentBooked", "AppointmentRescheduled", "AppointmentCancelled", "ConsultationCompleted", "WaitlistOfferAccepted"}
    if event_type in doctor_events and doctor_id:
        doctor_message = "An appointment update has been recorded for your patient.\n\n" + _notification_details(event_type, detail)
        doctor_title = {
            "AppointmentBooked": "New appointment booked",
            "AppointmentRescheduled": "Appointment rescheduled",
            "AppointmentCancelled": "Appointment cancelled",
            "ConsultationCompleted": "Consultation marked completed",
            "WaitlistOfferAccepted": "Reserved appointment confirmed",
        }[event_type]
        try:
            results.append(_dispatch_recipient(event_type, detail, "doctor", int(doctor_id), doctor_title, doctor_message, sns))
        except Exception as exc:
            LOG.exception("DOCTOR_NOTIFICATION_FAILED")
            errors.append(exc)

    if errors:
        raise RuntimeError("One or more recipients require notification retry") from errors[0]

    if not results:
        _error("INVALID_NOTIFICATION_EVENT", "event has no eligible recipient")
    return {"results": results}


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