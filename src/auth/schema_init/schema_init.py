import json
import logging
import os
import re
from pathlib import Path

import boto3
import pymysql

from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger()
logger.setLevel(logging.INFO)

# ---------------------------------------------------------
# CONFIGURATION
# ---------------------------------------------------------

AWS_REGION = os.getenv("AWS_REGION", "ap-south-1")

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
DEMO_SEED_PATH = Path(__file__).with_name("seed_doctor_availability.sql")
DEMO_SEED_KEY = "demo-doctor-availability-v1"

# Do not initialize AWS clients during module import.
_ssm = None


# ---------------------------------------------------------
# RESPONSE HELPER
# ---------------------------------------------------------

def response(status, body):
    return {
        "statusCode": status,
        "headers": {
            "Content-Type": "application/json"
        },
        "body": json.dumps(body)
    }


# ---------------------------------------------------------
# LAZY SSM CLIENT
# ---------------------------------------------------------

def get_ssm_client():
    """
    Create the SSM client only when required.

    This prevents boto3 from attempting to load AWS
    credentials during unittest module imports.
    """
    global _ssm

    if _ssm is None:
        _ssm = boto3.client(
            "ssm",
            region_name=AWS_REGION
        )

    return _ssm


def get_parameter(name, decrypt=False):
    """
    Retrieve a parameter from AWS Systems Manager.
    """
    return get_ssm_client().get_parameter(
        Name=name,
        WithDecryption=decrypt
    )["Parameter"]["Value"]


# ---------------------------------------------------------
# SCHEMA FILE HELPERS
# ---------------------------------------------------------

_STATEMENT_START = re.compile(
    r"(?im)^(?=\s*(?:CREATE\s+TABLE|INSERT\s+INTO)\b)"
)


def _schema_path():
    return SCHEMA_PATH


def _schema_statements():
    """
    Read SQL statements from the packaged schema.sql file.
    """
    schema_file = _schema_path()

    if not schema_file.is_file():
        raise FileNotFoundError(
            f"Schema file not found: {schema_file}"
        )

    content = schema_file.read_text(encoding="utf-8")

    # Drop whole-line "--" comments so a comment never becomes (part of)
    # a statement and a stray ';' inside a comment cannot split one.
    content = "\n".join(
        line
        for line in content.splitlines()
        if not line.lstrip().startswith("--")
    )

    statements = []

    for chunk in content.split(";"):
        # Defensive: if a ';' is ever missing between two statements,
        # still treat each line-leading CREATE TABLE / INSERT INTO as
        # the start of its own statement.
        for statement in _STATEMENT_START.split(chunk):
            statement = statement.strip()

            if statement:
                statements.append(statement)

    return statements


def _table_names():
    """
    Return table names in schema creation order.
    """
    names = []

    for statement in _schema_statements():
        match = re.match(
            r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+`?([A-Za-z0-9_]+)`?",
            statement,
            re.IGNORECASE
        )

        if match:
            names.append(match.group(1))

    return names


# ---------------------------------------------------------
# DATABASE SCHEMA DETECTION
# ---------------------------------------------------------

def _user_id_type(cursor, database):
    """
    Inspect the existing users.user_id column type.
    """
    cursor.execute(
        """
        SELECT DATA_TYPE
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = 'users'
          AND COLUMN_NAME = 'user_id'
        LIMIT 1
        """,
        (database,)
    )

    row = cursor.fetchone()

    if not row:
        return None

    if isinstance(row, dict):
        column_type = row.get("DATA_TYPE")
    else:
        column_type = row[0]

    if column_type is None:
        return None

    return str(column_type).lower()


def _uses_old_uuid_ids(cursor, database):
    """
    Detect the previous UUID-based users.user_id column.
    """
    column_type = _user_id_type(cursor, database)

    return column_type in (
        "char",
        "varchar",
        "binary",
        "varbinary"
    )


# ---------------------------------------------------------
# DATABASE CONNECTION
# ---------------------------------------------------------

