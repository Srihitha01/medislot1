CREATE TABLE IF NOT EXISTS reschedule_fee_adjustments (
    reschedule_id VARCHAR(64) NOT NULL PRIMARY KEY,
    appointment_id BIGINT UNSIGNED NOT NULL,
    original_fee DECIMAL(10,2) NOT NULL,
    new_fee DECIMAL(10,2) NOT NULL,
    adjustment_amount DECIMAL(11,2) NOT NULL,
    created_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3),
    KEY idx_reschedule_fee_appointment (appointment_id),
    CONSTRAINT fk_reschedule_fee_appointment FOREIGN KEY (appointment_id) REFERENCES appointments(appointment_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
