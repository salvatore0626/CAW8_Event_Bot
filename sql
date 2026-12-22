PRAGMA foreign_keys = ON;

-- =========================================================
-- USERS
-- =========================================================

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    discord_id TEXT NOT NULL UNIQUE,
    discord_username TEXT,
    display_name TEXT,

    rank TEXT NOT NULL DEFAULT 'Recruit',

    status TEXT NOT NULL DEFAULT 'Active',
    -- Active = attendance within last 500 days
    -- Retired = no attendance in last 500 days
    -- MIA = no longer in Discord server

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    CHECK (status IN ('Active', 'Retired', 'MIA'))
);


CREATE TABLE IF NOT EXISTS user_settings (
    discord_id TEXT PRIMARY KEY,

    timezone TEXT,

    notify_flight_lead INTEGER NOT NULL DEFAULT 1,
    notify_training_alerts INTEGER NOT NULL DEFAULT 1,
    notify_request_qual INTEGER NOT NULL DEFAULT 1,

    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE CASCADE
);


-- =========================================================
-- OPERATION TEMPLATES
-- =========================================================

CREATE TABLE IF NOT EXISTS op_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    name TEXT NOT NULL,
    description TEXT,

    type TEXT NOT NULL DEFAULT 'Normal',
    -- Normal, Mini, Arcade, Tournament, Training

    total_players INTEGER NOT NULL DEFAULT 16,
    flight_count INTEGER NOT NULL DEFAULT 0,

    briefing TEXT,
    creator TEXT,

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    CHECK (type IN ('Normal', 'Mini', 'Arcade', 'Tournament', 'Training'))
);


CREATE TABLE IF NOT EXISTS flight_templates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    op_template_id INTEGER NOT NULL,

    flight_index INTEGER NOT NULL,
    flight_letter TEXT NOT NULL,
    flight_name TEXT NOT NULL,

    aircraft TEXT,
    aircraft_count INTEGER,
    slot_count INTEGER NOT NULL DEFAULT 1,

    description TEXT,

    FOREIGN KEY (op_template_id) REFERENCES op_templates(id) ON DELETE CASCADE,

    UNIQUE (op_template_id, flight_index),
    UNIQUE (op_template_id, flight_letter)
);


-- =========================================================
-- SCHEDULED OP EVENTS
-- =========================================================

CREATE TABLE IF NOT EXISTS op_events (
    event_id INTEGER PRIMARY KEY AUTOINCREMENT,

    op_template_id INTEGER NOT NULL,

    scheduled_by TEXT,
    scheduled_at INTEGER NOT NULL,

    server_event_id TEXT,
    schedule_series_id TEXT,
    reservation_board_message_id TEXT,

    status TEXT NOT NULL DEFAULT 'Scheduled',
    -- Scheduled, Canceled, Briefing, Open, Complete

    reservation_slots INTEGER NOT NULL DEFAULT 0,

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    FOREIGN KEY (op_template_id) REFERENCES op_templates(id),
    FOREIGN KEY (scheduled_by) REFERENCES users(discord_id),

    CHECK (status IN ('Scheduled', 'Canceled', 'Briefing', 'Open', 'Complete'))
);


-- =========================================================
-- OP RESERVATIONS
-- =========================================================

CREATE TABLE IF NOT EXISTS op_reservations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    op_event_id INTEGER NOT NULL,

    slot_index INTEGER NOT NULL,
    slot_label TEXT NOT NULL,

    reserved_by TEXT,
    reserved_at INTEGER,

    status TEXT NOT NULL DEFAULT 'open',
    -- open, reserved, locked, canceled

    FOREIGN KEY (op_event_id) REFERENCES op_events(event_id) ON DELETE CASCADE,
    FOREIGN KEY (reserved_by) REFERENCES users(discord_id),

    UNIQUE (op_event_id, slot_index),

    CHECK (status IN ('open', 'reserved', 'locked', 'canceled'))
);


-- =========================================================
-- ATTENDANCE
-- Most fields allow NULL to support old imported attendance.
-- =========================================================