def _connect():
    """
    Connect to MediSlot MySQL as the RDS master user.

    RDS only creates the master user (medislotadmin). The application
    user (medislot_app) does not exist until _ensure_app_user() creates
    it, so the schema initializer must authenticate as the master user.
    """
    environment = os.environ["ENVIRONMENT"]

    host_parameter = os.environ.get(
        "DB_HOST_PARAMETER",
        f"/medislot/{environment}/db/host"
    )

    port_parameter = os.environ.get(
        "DB_PORT_PARAMETER",
        f"/medislot/{environment}/db/port"
    )

    master_password_parameter = os.environ.get(
        "DB_MASTER_PASSWORD_PARAMETER",
        f"/medislot/{environment}/db/password"
    )

    master_user = os.environ.get(
        "DB_MASTER_USERNAME",
        "medislotadmin"
    )

    host = get_parameter(host_parameter)

    port = int(get_parameter(port_parameter))

    master_password = get_parameter(
        master_password_parameter,
        decrypt=True
    )

    return pymysql.connect(
        host=host,
        port=port,
        user=master_user,
        password=master_password,
        database=os.environ.get("DB_NAME", "medislot"),
        connect_timeout=10,
        read_timeout=30,
        write_timeout=30,
        autocommit=False
    )


_USER_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,32}$")
_DB_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{1,64}$")


