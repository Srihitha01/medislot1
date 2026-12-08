-- MANUAL FINAL STEP ONLY: after backup, deployment, schema initialization and draining old events.
-- Verify these queries return zero before running DROP separately.
SELECT COUNT(*) AS unpublished FROM event_outbox WHERE status <> 'SENT';
SELECT COUNT(*) AS missing_blackout_reason FROM appointments a JOIN event_outbox e
 ON e.event_key=CONCAT('AppointmentCancelled#',a.appointment_id,'#DOCTOR_BLACKOUT')
 WHERE a.status='cancelled' AND NOT (a.cancellation_reason <=> 'DOCTOR_BLACKOUT');
-- DROP TABLE event_outbox;
-- Intentionally commented out to prevent accidental data loss.