CREATE TABLE IF NOT EXISTS attendance (
    entry_id INTEGER PRIMARY KEY AUTOINCREMENT,

    scheduled_op_id INTEGER,

    op_template_name TEXT,

    entry_slot_index INTEGER,

    discord_id TEXT,
    user_name TEXT,

    slot TEXT,
    aircraft TEXT,

    combat_deaths INTEGER,

    landing_type TEXT,

    wires INTEGER,
    bolters INTEGER,

    attend_type TEXT,
    -- normal, late, archive, manual

    op_remarks TEXT,
    fl_remarks TEXT,
    note_remarks TEXT,
    flight_lead_rating INTEGER,

    status TEXT NOT NULL DEFAULT 'open',
    -- open, submitted, complete

    type TEXT NOT NULL DEFAULT 'normal',
    -- normal, manual

    created_at INTEGER,
    logged_at INTEGER,
    updated_at INTEGER,

    FOREIGN KEY (scheduled_op_id) REFERENCES op_events(event_id) ON DELETE SET NULL,
    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE SET NULL,

    CHECK (
        attend_type IS NULL OR
        attend_type IN ('normal', 'late', 'archive', 'manual')
    ),

    CHECK (status IN ('open', 'submitted', 'complete')),
    CHECK (type IN ('normal', 'manual'))
);


-- =========================================================
-- DO NOT PROMOTE
-- =========================================================

CREATE TABLE IF NOT EXISTS do_not_promote (
    discord_id TEXT PRIMARY KEY,

    reason TEXT,
    max_rank TEXT,

    performed_by_id TEXT,

    created_at INTEGER NOT NULL,

    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE CASCADE,
    FOREIGN KEY (performed_by_id) REFERENCES users(discord_id)
);


-- =========================================================
-- ADMIN LOG
-- =========================================================

CREATE TABLE IF NOT EXISTS admin_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    action TEXT NOT NULL,

    user_discord_id TEXT,
    performed_by_id TEXT,

    before_json TEXT,
    after_json TEXT,

    reason TEXT,

    created_at INTEGER NOT NULL,

    FOREIGN KEY (user_discord_id) REFERENCES users(discord_id),
    FOREIGN KEY (performed_by_id) REFERENCES users(discord_id)
);


-- =========================================================
-- REQUEST QUALIFICATION
-- =========================================================

CREATE TABLE IF NOT EXISTS request_qual (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    discord_id TEXT,
    discord_username TEXT,

    min_requirements TEXT,

    of_age INTEGER,
    hours REAL,

    preferred_aircraft TEXT,
    timezone TEXT,

    availability_start TEXT,
    availability_end TEXT,
    dotw TEXT,

    remarks TEXT,

    status TEXT NOT NULL DEFAULT 'pending',
    -- pending, approved, denied, cancelled, completed

    referral TEXT,

    times_pinged INTEGER NOT NULL DEFAULT 0,

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE SET NULL,

    CHECK (status IN ('pending', 'approved', 'denied', 'cancelled', 'completed'))
);


-- =========================================================
-- QUALIFICATION LOG
-- =========================================================

CREATE TABLE IF NOT EXISTS qual_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    request_qual_id INTEGER,

    instructor_discord_id TEXT,
    instructor_username TEXT,

    applicant_discord_id TEXT,
    applicant_username TEXT,

    carrier_rating INTEGER,
    carrier_remarks TEXT,

    case1_rating INTEGER,
    case1_remarks TEXT,

    formation_rating INTEGER,
    formation_remarks TEXT,

    ag_rating INTEGER,
    ag_remarks TEXT,

    aa_rating INTEGER,
    aa_remarks TEXT,

    tank_rating INTEGER,
    tank_remarks TEXT,

    vibe_rating INTEGER,
    vibe_remarks TEXT,

    -- Legacy compatibility column. New code prefers vibe_rating / vibe_remarks.
    vibe TEXT,

    pass INTEGER,

    remarks TEXT,

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    FOREIGN KEY (request_qual_id) REFERENCES request_qual(id) ON DELETE SET NULL,
    FOREIGN KEY (instructor_discord_id) REFERENCES users(discord_id) ON DELETE SET NULL,
    FOREIGN KEY (applicant_discord_id) REFERENCES users(discord_id) ON DELETE SET NULL
);