def _ensure_app_user(cursor, database):
    """
    Create (or refresh) the application MySQL user and grant it DML
    access to the MediSlot database. Idempotent.
    """
    environment = os.environ["ENVIRONMENT"]

    app_user = (
        os.environ.get("DB_APP_USERNAME")
        or os.environ.get("DB_USER")
        or "medislot_app"
    )

    if not _USER_NAME_PATTERN.match(app_user):
        raise ValueError("Invalid application database username")

    if not _DB_NAME_PATTERN.match(database):
        raise ValueError("Invalid database name")

    app_password_parameter = (
        os.environ.get("DB_APP_PASSWORD_PARAMETER")
        or os.environ.get("DB_PASSWORD_PARAMETER")
        or f"/medislot/{environment}/db/app-password"
    )

    app_password = get_parameter(
        app_password_parameter,
        decrypt=True
    )

    # '%%' is a literal '%' after PyMySQL parameter interpolation.
    steps = (
        (
            "create app user",
            "CREATE USER IF NOT EXISTS %s@'%%' IDENTIFIED BY %s",
            (app_user, app_password)
        ),
        (
            # Keep the MySQL password in sync with the SSM parameter.
            "set app user password",
            "ALTER USER %s@'%%' IDENTIFIED BY %s",
            (app_user, app_password)
        ),
        (
            "grant app user privileges",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{database}`.* "
            "TO %s@'%%'",
            (app_user,)
        ),
    )

    for label, sql, params in steps:
        try:
            cursor.execute(sql, params)
        except Exception as exc:
            logger.error("App user step failed: %s", label)
            try:
                exc.failed_step = label
            except Exception:
                pass
            raise


# ---------------------------------------------------------
# SCHEMA OPERATIONS
# ---------------------------------------------------------

def _drop_schema(cursor):
    """
    Drop schema tables in reverse creation order.

    WARNING: This permanently deletes data and is used
    only by the explicitly confirmed reset action.
    """
    # This legacy child table is no longer part of the current schema list,
    # but may still exist in databases being explicitly reset. Drop it first
    # so its foreign keys do not block dropping doctors/consultation_types.
    cursor.execute("DROP TABLE IF EXISTS availability_exceptions")

    for table_name in reversed(_table_names()):
        cursor.execute(
            f"DROP TABLE IF EXISTS `{table_name}`"
        )


def _create_schema(cursor):
    """
    Execute the SQL schema without deleting existing data.
    """
    for index, statement in enumerate(_schema_statements(), start=1):
        try:
            cursor.execute(statement)
        except Exception as exc:
            preview = " ".join(statement.split())[:80]
            logger.error(
                "Schema statement %d failed: %s", index, preview
            )
            try:
                exc.failed_step = f"schema statement {index}: {preview}"
            except Exception:
                pass
            raise


# ---------------------------------------------------------
# NON-DESTRUCTIVE BLACKOUT SCHEMA MIGRATION
# ---------------------------------------------------------

def _blackout_schema_columns(cursor, database):
    cursor.execute(
        """
        SELECT COLUMN_NAME
        FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'blackout_dates'
        """,
        (database,)
    )
    return {str(row["COLUMN_NAME"] if isinstance(row, dict) else row[0])
            for row in cursor.fetchall()}


def _blackout_schema_indexes(cursor, database):
    cursor.execute(
        """
        SELECT INDEX_NAME, NON_UNIQUE
        FROM information_schema.STATISTICS
        WHERE TABLE_SCHEMA = %s AND TABLE_NAME = 'blackout_dates'
        """,
        (database,)
    )
    result = {}
    for row in cursor.fetchall():
        if isinstance(row, dict):
            name, non_unique = row["INDEX_NAME"], row["NON_UNIQUE"]
        else:
            name, non_unique = row[0], row[1]
        result[str(name)] = int(non_unique)
    return result


def _migrate_appointment_reschedule_id(cursor, database):
    """Add a deterministic reschedule execution marker without rewriting appointments."""
    cursor.execute(
        """SELECT COLUMN_NAME FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA=%s AND TABLE_NAME='appointments'""",
        (database,),
    )
    columns = {str(row["COLUMN_NAME"] if isinstance(row, dict) else row[0]) for row in cursor.fetchall()}
    if not columns:
        raise RuntimeError("appointments table missing after schema creation")
    if "reschedule_in_progress" not in columns:
        cursor.execute("ALTER TABLE appointments ADD COLUMN reschedule_in_progress TINYINT(1) NOT NULL DEFAULT 0 AFTER reschedule_count")
    if "reschedule_request_id" not in columns:
        cursor.execute("ALTER TABLE appointments ADD COLUMN reschedule_request_id VARCHAR(64) NULL AFTER reschedule_in_progress")
    if "last_reschedule_id" not in columns:
        cursor.execute("ALTER TABLE appointments ADD COLUMN last_reschedule_id VARCHAR(64) NULL AFTER reschedule_request_id")


def _migrate_cancellation_reason(cursor, database):
    cursor.execute("SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME='appointments' AND COLUMN_NAME='cancellation_reason'", (database,))
    if not cursor.fetchone():
        cursor.execute("ALTER TABLE appointments ADD COLUMN cancellation_reason VARCHAR(32) NULL")
    cursor.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME='event_outbox'", (database,))
    if cursor.fetchone():
        cursor.execute("""UPDATE appointments a JOIN event_outbox e
            ON e.event_key=CONCAT('AppointmentCancelled#',a.appointment_id,'#DOCTOR_BLACKOUT')
            SET a.cancellation_reason='DOCTOR_BLACKOUT' WHERE a.status='cancelled'""")
    cursor.execute("""UPDATE appointments a JOIN refund_ledger r ON r.appointment_id=a.appointment_id
        SET a.cancellation_reason=r.reason WHERE a.status='cancelled' AND a.cancellation_reason IS NULL""")


def _migrate_notification_dispatch_key(cursor, database):
    """Add a nullable unique key so in-app notification retries do not duplicate rows."""
    cursor.execute(
        """SELECT COLUMN_NAME FROM information_schema.COLUMNS
           WHERE TABLE_SCHEMA=%s AND TABLE_NAME='patient_notifications'""",
        (database,),
    )
    columns = {str(row["COLUMN_NAME"] if isinstance(row, dict) else row[0]) for row in cursor.fetchall()}
    if not columns:
        raise RuntimeError("patient_notifications table missing after schema creation")
    if "dispatch_key" not in columns:
        cursor.execute("ALTER TABLE patient_notifications ADD COLUMN dispatch_key VARCHAR(255) NULL AFTER notification_type")
    cursor.execute(
        """SELECT INDEX_NAME FROM information_schema.STATISTICS
           WHERE TABLE_SCHEMA=%s AND TABLE_NAME='patient_notifications' AND INDEX_NAME='uq_patient_notifications_dispatch_key'""",
        (database,),
    )
    if not cursor.fetchall():
        cursor.execute("ALTER TABLE patient_notifications ADD UNIQUE KEY uq_patient_notifications_dispatch_key (dispatch_key)")


def _migrate_blackout_dates(cursor, database):
    """
    Safely upgrade an existing date-only blackout_dates table.

    Existing records remain full-day blackouts. Remove the old
    doctor/date unique constraint to permit multiple timed windows.
    Each DDL operation is guarded by information_schema checks,
    so subsequent initialize invocations are safe.
    """
    columns = _blackout_schema_columns(cursor, database)
    if not columns:
        raise RuntimeError("blackout_dates table missing after schema creation")

    additions = (
        ("is_full_day", "ALTER TABLE blackout_dates "
         "ADD COLUMN is_full_day TINYINT(1) NOT NULL DEFAULT 1 AFTER reason"),
        ("start_time", "ALTER TABLE blackout_dates "
         "ADD COLUMN start_time TIME NULL AFTER is_full_day"),
        ("end_time", "ALTER TABLE blackout_dates "
         "ADD COLUMN end_time TIME NULL AFTER start_time"),
    )
    for column, statement in additions:
        if column not in columns:
            logger.info("Adding blackout_dates.%s", column)
            cursor.execute(statement)
            columns.add(column)

    # Create the replacement index BEFORE dropping the old unique index.
    # MySQL requires an index beginning with doctor_user_id to enforce
    # fk_blackout_doctor. Dropping the only qualifying index raises 1553.
    indexes = _blackout_schema_indexes(cursor, database)
    if "idx_blackout_doctor_date" not in indexes:
        logger.info("Adding blackout date lookup index before dropping uniqueness")
        cursor.execute(
            "ALTER TABLE blackout_dates "
            "ADD INDEX idx_blackout_doctor_date (doctor_user_id, blackout_date)"
        )

    indexes = _blackout_schema_indexes(cursor, database)
    if "uq_blackout_doctor_date" in indexes:
        logger.info("Removing obsolete blackout date uniqueness constraint")
        cursor.execute("ALTER TABLE blackout_dates DROP INDEX uq_blackout_doctor_date")

    logger.info("Timed blackout schema verified")


# ---------------------------------------------------------
# REMOVE LEGACY AVAILABILITY EXCEPTIONS
# ---------------------------------------------------------

def _remove_availability_exceptions(cursor, database):
    """
    Remove the date-specific availability_exceptions model.

    Full-day CLOSED rows are preserved as blackout_dates. ADD/OVERRIDE
    rows are intentionally not converted: the new scheduling model is
    recurring availability_patterns plus explicit blackout_dates.
    """
    cursor.execute(
        """
        SELECT 1
        FROM information_schema.TABLES
        WHERE TABLE_SCHEMA = %s
          AND TABLE_NAME = 'availability_exceptions'
        LIMIT 1
        """,
        (database,)
    )
    if not cursor.fetchone():
        logger.info("Legacy availability_exceptions table is already absent")
        return

    # Preserve explicit CLOSED dates in the supported blackout model.
    cursor.execute(
        """
        INSERT INTO blackout_dates (
            doctor_user_id, blackout_date, reason,
            is_full_day, start_time, end_time
        )
        SELECT
            ae.doctor_user_id,
            ae.exception_date,
            'Migrated from a closed availability exception',
            1,
            NULL,
            NULL
        FROM availability_exceptions ae
        LEFT JOIN blackout_dates bd
          ON bd.doctor_user_id = ae.doctor_user_id
         AND bd.blackout_date = ae.exception_date
         AND bd.is_full_day = 1
        WHERE UPPER(ae.exception_type) = 'CLOSED'
          AND bd.blackout_id IS NULL
        """
    )

    cursor.execute("DROP TABLE availability_exceptions")
    logger.info(
        "Removed availability_exceptions; CLOSED dates were retained as blackouts"
    )



def _seed_demo_doctors(cursor):
    """Apply the bundled demo-doctor seed once, without rebuilding it on every deploy.

    A seed-run ledger prevents repeated deployments from deleting and recreating
    demo availability/blackout rows after a user has edited those schedules.
    """
    if not DEMO_SEED_PATH.is_file():
        raise FileNotFoundError(f"Demo seed SQL not found: {DEMO_SEED_PATH}")

    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS medislot_seed_runs (
            seed_key VARCHAR(100) NOT NULL PRIMARY KEY,
            applied_at DATETIME(3) NOT NULL DEFAULT CURRENT_TIMESTAMP(3)
        ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
        """
    )
    cursor.execute(
        "SELECT seed_key FROM medislot_seed_runs WHERE seed_key = %s LIMIT 1",
        (DEMO_SEED_KEY,)
    )
    if cursor.fetchone():
        logger.info("Demo doctor seed already applied; skipping")
        return False

    content = DEMO_SEED_PATH.read_text(encoding="utf-8")
    # This source file contains ordinary MySQL statements and whole-line SQL
    # comments; it does not contain stored procedures or delimiter directives.
    statements = []
    for line in content.splitlines():
        if line.lstrip().startswith("--"):
            continue
        statements.append(line)

    sql = "\n".join(statements)
    for index, statement in enumerate(sql.split(";"), start=1):
        statement = statement.strip()
        if not statement:
            continue
        try:
            cursor.execute(statement)
        except Exception as exc:
            logger.exception("Demo seed statement %d failed", index)
            try:
                exc.failed_step = f"demo seed statement {index}"
            except Exception:
                pass
            raise

    cursor.execute(
        "INSERT INTO medislot_seed_runs (seed_key) VALUES (%s)",
        (DEMO_SEED_KEY,)
    )
    logger.info("Demo doctor availability seed applied successfully")
    return True

def _seed_demo_hospitals(cursor):
    """One-time dev/test extension; preserve existing appointments and schedules."""
    key = "demo-hospitals-and-profiles-v2"
    cursor.execute("SELECT seed_key FROM medislot_seed_runs WHERE seed_key=%s", (key,))
    if cursor.fetchone():
        return False
    hospitals = [('MediSlot Sunrise Demo Hospital', 'Madhapur, Hyderabad'), ('MediSlot Greenfield Demo Hospital', 'Kukatpally, Hyderabad'), ('MediSlot Lakeside Demo Hospital', 'Gachibowli, Hyderabad'), ('MediSlot Harmony Demo Hospital', 'Secunderabad, Hyderabad')]
    existing = [('ananya.reddy@medislot.demo', 'TSMC-D1001', '$2b$12$bLb7nZbR81u45h95kM2xo./7PNnLLCu8S5klO5nZRK/0BS1Ey7Fu6', 0), ('rahul.verma@medislot.demo', 'TSMC-D1002', '$2b$12$VaqwAtg/MonL1tsEoG8Vke2NPsKTDLwT32fkjIF4yUg78aN9.SHFe', 1), ('meera.iyer@medislot.demo', 'TSMC-D1003', '$2b$12$.iAr841c/LXmjWM4yw9xzuPiFsVMrvgLnVsFs//GXBht0fN7q7ANO', 2), ('kiran.patel@medislot.demo', 'TSMC-D1004', '$2b$12$b2ipzFl3d6ADziiEKpEwvOE8xP5w5aTaip3du/xHWKMhrByZPIbPe', 3), ('sana.khan@medislot.demo', 'TSMC-D1005', '$2b$12$N8GISL0y78y32eLXB6tC9.vQo7R4IM23JlrDmzPhQ8Zf/iXKu6cya', 0), ('arjun.nair@medislot.demo', 'TSMC-D1006', '$2b$12$YEpbQr1okuyacOZqFwz8Quna9KRYZ1Q0ILidW/NQHUmC1RylfBi6i', 1), ('lakshmi.rao@medislot.demo', 'TSMC-D1007', '$2b$12$JDOULHv0EqK2LnBaPvInHe2aaYiotj6Pm6QyINmc6JnRcbyTfsVG.', 2), ('vikram.singh@medislot.demo', 'TSMC-D1008', '$2b$12$z397ymznIqb4XECouh3wyeIdpbHMSn56wjXEmINCOXoKrjLtRWgqa', 3), ('imran.ali@medislot.demo', 'TSMC-D1009', '$2b$12$dcwu1URToDuuFLeFEbEst.P/IoNK/UQyhQBd.zaV4sQyoyIyDmOtq', 0), ('pooja.sharma@medislot.demo', 'TSMC-D1010', '$2b$12$oMxYIQ4AvX4jMuy/wJBgNeox9ivMJb76Kay917fn82KFJl5T8DxJK', 1)]
    profiles = [('devika.menon@medislot.demo', 'Devika', 'Menon', 'General Medicine', 'TSMC-D1011', 10, 'MBBS, MD', 'English, Telugu', 0, '$2b$12$UhUdsd6hj0HJnichttDT0.fpQ4SSUgZ0besriWnHQrcd7mIZyYwEG'), ('rohan.desai@medislot.demo', 'Rohan', 'Desai', 'Cardiology', 'TSMC-D1012', 12, 'MBBS, MD, DM', 'English, Hindi', 1, '$2b$12$ziUxk1kfwe1XS/lx6uivP.j.KOI32tYO2NxsBGUg4M1Pr7JUxprF.'), ('nisha.varma@medislot.demo', 'Nisha', 'Varma', 'Dermatology', 'TSMC-D1013', 8, 'MBBS, MD', 'English, Telugu', 2, '$2b$12$/BtdrwGZxfEwwC3BKf.lGOkrlh0YwaALxy7FL9WBsGoHrB.XP/uHe')]
    hospital_ids = []
    for name, address in hospitals:
        cursor.execute("INSERT INTO hospitals (name,address,city,status) VALUES (%s,%s,'Hyderabad','active') ON DUPLICATE KEY UPDATE hospital_id=LAST_INSERT_ID(hospital_id)", (name,address))
        hospital_ids.append(int(cursor.lastrowid))
    for email, licence, password_hash, hospital_index in existing:
        cursor.execute("UPDATE users u JOIN doctors d ON d.user_id=u.user_id SET u.password_hash=%s,d.hospital_id=%s WHERE u.email=%s AND u.role='doctor' AND d.license_number=%s", (password_hash,hospital_ids[hospital_index],email,licence))
    for email, first, last, spec, licence, years, quals, langs, hospital_index, password_hash in profiles:
        cursor.execute("SELECT u.user_id, u.role, d.user_id FROM users u LEFT JOIN doctors d ON d.user_id=u.user_id WHERE u.email=%s", (email,))
        account = cursor.fetchone()
        if account:
            if account[1] == "doctor" and account[2] is not None:
                logger.info("Demo email already has a doctor profile; preserving existing account: %s", email)
                continue
            raise RuntimeError("Demo email belongs to an incompatible account: " + email)
        preferred = int(licence.rsplit("D", 1)[1])
        for number in list(range(preferred, 10000)) + list(range(1000, preferred)):
            candidate = f"TSMC-D{number:04d}"
            cursor.execute("SELECT user_id FROM doctors WHERE license_number=%s", (candidate,))
            if not cursor.fetchone():
                licence = candidate
                break
        else:
            raise RuntimeError("No available four-digit demo doctor licence")
        logger.info("Allocated demo doctor licence %s for %s", licence, email)
        name = "Dr. " + first + " " + last
        cursor.execute("INSERT INTO users (name,first_name,last_name,email,password_hash,role) VALUES (%s,%s,%s,%s,%s,'doctor')", (name,first,last,email,password_hash))
        user_id = int(cursor.lastrowid)
        cursor.execute("SELECT specialisation_id FROM specialisations WHERE name=%s", (spec,))
        specialisation_id = cursor.fetchone()[0]
        cursor.execute("INSERT INTO doctors (user_id,full_name,license_number,specialisation_id,hospital_id,years_experience,qualifications,languages,timezone) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'Asia/Kolkata')", (user_id,name,licence,specialisation_id,hospital_ids[hospital_index],years,quals,langs))
        cursor.execute("INSERT INTO consultation_types (doctor_user_id,name,duration_min,fee_amount,capacity,is_active) VALUES (%s,'General Consultation',30,500,1,1)", (user_id,))
        consultation_id = int(cursor.lastrowid)
        for day in range(1,6):
            cursor.execute("INSERT INTO availability_patterns (doctor_user_id,consultation_type_id,day_of_week,start_time,end_time) VALUES (%s,%s,%s,'09:00:00','12:00:00')", (user_id,consultation_id,day))
    cursor.execute("INSERT INTO medislot_seed_runs (seed_key) VALUES (%s)", (key,))
    logger.info("Demo hospital/profile extension applied")
    return True


# ---------------------------------------------------------
# MAIN LAMBDA HANDLER
# ---------------------------------------------------------

def _lambda_handler_impl(event, context):
    """
    Supported actions:

    initialize:
        Initialize missing schema tables.
        Refuse existing UUID-based user IDs.

    seed_demo_doctors:
        Apply the bundled demo doctor/availability SQL once.

    reset:
        Destructive reset, restricted to dev/test and
        requiring explicit confirmation.

    This function does not migrate existing UUID records.
    """
    event = event or {}

    action = event.get("action", "initialize")

    if action not in ("initialize", "seed_demo_doctors", "reset"):
        raise ValueError("Unknown action")

    environment = os.environ.get(
        "ENVIRONMENT",
        ""
    ).lower()

    # -----------------------------------------------------
    # VALIDATE RESET REQUEST
    # -----------------------------------------------------

    if action == "reset":
        if event.get("confirm") != "DELETE_ALL_DATA":
            raise ValueError(
                "Reset requires confirm=DELETE_ALL_DATA"
            )

        if environment not in ("dev", "test"):
            raise ValueError(
                "Database reset is allowed only in dev or test"
            )

    conn = None

    try:
        conn = _connect()

        database = os.environ.get(
            "DB_NAME",
            "medislot"
        )

        with conn.cursor() as cursor:

            if action == "seed_demo_doctors":
                if environment not in ("dev", "test"):
                    raise ValueError("Demo data seeding is allowed only in dev or test")

                if _uses_old_uuid_ids(cursor, database):
                    raise RuntimeError("Cannot seed demo data into the legacy UUID-based schema")

                applied = _seed_demo_doctors(cursor)
                extension_applied = _seed_demo_hospitals(cursor)
                applied = applied or extension_applied
                conn.commit()
                return response(
                    200,
                    {
                        "status": "ok",
                        "seed": "demo-doctor-availability-v1",
                        "applied": applied,
                        "message": "Demo doctor data seeded" if applied else "Demo doctor seed was already applied; no changes made"
                    }
                )

            # -------------------------------------------------
            # INITIALIZE
            # -------------------------------------------------

            if action == "initialize":

                if _uses_old_uuid_ids(cursor, database):
                    conn.rollback()

                    logger.warning(
                        "Old UUID-based schema detected"
                    )

                    return response(
                        409,
                        {
                            "message": (
                                "Existing UUID-based user IDs "
                                "were detected. Back up and "
                                "migrate existing data before "
                                "initializing the numeric-ID "
                                "schema. Do not reset a database "
                                "containing records you need "
                                "to preserve."
                            )
                        }
                    )

                _ensure_app_user(cursor, database)

                _create_schema(cursor)
                _migrate_appointment_reschedule_id(cursor, database)
                _migrate_cancellation_reason(cursor, database)
                _migrate_notification_dispatch_key(cursor, database)
                _migrate_blackout_dates(cursor, database)
                _remove_availability_exceptions(cursor, database)

                conn.commit()

                logger.info(
                    "Schema initialized successfully"
                )

                return response(
                    200,
                    {
                        "status": "ok",
                        "message": (
                            "Schema initialized successfully"
                        )
                    }
                )

            # -------------------------------------------------
            # RESET - DESTRUCTIVE
            # -------------------------------------------------

            logger.warning(
                "Explicit database reset requested"
            )

            _drop_schema(cursor)

            _ensure_app_user(cursor, database)

            _create_schema(cursor)
            _migrate_blackout_dates(cursor, database)
            _remove_availability_exceptions(cursor, database)

            conn.commit()

            logger.info(
                "Database reset completed"
            )

            return response(
                200,
                {
                    "status": "ok",
                    "message": (
                        "Database reset and schema created"
                    )
                }
            )

    # ---------------------------------------------------------
    # ERROR HANDLING
    # ---------------------------------------------------------

    except (
        BotoCoreError,
        ClientError,
        pymysql.MySQLError
    ) as exc:
        if conn:
            conn.rollback()

        logger.exception(
            "Schema initialization failed"
        )

        error_code = (
            exc.args[0]
            if exc.args and isinstance(exc.args[0], int)
            else None
        )

        return response(
            500,
            {
                "message": (
                    "Schema initialization failed"
                ),
                "error_type": type(exc).__name__,
                "error_code": error_code,
                "failed_step": getattr(exc, "failed_step", None)
            }
        )

    except Exception:
        if conn:
            conn.rollback()

        logger.exception(
            "Unexpected schema initialization error"
        )

        raise

    finally:
        if conn:
            try:
                conn.close()
            except Exception:
                logger.warning(
                    "Failed to close database connection"
                )

def lambda_handler(event, context):
    import time
    started = time.monotonic()
    result = _lambda_handler_impl(event, context)
    status = int((result or {}).get("statusCode", 500))
    level = "info" if 200 <= status < 300 or status in (404, 409) else ("warning" if status < 500 else "error")
    record = {
        "event": "http_response",
        "service": "schema-init",
        "action": (event or {}).get("action", "initialize"),
        "statusCode": status,
        "statusDescription": "Schema operation completed successfully" if status < 300 else ("Schema precondition or conflict was rejected" if status < 500 else "Schema initialization dependency or runtime failure"),
        "outcome": "success" if status < 300 else ("client_rejected" if status < 500 else "server_failure"),
        "requestId": getattr(context, "aws_request_id", None),
        "durationMs": round((time.monotonic() - started) * 1000, 2),
    }
    getattr(logger, level)(json.dumps(record, separators=(",", ":")))
    return result
