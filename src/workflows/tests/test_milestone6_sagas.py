"""Mandatory Milestone 6 reliability tests (CI Test 3 and CI Test 4)."""
from __future__ import annotations

import os
from unittest.mock import MagicMock
from datetime import datetime, timedelta, timezone

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from src.workflows import handlers


class FakeCursor:
    def __init__(self, db):
        self.db = db
        self.rowcount = 0
        self._row = None

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params=None):
        sql_norm = " ".join(sql.lower().split())
        if sql_norm.startswith("select appointment_id") or sql_norm.startswith("select slot_id"):
            self._row = dict(self.db.appointment)
        elif sql_norm.startswith("update appointments"):
            if "reschedule_count=reschedule_count+1" in sql_norm:
                target, start, end, reschedule_id, aid, pid, original = params
                if self.db.appointment["slot_id"] == original:
                    self.db.appointment.update(slot_id=target, slot_start_utc=start, slot_end_utc=end,
                                               reschedule_count=self.db.appointment["reschedule_count"] + 1,
                                               last_reschedule_id=reschedule_id)
                    self.rowcount = 1
            elif "greatest(reschedule_count-1,0)" in sql_norm:
                original, start, end, previous_id, aid, pid, target = params
                if self.db.appointment["slot_id"] == target:
                    self.db.appointment.update(slot_id=original, slot_start_utc=start, slot_end_utc=end,
                                               reschedule_count=max(0, self.db.appointment["reschedule_count"] - 1),
                                               last_reschedule_id=previous_id, reschedule_in_progress=0,
                                               reschedule_request_id=None)
            elif "reschedule_in_progress=0" in sql_norm:
                aid, pid, request_id = params
                if self.db.appointment.get("reschedule_request_id") == request_id:
                    self.db.appointment.update(reschedule_in_progress=0, reschedule_request_id=None)
                    self.rowcount = 1
        return self.rowcount

    def fetchone(self):
        return self._row


class FakeConnection:
    def __init__(self, appointment):
        self.appointment = appointment

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


@pytest.fixture
def aws_tables(monkeypatch):
    with mock_aws():
      os.environ.update({
          "AWS_DEFAULT_REGION": "ap-south-1",
          "AWS_REGION": "ap-south-1",
          "ENVIRONMENT": "test",
          "SLOTS_TABLE": "slots-test",
          "IDEMPOTENCY_TABLE": "idempotency-test",
          "WAITLIST_TABLE": "waitlist-test",
          "HOLD_OFFERS_TABLE": "offers-test",
          "WAITLIST_COUNTERS_TABLE": "waitlist-counters-test",
          "DISPATCH_LOG_TABLE": "dispatch-test",
          "HOLD_DURATION_SECONDS": "900",
      })
      handlers._DDB = None
      handlers._DDB_CLIENT = None
      ddb = boto3.resource("dynamodb", region_name="ap-south-1")
      ddb.create_table(TableName="slots-test", BillingMode="PAY_PER_REQUEST",
          AttributeDefinitions=[{"AttributeName": "slotId", "AttributeType": "S"},
                                {"AttributeName": "heldBucket", "AttributeType": "S"},
                                {"AttributeName": "holdExpiresAt", "AttributeType": "N"}],
          KeySchema=[{"AttributeName": "slotId", "KeyType": "HASH"}],
          GlobalSecondaryIndexes=[{"IndexName": "gsi-held-expiry",
              "KeySchema": [{"AttributeName": "heldBucket", "KeyType": "HASH"},
                            {"AttributeName": "holdExpiresAt", "KeyType": "RANGE"}],
              "Projection": {"ProjectionType": "ALL"}}])
      ddb.create_table(TableName="idempotency-test", BillingMode="PAY_PER_REQUEST",
          AttributeDefinitions=[{"AttributeName": "idemKey", "AttributeType": "S"}],
          KeySchema=[{"AttributeName": "idemKey", "KeyType": "HASH"}])
      ddb.create_table(TableName="waitlist-counters-test", BillingMode="PAY_PER_REQUEST",
          AttributeDefinitions=[{"AttributeName": "patientId", "AttributeType": "S"}],
          KeySchema=[{"AttributeName": "patientId", "KeyType": "HASH"}])
      ddb.create_table(TableName="waitlist-test", BillingMode="PAY_PER_REQUEST",
          AttributeDefinitions=[{"AttributeName": "slotId", "AttributeType": "S"},
                                {"AttributeName": "waitlistKey", "AttributeType": "S"},
                                {"AttributeName": "patientId", "AttributeType": "S"}],
          KeySchema=[{"AttributeName": "slotId", "KeyType": "HASH"},
                     {"AttributeName": "waitlistKey", "KeyType": "RANGE"}],
          GlobalSecondaryIndexes=[{"IndexName": "gsi-patient",
              "KeySchema": [{"AttributeName": "patientId", "KeyType": "HASH"},
                            {"AttributeName": "slotId", "KeyType": "RANGE"}],
              "Projection": {"ProjectionType": "ALL"}}])
      ddb.create_table(TableName="offers-test", BillingMode="PAY_PER_REQUEST",
          AttributeDefinitions=[{"AttributeName": "offerId", "AttributeType": "S"},
                                {"AttributeName": "activeBucket", "AttributeType": "S"},
                                {"AttributeName": "expiresAt", "AttributeType": "N"}],
          KeySchema=[{"AttributeName": "offerId", "KeyType": "HASH"}],
          GlobalSecondaryIndexes=[{"IndexName": "gsi-active",
              "KeySchema": [{"AttributeName": "activeBucket", "KeyType": "HASH"},
                            {"AttributeName": "expiresAt", "KeyType": "RANGE"}],
              "Projection": {"ProjectionType": "ALL"}}])
      handlers._metric = lambda *args, **kwargs: None
      handlers._emit = lambda *args, **kwargs: None
      yield ddb
      handlers._DDB = None

