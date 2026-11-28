-- Non-destructive Milestone 6 migration. schema_init.py guards the ALTER via information_schema.
ALTER TABLE appointments
    ADD COLUMN reschedule_in_progress TINYINT(1) NOT NULL DEFAULT 0 AFTER reschedule_count,
    ADD COLUMN reschedule_request_id VARCHAR(64) NULL AFTER reschedule_in_progress,
    ADD COLUMN last_reschedule_id VARCHAR(64) NULL AFTER reschedule_request_id;

ALTER TABLE patient_notifications
    ADD COLUMN dispatch_key VARCHAR(255) NULL AFTER notification_type,
    ADD UNIQUE KEY uq_patient_notifications_dispatch_key (dispatch_key);

CREATE TABLE IF NOT EXISTS event_outbox (
    event_id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    event_type VARCHAR(80) NOT NULL,
    event_key VARCHAR(255) NOT NULL,
    payload_json JSON NOT NULL,
    status ENUM('PENDING','SENT','FAILED') NOT NULL DEFAULT 'PENDING',
    attempts INT UNSIGNED NOT NULL DEFAULT 0,
    last_error VARCHAR(1000) NULL,
    created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    sent_at DATETIME(3) NULL,
    PRIMARY KEY (event_id),
    UNIQUE KEY uq_event_outbox_event_key (event_key),
    KEY idx_event_outbox_status_created (status, created_at, event_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