-- =========================================================
-- PLAYER AWARDS
-- =========================================================

CREATE TABLE IF NOT EXISTS player_awards (
    award_id INTEGER PRIMARY KEY AUTOINCREMENT,

    discord_id TEXT NOT NULL,

    award_type TEXT NOT NULL
        CHECK (award_type IN ('ACE', 'GOLDEN_WRENCH', 'SAFETY_S', 'BATTLE_E')),

    award_source TEXT NOT NULL
        CHECK (award_source IN ('auto', 'manual')),

    award_key TEXT NOT NULL UNIQUE,

    source_event_id INTEGER,
    source_attendance_entry_id INTEGER,

    earned_at INTEGER NOT NULL,
    awarded_at INTEGER NOT NULL,

    status TEXT NOT NULL DEFAULT 'active'
        CHECK (status IN ('active', 'revoked')),

    revoked_at INTEGER,

    granted_by_id TEXT,

    notes TEXT,
    details_json TEXT,

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE CASCADE,
    FOREIGN KEY (source_event_id) REFERENCES op_events(event_id) ON DELETE SET NULL,
    FOREIGN KEY (source_attendance_entry_id) REFERENCES attendance(entry_id) ON DELETE SET NULL,
    FOREIGN KEY (granted_by_id) REFERENCES users(discord_id) ON DELETE SET NULL
);


-- =========================================================
-- EW QUIZ ATTEMPTS
-- =========================================================

CREATE TABLE IF NOT EXISTS eq_quiz_attempts (
    attempt_id INTEGER PRIMARY KEY AUTOINCREMENT,

    discord_id TEXT NOT NULL,
    discord_username TEXT,
    display_name TEXT,

    quiz_version TEXT NOT NULL,

    status TEXT NOT NULL DEFAULT 'Started',
    -- Started, Incomplete, Passed, Fail

    passing_score REAL NOT NULL,
    score_percent REAL,

    correct_count INTEGER NOT NULL DEFAULT 0,
    total_questions INTEGER NOT NULL,

    current_question_index INTEGER NOT NULL DEFAULT 0,

    question_order_json TEXT NOT NULL DEFAULT '[]',
    answer_order_json TEXT NOT NULL DEFAULT '{}',
    answers_json TEXT NOT NULL DEFAULT '{}',

    started_at INTEGER NOT NULL,
    expires_at INTEGER NOT NULL,
    completed_at INTEGER,

    role_awarded INTEGER NOT NULL DEFAULT 0,

    updated_at INTEGER NOT NULL,

    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE CASCADE,

    CHECK (status IN ('Started', 'Incomplete', 'Passed', 'Fail'))
);

-- =========================================================
-- PRACTICE
-- =========================================================

CREATE TABLE IF NOT EXISTS practice (
    id INTEGER PRIMARY KEY AUTOINCREMENT,

    discord_id TEXT,

    class TEXT NOT NULL,

    notify INTEGER NOT NULL DEFAULT 1,
    max_notify INTEGER NOT NULL DEFAULT 3,

    status TEXT NOT NULL DEFAULT 'active',
    -- active, paused, complete, cancelled

    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,

    FOREIGN KEY (discord_id) REFERENCES users(discord_id) ON DELETE SET NULL,

    CHECK (status IN ('active', 'paused', 'complete', 'cancelled'))
);


-- =========================================================
-- INDEXES
-- =========================================================

CREATE INDEX IF NOT EXISTS idx_users_discord_id
ON users(discord_id);

CREATE INDEX IF NOT EXISTS idx_users_status
ON users(status);

CREATE INDEX IF NOT EXISTS idx_users_rank
ON users(rank);


CREATE INDEX IF NOT EXISTS idx_user_settings_discord_id
ON user_settings(discord_id);


CREATE INDEX IF NOT EXISTS idx_op_templates_name
ON op_templates(name);

CREATE INDEX IF NOT EXISTS idx_op_templates_type
ON op_templates(type);