def test_3_reschedule_release_failure_compensates_target_and_keeps_one_appointment(aws_tables, monkeypatch):
    ddb = aws_tables
    now = datetime.now(timezone.utc)
    original = "1#1#2030-01-01T05:00:00Z"
    target = "1#1#2030-01-02T05:00:00Z"
    ddb.Table("slots-test").put_item(Item={"slotId": original, "status": "OPEN", "bookedCount": 1,
        "capacity": 5, "startUtc": (now + timedelta(days=10)).isoformat().replace("+00:00", "Z")})
    ddb.Table("slots-test").put_item(Item={"slotId": target, "status": "OPEN", "bookedCount": 0,
        "capacity": 5, "startUtc": (now + timedelta(days=11)).isoformat().replace("+00:00", "Z")})
    appointment = {"appointment_id": 91, "patient_user_id": 12, "doctor_user_id": 1,
        "slot_id": original, "slot_start_utc": datetime(2030, 1, 1, 5, 0), "slot_end_utc": datetime(2030, 1, 1, 5, 15),
        "status": "confirmed", "reschedule_count": 0, "last_reschedule_id": None,
        "reschedule_in_progress": 1, "reschedule_request_id": "reschedule-91-test-1"}
    fake_db = FakeConnection(appointment)
    monkeypatch.setattr(handlers, "_db", lambda: fake_db)
    state = {"rescheduleId": "reschedule-91-test-1", "appointmentId": 91, "patientId": 12,
        "doctorId": 1, "originalSlotId": original, "originalStartUtc": "2030-01-01T05:00:00Z",
        "originalEndUtc": "2030-01-01T05:15:00Z", "targetSlotId": target,
        "targetStartUtc": "2030-01-02T05:00:00Z", "targetEndUtc": "2030-01-02T05:15:00Z",
        "rescheduleCount": 1, "originalLastRescheduleId": None, "testForceReleaseFailure": True}
    claimed = handlers.claim_target(state)
    updated = handlers.update_appointment(claimed)
    confirmed = handlers.confirm_target_claim(updated)
    with pytest.raises(RuntimeError, match="Forced release failure"):
        handlers.release_original(confirmed)
    restored = handlers.restore_original(confirmed)
    reverted = handlers.revert_appointment(restored)
    handlers.compensate_target(reverted)
    original_item = ddb.Table("slots-test").get_item(Key={"slotId": original})["Item"]
    target_item = ddb.Table("slots-test").get_item(Key={"slotId": target})["Item"]
    assert appointment["slot_id"] == original
    assert appointment["reschedule_count"] == 0
    assert appointment["last_reschedule_id"] is None
    assert appointment["reschedule_in_progress"] == 0
    assert appointment["reschedule_request_id"] is None
    assert original_item["bookedCount"] == 1
    assert target_item["bookedCount"] == 0
    assert target_item["pendingReservations"] == 0
    assert sum(1 for row in [appointment] if row["status"] in {"booked", "confirmed"}) == 1


