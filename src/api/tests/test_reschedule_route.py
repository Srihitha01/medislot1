import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import importlib.util
import sys
from pathlib import Path

API_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(API_DIR))
spec = importlib.util.spec_from_file_location("api_app_reschedule", API_DIR / "app.py")
api = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = api
spec.loader.exec_module(api)


class FakeCursor:
    def __init__(self, appointment):
        self.appointment = appointment
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, sql, params=None):
        normalized = " ".join(sql.lower().split())
        if normalized.startswith("select appointment_id"):
            self._row = dict(self.appointment)
        elif normalized.startswith("select consultation_type_id, name, fee_amount from consultation_types"):
            self._row = {"consultation_type_id": params[0], "name": "Standard" if params[0] == 3 else "Premium", "fee_amount": "500.00" if params[0] == 3 else "800.00"}
        elif normalized.startswith("select name from consultation_types"):
            self._row = {"name": "Standard"}
        elif normalized.startswith("update appointments"):
            self.rowcount = 1
            self.appointment["reschedule_in_progress"] = 1
            self.appointment["reschedule_request_id"] = params[0]

    def fetchone(self):
        return getattr(self, "_row", None)


class FakeConnection:
    def __init__(self, appointment):
        self.appointment = appointment

    def cursor(self):
        return FakeCursor(self.appointment)

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        pass


class FakeSlotsTable:
    def __init__(self, item):
        self.item = item

    def get_item(self, **kwargs):
        return {"Item": dict(self.item)}


class RescheduleRouteTests(unittest.TestCase):
    def setUp(self):
        future = datetime.now(timezone.utc) + timedelta(days=10)
        self.original_start = future.replace(microsecond=0)
        self.target_start = (future + timedelta(days=2)).replace(microsecond=0)
        self.appointment = {
            "appointment_id": 10,
            "patient_user_id": 22,
            "doctor_user_id": 7,
            "consultation_type_id": 3,
            "slot_id": "7#3#original",
            "slot_start_utc": self.original_start.replace(tzinfo=None),
            "slot_end_utc": (self.original_start + timedelta(minutes=30)).replace(tzinfo=None),
            "fee_amount": "500.00",
            "status": "confirmed",
            "reschedule_count": 0,
            "last_reschedule_id": None,
            "reschedule_in_progress": 0,
            "reschedule_request_id": None,
        }
        self.target = {
            "slotId": "7#3#target",
            "doctorId": "7",
            "consultationTypeId": "3",
            "startUtc": self.target_start.isoformat().replace("+00:00", "Z"),
            "endUtc": (self.target_start + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
            "status": "OPEN",
            "bookedCount": 0,
            "capacity": 2,
        }
        os.environ["RESCHEDULE_STATE_MACHINE_ARN"] = (
            "arn:aws:states:ap-south-1:123456789012:stateMachine:medislot-dev-reschedule-saga"
        )

    def test_patch_appointment_starts_existing_reschedule_saga(self):
        connection = FakeConnection(self.appointment)
        event = {
            "httpMethod": "PATCH",
            "path": "/appointments/10",
            "headers": {"Idempotency-Key": "a" * 48},
            "body": json.dumps({"targetSlotId": "7#3#target"}),
            "requestContext": {
                "authorizer": {"userId": "22", "role": "patient"}
            },
        }
        with patch.object(api, "_table", return_value=FakeSlotsTable(self.target)), \
             patch.object(api, "_db_connection", return_value=connection), \
             patch.object(api, "_aws_client") as aws_client:
            aws_client.return_value.start_execution.return_value = {
                "executionArn": "arn:aws:states:ap-south-1:123456789012:execution:medislot-dev-reschedule-saga:run"
            }
            response = api.lambda_handler(event, None)

        self.assertEqual(response["statusCode"], 202)
        body = json.loads(response["body"])
        self.assertEqual(body["status"], "RUNNING")
        self.assertEqual(body["appointmentId"], 10)
        call = aws_client.return_value.start_execution.call_args.kwargs
        state = json.loads(call["input"])
        self.assertEqual(state["patientId"], 22)
        self.assertEqual(state["doctorId"], 7)
        self.assertEqual(state["originalSlotId"], "7#3#original")
        self.assertEqual(state["targetSlotId"], "7#3#target")
        self.assertEqual(state["rescheduleCount"], 1)
        self.assertEqual(state["originalFee"], "500.00")
        self.assertEqual(state["targetFee"], "500.00")
        self.assertEqual(self.appointment["reschedule_in_progress"], 1)

    def test_doctor_cannot_start_patient_reschedule(self):
        event = {
            "httpMethod": "PATCH",
            "path": "/appointments/10",
            "headers": {"Idempotency-Key": "a" * 48},
            "body": json.dumps({"targetSlotId": "7#3#target"}),
            "requestContext": {
                "authorizer": {"userId": "7", "role": "doctor"}
            },
        }
        response = api.lambda_handler(event, None)
        self.assertEqual(response["statusCode"], 403)


if __name__ == "__main__":
    unittest.main()