CREATE INDEX IF NOT EXISTS idx_flight_templates_op_template
ON flight_templates(op_template_id);

CREATE INDEX IF NOT EXISTS idx_flight_templates_aircraft
ON flight_templates(aircraft);


CREATE INDEX IF NOT EXISTS idx_op_events_template
ON op_events(op_template_id);

CREATE INDEX IF NOT EXISTS idx_op_events_scheduled_at
ON op_events(scheduled_at);

CREATE INDEX IF NOT EXISTS idx_op_events_status
ON op_events(status);

CREATE INDEX IF NOT EXISTS idx_op_events_schedule_series
ON op_events(schedule_series_id);


CREATE INDEX IF NOT EXISTS idx_op_reservations_event
ON op_reservations(op_event_id);

CREATE INDEX IF NOT EXISTS idx_op_reservations_reserved_by
ON op_reservations(reserved_by);

CREATE INDEX IF NOT EXISTS idx_op_reservations_status
ON op_reservations(status);


CREATE INDEX IF NOT EXISTS idx_attendance_scheduled_op
ON attendance(scheduled_op_id);

CREATE INDEX IF NOT EXISTS idx_attendance_discord_id
ON attendance(discord_id);

CREATE INDEX IF NOT EXISTS idx_attendance_logged_at
ON attendance(logged_at);

CREATE INDEX IF NOT EXISTS idx_attendance_created_at
ON attendance(created_at);

CREATE INDEX IF NOT EXISTS idx_attendance_op_template_name
ON attendance(op_template_name);

CREATE INDEX IF NOT EXISTS idx_attendance_user_name
ON attendance(user_name);

CREATE INDEX IF NOT EXISTS idx_attendance_aircraft
ON attendance(aircraft);

CREATE INDEX IF NOT EXISTS idx_attendance_status
ON attendance(status);

CREATE INDEX IF NOT EXISTS idx_attendance_type
ON attendance(type);


CREATE INDEX IF NOT EXISTS idx_do_not_promote_discord_id
ON do_not_promote(discord_id);


CREATE INDEX IF NOT EXISTS idx_admin_log_user
ON admin_log(user_discord_id);

CREATE INDEX IF NOT EXISTS idx_admin_log_performed_by
ON admin_log(performed_by_id);

CREATE INDEX IF NOT EXISTS idx_admin_log_created_at
ON admin_log(created_at);

CREATE INDEX IF NOT EXISTS idx_admin_log_action
ON admin_log(action);


CREATE INDEX IF NOT EXISTS idx_request_qual_discord_id
ON request_qual(discord_id);

CREATE INDEX IF NOT EXISTS idx_request_qual_status
ON request_qual(status);

CREATE INDEX IF NOT EXISTS idx_request_qual_created_at
ON request_qual(created_at);

CREATE INDEX IF NOT EXISTS idx_request_qual_times_pinged
ON request_qual(times_pinged);


CREATE INDEX IF NOT EXISTS idx_qual_log_applicant
ON qual_log(applicant_discord_id);

CREATE INDEX IF NOT EXISTS idx_qual_log_instructor
ON qual_log(instructor_discord_id);

CREATE INDEX IF NOT EXISTS idx_qual_log_request
ON qual_log(request_qual_id);




CREATE INDEX IF NOT EXISTS idx_player_awards_player_type_date
ON player_awards(discord_id, award_type, earned_at DESC);

CREATE INDEX IF NOT EXISTS idx_player_awards_status_date
ON player_awards(status, earned_at DESC);

CREATE INDEX IF NOT EXISTS idx_player_awards_event
ON player_awards(source_event_id);


CREATE INDEX IF NOT EXISTS idx_eq_quiz_attempts_discord_status
ON eq_quiz_attempts(discord_id, status);

CREATE INDEX IF NOT EXISTS idx_eq_quiz_attempts_expires
ON eq_quiz_attempts(status, expires_at);

CREATE INDEX IF NOT EXISTS idx_practice_discord_id
ON practice(discord_id);

CREATE INDEX IF NOT EXISTS idx_practice_status
ON practice(status);

CREATE INDEX IF NOT EXISTS idx_practice_class
ON practice(class);