def test_4_waitlist_exclusivity_one_seat_three_patients_and_booking_blocked(aws_tables):
    ddb = aws_tables
    now = int(datetime.now(timezone.utc).timestamp())
    slot_id = "1#1#2030-01-03T05:00:00Z"
    ddb.Table("slots-test").put_item(Item={"slotId": slot_id, "doctorId": "1", "status": "OPEN",
        "bookedCount": 0, "capacity": 1, "startUtc": "2030-01-03T05:00:00Z"})
    for patient in (11, 12, 13):
        ddb.Table("waitlist-test").put_item(Item={"slotId": slot_id, "waitlistKey": f"P#{patient}",
            "patientId": str(patient), "joinedAt": f"2026-11-28T10:0{patient-10}:00Z", "status": "WAITING", "type": "WAITLIST"})
    # Three independent promotion attempts model retries/redeliveries for the
    # same freed seat. The first creates a hold; the next two must observe it.
    results = [handlers.promote_waitlist({"slotId": slot_id}) for _ in range(3)]
    slot = ddb.Table("slots-test").get_item(Key={"slotId": slot_id}, ConsistentRead=True)["Item"]
    active = ddb.Table("offers-test").query(IndexName="gsi-active",
        KeyConditionExpression=handlers.Key("activeBucket").eq("ACTIVE"))
    live_offers = [item for item in active.get("Items", []) if item.get("slotId") == slot_id and item.get("expiresAt", 0) > now]
    assert len(live_offers) == 1
    assert live_offers[0]["patientId"] == "11"  # FIFO: first joined patient gets the offer
    assert slot["heldOfferId"] == live_offers[0]["offerId"]
    assert slot["heldBucket"] == "ACTIVE"
    # The same conditional rule used by ordinary booking must reject the held seat.
    with pytest.raises(ClientError) as error:
        ddb.Table("slots-test").update_item(Key={"slotId": slot_id},
            UpdateExpression="SET bookedCount=bookedCount+:one",
            ConditionExpression="#st=:open AND bookedCount < #cap AND (attribute_not_exists(heldOfferId) OR holdExpiresAt <= :now)",
            ExpressionAttributeNames={"#st": "status", "#cap": "capacity"},
            ExpressionAttributeValues={":one": 1, ":open": "OPEN", ":now": now})
    assert error.value.response["Error"]["Code"] == "ConditionalCheckFailedException"
    assert len([x for x in results if x.get("offerId")]) >= 1


def test_waitlist_cap_is_five_and_existing_entries_are_counted(aws_tables, monkeypatch):
    import app as api_app

    ddb = aws_tables
    api_app._DDB = None
    api_app._DDB_CLIENT = None
    patient_id = "77"
    # Mock only RDS; DynamoDB transactions still run against Moto.
    mock_conn = MagicMock()
    mock_cursor = mock_conn.cursor.return_value.__enter__.return_value
    mock_cursor.fetchone.side_effect = [{"user_id": 77}, None] * 6
    monkeypatch.setattr(api_app, "_db_connection", lambda: mock_conn)
    for index in range(1, 7):
        slot_id = f"1#1#2030-02-{index:02d}T05:00:00Z"
        ddb.Table("slots-test").put_item(Item={"slotId": slot_id, "status": "OPEN", "bookedCount": 0,
            "capacity": 1, "startUtc": f"2030-02-{index:02d}T05:00:00Z"})
        response = api_app._join_waitlist({"body": __import__("json").dumps({"slotId": slot_id})}, patient_id, "patient")
        if index <= 5:
            assert response["statusCode"] == 201
        else:
            assert response["statusCode"] == 409
    counter = ddb.Table("waitlist-counters-test").get_item(Key={"patientId": patient_id}, ConsistentRead=True)["Item"]
    assert counter["waitlistCount"] == 5
