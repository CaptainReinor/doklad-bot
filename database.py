"""SQLite persistence shared by the bot and the Mini App."""
import json
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from attendance import GROUP as ATTENDANCE_GROUP
from attendance import SETTINGS_KEY as ATTENDANCE_SETTINGS_KEY
from attendance import default_settings as default_attendance_settings
from attendance import validate_settings as validate_attendance_settings
from catalog import NOTIFICATION_DEFAULTS, load_catalog
from essay_assignment import OPTIONS as ESSAY_OPTIONS
from essay_assignment import SUBJECT as ESSAY_SUBJECT
from ses_assignment import OPTIONS as SES_OPTIONS
from ses_assignment import SUBJECT as SES_SUBJECT
from settings import APP_TIMEZONE, DATABASE_PATH, TOPIC_NOTIFICATION_BATCH_DELAY


class BookingConflict(ValueError):
    pass


class TopicInUse(ValueError):
    pass


def timestamp():
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path=DATABASE_PATH):
        self.path = Path(path).resolve()

    @contextmanager
    def connection(self):
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA foreign_keys=ON')
        conn.execute('PRAGMA busy_timeout=15000')
        conn.execute('PRAGMA synchronous=NORMAL')
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connection() as conn:
            conn.execute('PRAGMA journal_mode=WAL')
            schema_version = conn.execute('PRAGMA user_version').fetchone()[0]
            columns = {r['name'] for r in conn.execute('PRAGMA table_info(bookings)')}
            legacy = bool(columns) and 'group_name' not in columns
            if legacy:
                backup_path = self.path.with_name(self.path.name + '.before-v2.bak')
                if not backup_path.exists():
                    with sqlite3.connect(backup_path) as backup:
                        conn.backup(backup)
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('''CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY, first_name TEXT, last_name TEXT,
                group_name TEXT, registered_at TEXT)''')
            if 'username' not in {r['name'] for r in conn.execute('PRAGMA table_info(users)')}:
                conn.execute("ALTER TABLE users ADD COLUMN username TEXT NOT NULL DEFAULT ''")
            if legacy:
                conn.execute('ALTER TABLE bookings RENAME TO bookings_v1')
            conn.execute('''CREATE TABLE IF NOT EXISTS bookings (
                id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL,
                booked_by TEXT NOT NULL, user_id INTEGER NOT NULL,
                group_name TEXT NOT NULL, created_at TEXT NOT NULL,
                UNIQUE(topic, user_id))''')
            if legacy:
                conn.execute('''INSERT INTO bookings (id, topic, booked_by, user_id, group_name, created_at)
                    SELECT b.id, b.topic, b.booked_by, b.user_id,
                        COALESCE(NULLIF(u.group_name, ''), 'Не указана'), ?
                    FROM bookings_v1 b LEFT JOIN users u ON u.user_id=b.user_id''', (timestamp(),))
                conn.execute('DROP TABLE bookings_v1')
            if schema_version < 8 and not legacy:
                conn.execute('ALTER TABLE bookings RENAME TO bookings_before_v8')
                conn.execute('''CREATE TABLE bookings (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, topic TEXT NOT NULL,
                    booked_by TEXT NOT NULL, user_id INTEGER NOT NULL,
                    group_name TEXT NOT NULL, created_at TEXT NOT NULL,
                    UNIQUE(topic, user_id))''')
                conn.execute('''INSERT OR IGNORE INTO bookings
                    (id, topic, booked_by, user_id, group_name, created_at)
                    SELECT id, topic, booked_by, user_id, group_name, created_at
                    FROM bookings_before_v8''')
                conn.execute('DROP TABLE bookings_before_v8')
            conn.execute('''CREATE TABLE IF NOT EXISTS schedule (
                id INTEGER PRIMARY KEY AUTOINCREMENT, group_name TEXT, day_of_week TEXT,
                time TEXT, subject TEXT, teacher TEXT)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS notification_settings (
                user_id INTEGER NOT NULL, kind TEXT NOT NULL, enabled INTEGER NOT NULL,
                PRIMARY KEY(user_id, kind))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS notification_jobs (
                event_key TEXT NOT NULL, user_id INTEGER NOT NULL, kind TEXT NOT NULL,
                message TEXT NOT NULL, sent_at REAL, claimed_at REAL,
                attempts INTEGER NOT NULL DEFAULT 0, next_attempt REAL NOT NULL DEFAULT 0,
                PRIMARY KEY(event_key, user_id))''')
            conn.execute('CREATE TABLE IF NOT EXISTS app_meta (key TEXT PRIMARY KEY, value TEXT)')
            conn.execute('INSERT OR IGNORE INTO app_meta (key, value) VALUES (?, ?)',
                         (ATTENDANCE_SETTINGS_KEY, json.dumps(default_attendance_settings(), ensure_ascii=False)))
            # Schedule changes no longer produce notifications, including queued legacy jobs.
            conn.execute("DELETE FROM notification_settings WHERE kind='schedule'")
            conn.execute('''UPDATE notification_jobs SET sent_at=?, claimed_at=NULL
                WHERE kind='schedule' AND sent_at IS NULL''', (time.time(),))
            conn.execute("DELETE FROM app_meta WHERE key='schedule_hash'")
            conn.execute('''CREATE TABLE IF NOT EXISTS topics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL COLLATE NOCASE UNIQUE,
                subject TEXT NOT NULL DEFAULT '',
                display_number INTEGER NOT NULL DEFAULT 0,
                is_common INTEGER NOT NULL DEFAULT 0,
                is_multi INTEGER NOT NULL DEFAULT 0,
                group_name TEXT NOT NULL DEFAULT 'МН-4-25-01',
                url TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                deleted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)''')
            if 'subject' not in {r['name'] for r in conn.execute('PRAGMA table_info(topics)')}:
                conn.execute("ALTER TABLE topics ADD COLUMN subject TEXT NOT NULL DEFAULT ''")
            topic_columns = {r['name'] for r in conn.execute('PRAGMA table_info(topics)')}
            if 'display_number' not in topic_columns:
                conn.execute("ALTER TABLE topics ADD COLUMN display_number INTEGER NOT NULL DEFAULT 0")
            if 'is_common' not in topic_columns:
                conn.execute("ALTER TABLE topics ADD COLUMN is_common INTEGER NOT NULL DEFAULT 0")
            if 'is_multi' not in topic_columns:
                conn.execute("ALTER TABLE topics ADD COLUMN is_multi INTEGER NOT NULL DEFAULT 0")
            if 'group_name' not in topic_columns:
                conn.execute("ALTER TABLE topics ADD COLUMN group_name TEXT NOT NULL DEFAULT 'МН-4-25-01'")
            if 'url' not in topic_columns:
                conn.execute("ALTER TABLE topics ADD COLUMN url TEXT NOT NULL DEFAULT ''")
            now = timestamp()
            conn.executemany('''INSERT OR IGNORE INTO topics
                (id, title, subject, display_number, is_common, is_multi, group_name,
                 active, deleted, created_at, updated_at)
                VALUES (?, ?, ?, ?, 0, 0, ?, 1, 0, ?, ?)''',
                [(topic['id'], topic['title'], topic.get('subject', ''),
                  topic.get('number', topic['id']),
                  topic.get('group', 'МН-4-25-01'), now, now)
                 for topic in load_catalog()['topics']])
            conn.executemany('''UPDATE topics SET subject=?, updated_at=?
                WHERE id=? AND subject='' AND deleted=0''',
                [(topic['subject'], now, topic['id']) for topic in load_catalog()['topics']
                 if topic.get('subject')])
            if schema_version < 8:
                # Preserve legacy bookings: a topic used by one group follows that group.
                # Conflicting cross-group rows become a locked common topic until an admin
                # removes the obsolete booking(s).
                conn.execute('''UPDATE topics SET group_name=(
                        SELECT MIN(b.group_name) FROM bookings b WHERE b.topic=topics.title)
                    WHERE (SELECT COUNT(DISTINCT b.group_name) FROM bookings b
                           WHERE b.topic=topics.title)=1''')
                conn.execute('''UPDATE topics SET is_common=1, is_multi=0, group_name=''
                    WHERE (SELECT COUNT(DISTINCT b.group_name) FROM bookings b
                           WHERE b.topic=topics.title)>1''')
            conn.execute('''CREATE TABLE IF NOT EXISTS lessons (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_date TEXT NOT NULL,
                day_name TEXT NOT NULL,
                lesson_time TEXT NOT NULL,
                lesson_type TEXT NOT NULL,
                subject TEXT NOT NULL,
                teacher TEXT NOT NULL,
                room TEXT NOT NULL,
                group_name TEXT NOT NULL,
                meeting_url TEXT NOT NULL DEFAULT '',
                active INTEGER NOT NULL DEFAULT 1,
                deleted INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)''')
            if 'meeting_url' not in {r['name'] for r in conn.execute('PRAGMA table_info(lessons)')}:
                conn.execute("ALTER TABLE lessons ADD COLUMN meeting_url TEXT NOT NULL DEFAULT ''")
            # NULL preserves automatic lists for lessons created before the switch existed.
            if 'speaker_queue' not in {r['name'] for r in conn.execute('PRAGMA table_info(lessons)')}:
                conn.execute('ALTER TABLE lessons ADD COLUMN speaker_queue INTEGER CHECK (speaker_queue IN (0,1))')
            if 'topic_required' not in {r['name'] for r in conn.execute('PRAGMA table_info(lessons)')}:
                conn.execute('ALTER TABLE lessons ADD COLUMN topic_required INTEGER NOT NULL DEFAULT 1 '
                             'CHECK (topic_required IN (0,1))')
            conn.executemany('''INSERT OR IGNORE INTO lessons
                (id, lesson_date, day_name, lesson_time, lesson_type, subject, teacher,
                 room, group_name, meeting_url, active, deleted, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)''',
                [(index, item['date'], item['day'], item['time'], item['type'], item['subject'],
                  item['teacher'], item['room'], item['group'], item.get('url', ''), now, now)
                 for index, item in enumerate(load_catalog()['schedule'], 1)])
            conn.execute('''CREATE TABLE IF NOT EXISTS student_presentations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lesson_id INTEGER NOT NULL,
                user_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                topic TEXT NOT NULL,
                topic_key TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(lesson_id, user_id),
                UNIQUE(lesson_id, position),
                UNIQUE(lesson_id, topic_key),
                FOREIGN KEY(lesson_id) REFERENCES lessons(id) ON DELETE CASCADE,
                FOREIGN KEY(user_id) REFERENCES users(user_id) ON DELETE CASCADE)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS deadlines (
                kind TEXT NOT NULL, item_id INTEGER NOT NULL, deadline TEXT NOT NULL,
                PRIMARY KEY(kind, item_id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS assignments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                subject TEXT NOT NULL,
                description TEXT NOT NULL,
                deadline TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)''')
            if 'url' not in {r['name'] for r in conn.execute('PRAGMA table_info(assignments)')}:
                conn.execute("ALTER TABLE assignments ADD COLUMN url TEXT NOT NULL DEFAULT ''")
            conn.execute('''CREATE TABLE IF NOT EXISTS assignment_options (
                assignment_id INTEGER NOT NULL,
                option_number INTEGER NOT NULL,
                title TEXT NOT NULL,
                claimed_by INTEGER,
                claimed_at TEXT,
                PRIMARY KEY(assignment_id, option_number),
                FOREIGN KEY(assignment_id) REFERENCES assignments(id) ON DELETE CASCADE,
                FOREIGN KEY(claimed_by) REFERENCES users(user_id) ON DELETE SET NULL)''')
            if 'details' not in {r['name'] for r in conn.execute('PRAGMA table_info(assignment_options)')}:
                conn.execute("ALTER TABLE assignment_options ADD COLUMN details TEXT NOT NULL DEFAULT ''")
            conn.execute('''CREATE UNIQUE INDEX IF NOT EXISTS idx_assignment_one_choice_per_student
                ON assignment_options(assignment_id, claimed_by) WHERE claimed_by IS NOT NULL''')
            conn.execute('''CREATE TABLE IF NOT EXISTS topic_drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                admin_id INTEGER NOT NULL,
                title TEXT NOT NULL COLLATE NOCASE,
                subject TEXT NOT NULL,
                display_number INTEGER NOT NULL DEFAULT 0,
                deadline TEXT NOT NULL DEFAULT '',
                is_common INTEGER NOT NULL DEFAULT 0,
                is_multi INTEGER NOT NULL DEFAULT 0,
                group_name TEXT NOT NULL DEFAULT 'МН-4-25-01',
                url TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(admin_id, title))''')
            if 'url' not in {r['name'] for r in conn.execute('PRAGMA table_info(topic_drafts)')}:
                conn.execute("ALTER TABLE topic_drafts ADD COLUMN url TEXT NOT NULL DEFAULT ''")
            if 'display_number' not in {r['name'] for r in conn.execute('PRAGMA table_info(topic_drafts)')}:
                conn.execute("ALTER TABLE topic_drafts ADD COLUMN display_number INTEGER NOT NULL DEFAULT 0")
            conn.execute('''CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor_id INTEGER NOT NULL,
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER,
                summary TEXT NOT NULL,
                created_at TEXT NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS activity_daily (
                activity_date TEXT NOT NULL,
                user_id INTEGER NOT NULL,
                visits INTEGER NOT NULL DEFAULT 1,
                last_seen REAL NOT NULL,
                PRIMARY KEY(activity_date, user_id))''')
            conn.execute('''CREATE TABLE IF NOT EXISTS announcements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL)''')
            conn.execute('''CREATE TABLE IF NOT EXISTS presentation_queue (
                queue_date TEXT NOT NULL,
                subject TEXT NOT NULL,
                topic_id INTEGER NOT NULL,
                position INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                PRIMARY KEY(queue_date, subject, topic_id),
                UNIQUE(queue_date, subject, position),
                FOREIGN KEY(topic_id) REFERENCES topics(id) ON DELETE CASCADE)''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_topic ON bookings(topic)')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_user ON bookings(user_id)')
            conn.execute('''CREATE INDEX IF NOT EXISTS idx_notification_pending
                ON notification_jobs(sent_at, next_attempt, claimed_at)''')
            conn.execute('CREATE INDEX IF NOT EXISTS idx_activity_date ON activity_daily(activity_date)')
            conn.execute('''CREATE INDEX IF NOT EXISTS idx_lessons_visible
                ON lessons(deleted, active, lesson_date)''')
            conn.execute('''CREATE INDEX IF NOT EXISTS idx_topics_visible
                ON topics(deleted, active, group_name)''')
            if schema_version < 6:
                conn.execute("DELETE FROM deadlines WHERE kind='assignments'")
                conn.execute('''UPDATE notification_jobs SET sent_at=?
                    WHERE sent_at IS NULL AND event_key LIKE 'deadline:assignments:%' ''', (time.time(),))
            if schema_version < 9:
                migration_time = time.time()
                # Do not release notifications created by the old, noisy rules after restart.
                conn.execute('''UPDATE notification_jobs SET sent_at=?
                    WHERE sent_at IS NULL AND (
                        kind IN ('bookings', 'queue', 'topics') OR
                        (kind='assignments' AND event_key NOT LIKE 'deadline:%'))''',
                             (migration_time,))
                conn.execute("DELETE FROM notification_settings WHERE kind IN ('bookings', 'queue')")
            if schema_version < 14:
                english = 'Иностранный язык профессиональных коммуникаций'
                for lesson in (item for item in load_catalog()['schedule']
                               if item['subject'] == english):
                    existing = conn.execute('''SELECT id FROM lessons
                        WHERE lesson_date=? AND subject=? AND group_name=?
                        ORDER BY deleted, id LIMIT 1''',
                                            (lesson['date'], english, lesson['group'])).fetchone()
                    if existing:
                        conn.execute('''UPDATE lessons SET active=1, deleted=0, updated_at=?
                            WHERE id=?''', (now, existing['id']))
                        continue
                    shared = conn.execute('''SELECT id FROM lessons
                        WHERE lesson_date=? AND subject=? AND group_name=''
                        ORDER BY deleted, id LIMIT 1''', (lesson['date'], english)).fetchone()
                    if shared:
                        conn.execute('''UPDATE lessons SET group_name=?, active=1, deleted=0,
                            updated_at=? WHERE id=?''', (lesson['group'], now, shared['id']))
                        continue
                    conn.execute('''INSERT INTO lessons
                        (lesson_date, day_name, lesson_time, lesson_type, subject, teacher,
                         room, group_name, meeting_url, active, deleted, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)''',
                                 (lesson['date'], lesson['day'], lesson['time'], lesson['type'],
                                  lesson['subject'], lesson['teacher'], lesson['room'],
                                  lesson['group'], lesson.get('url', ''), now, now))
            if schema_version < 15:
                # Visible topic numbers are scoped to a subject. Technical SQLite IDs
                # may contain gaps after deletion and must never be shown to students.
                counters = {}
                for row in conn.execute('''SELECT id, subject FROM topics
                    WHERE deleted=0 ORDER BY subject COLLATE NOCASE, id'''):
                    number = counters.get(row['subject'], 0) + 1
                    counters[row['subject']] = number
                    conn.execute('UPDATE topics SET display_number=? WHERE id=?',
                                 (number, row['id']))
            # Archives may reuse visible numbers. Current-number uniqueness is checked
            # under BEGIN IMMEDIATE, including topics archived by a passed deadline.
            conn.execute('DROP INDEX IF EXISTS idx_topics_subject_number')
            conn.execute('''CREATE INDEX idx_topics_subject_number
                ON topics(subject, display_number) WHERE deleted=0''')
            conn.execute('PRAGMA user_version=19')

    @staticmethod
    def _user(conn, user_id):
        row = conn.execute('SELECT * FROM users WHERE user_id=?', (user_id,)).fetchone()
        return dict(row) if row else None

    def get_user(self, user_id):
        with self.connection() as conn:
            return self._user(conn, user_id)

    def get_all_users(self):
        with self.connection() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM users ORDER BY registered_at, user_id')]

    def record_visit(self, user_id, observed_at=None, *, session_timeout=1800):
        """Count a new visit after inactivity without counting background polling."""
        if type(user_id) is not int:
            raise ValueError('Некорректный пользователь.')
        if observed_at is None:
            moment = datetime.now(timezone.utc)
        elif isinstance(observed_at, datetime):
            moment = observed_at if observed_at.tzinfo else observed_at.replace(tzinfo=ZoneInfo(APP_TIMEZONE))
        else:
            moment = datetime.fromtimestamp(float(observed_at), timezone.utc)
        observed_ts = moment.timestamp()
        activity_date = moment.astimezone(ZoneInfo(APP_TIMEZONE)).date().isoformat()
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('''SELECT visits, last_seen FROM activity_daily
                WHERE activity_date=? AND user_id=?''', (activity_date, user_id)).fetchone()
            if row is None:
                conn.execute('''INSERT INTO activity_daily (activity_date, user_id, visits, last_seen)
                    VALUES (?, ?, 1, ?)''', (activity_date, user_id, observed_ts))
                return True
            is_new_visit = observed_ts - row['last_seen'] >= session_timeout
            conn.execute('''UPDATE activity_daily SET visits=visits+?, last_seen=?
                WHERE activity_date=? AND user_id=?''',
                         (int(is_new_visit), max(observed_ts, row['last_seen']), activity_date, user_id))
            return is_new_visit

    def get_admin_stats(self, *, days=30, today=None):
        if not isinstance(days, int) or not 1 <= days <= 366:
            raise ValueError('Некорректный период статистики.')
        if today is None:
            current_day = datetime.now(ZoneInfo(APP_TIMEZONE)).date()
        elif isinstance(today, datetime):
            current_day = today.astimezone(ZoneInfo(APP_TIMEZONE)).date() if today.tzinfo else today.date()
        elif isinstance(today, date):
            current_day = today
        else:
            current_day = date.fromisoformat(str(today))
        first_day = current_day - timedelta(days=days - 1)
        with self.connection() as conn:
            daily_rows = {row['activity_date']: row['visits'] for row in conn.execute(
                '''SELECT activity_date, SUM(visits) AS visits FROM activity_daily
                   WHERE activity_date BETWEEN ? AND ? GROUP BY activity_date''',
                (first_day.isoformat(), current_day.isoformat()))}
            total_users = conn.execute('SELECT COUNT(*) FROM users').fetchone()[0]
            eligible_counts = {kind: total_users for kind in NOTIFICATION_DEFAULTS}
            eligible_counts['attendance'] = conn.execute(
                'SELECT COUNT(*) FROM users WHERE group_name=?', (ATTENDANCE_GROUP,)).fetchone()[0]
            enabled_counts = {kind: int(default) * eligible_counts[kind]
                              for kind, default in NOTIFICATION_DEFAULTS.items()}
            for row in conn.execute('''SELECT s.kind, s.enabled, u.group_name FROM notification_settings s
                JOIN users u ON u.user_id=s.user_id'''):
                if (row['kind'] in NOTIFICATION_DEFAULTS and
                        (row['kind'] != 'attendance' or row['group_name'] == ATTENDANCE_GROUP)):
                    enabled_counts[row['kind']] += int(bool(row['enabled'])) - int(
                        NOTIFICATION_DEFAULTS[row['kind']])
        daily = [{'date': (first_day + timedelta(days=offset)).isoformat(),
                  'visits': int(daily_rows.get((first_day + timedelta(days=offset)).isoformat(), 0))}
                 for offset in range(days)]
        return {
            'registeredUsers': total_users,
            'visitsToday': daily[-1]['visits'],
            'visits7Days': sum(row['visits'] for row in daily[-7:]),
            'visits30Days': sum(row['visits'] for row in daily),
            'dailyVisits': daily,
            'notifications': [
                {'kind': kind, 'enabled': enabled_counts[kind],
                 **({'eligibleUsers': eligible_counts[kind]} if kind == 'attendance' else {}),
                 'percent': round(enabled_counts[kind] * 100 / eligible_counts[kind]) if eligible_counts[kind] else 0}
                for kind in NOTIFICATION_DEFAULTS
            ]
        }

    def save_user(self, user_id, first_name, last_name, group_name, username=''):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                previous = self._user(conn, user_id)
                if previous and previous['group_name'] != group_name:
                    booked_topics = conn.execute('''SELECT t.*, b.id AS booking_id
                        FROM bookings b JOIN topics t ON t.title=b.topic
                        WHERE b.user_id=? AND t.deleted=0''', (user_id,)).fetchall()
                    for topic in booked_topics:
                        if not topic['is_common'] and topic['group_name'] != group_name:
                            raise BookingConflict(
                                'Сначала отмените темы, предназначенные для вашей текущей группы.')
                        if topic['is_common'] and topic['is_multi']:
                            other_groups = {row['group_name'] for row in conn.execute(
                                'SELECT group_name FROM bookings WHERE topic=? AND user_id<>?',
                                (topic['title'], user_id))}
                            if other_groups and other_groups != {group_name}:
                                raise BookingConflict(
                                    'Сначала отмените общий доклад с другими выступающими вашей группы.')
                conn.execute('''INSERT INTO users
                    (user_id, first_name, last_name, group_name, registered_at, username)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name,
                    last_name=excluded.last_name, group_name=excluded.group_name, username=excluded.username''',
                    (user_id, first_name, last_name, group_name, timestamp(), username))
                conn.execute('UPDATE bookings SET booked_by=?, group_name=? WHERE user_id=?',
                             (f'{first_name} {last_name}', group_name, user_id))
                return self._user(conn, user_id)
        except sqlite3.IntegrityError as exc:
            raise BookingConflict('Не удалось перенести бронирования в новую группу.') from exc

    def get_all_bookings(self):
        with self.connection() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM bookings ORDER BY id')]

    @staticmethod
    def _topic(conn, topic_id):
        row = conn.execute('SELECT * FROM topics WHERE id=? AND deleted=0', (topic_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result['active'] = bool(result['active'])
        result['is_common'] = bool(result['is_common'])
        result['is_multi'] = bool(result['is_multi'])
        result.pop('deleted', None)
        return result

    def get_topics(self, *, include_inactive=False):
        condition = 'deleted=0' if include_inactive else 'deleted=0 AND active=1'
        with self.connection() as conn:
            rows = conn.execute(f'SELECT * FROM topics WHERE {condition} ORDER BY id').fetchall()
            result = []
            for row in rows:
                item = dict(row)
                item['active'] = bool(item['active'])
                item['is_common'] = bool(item['is_common'])
                item['is_multi'] = bool(item['is_multi'])
                item.pop('deleted', None)
                result.append(item)
            return result

    @staticmethod
    def _number_day(today=None):
        return (datetime.strptime(today, '%d.%m.%Y').date() if today else
                datetime.now(ZoneInfo(APP_TIMEZONE)).date())

    @classmethod
    def _number_deadline_is_past(cls, deadline, today=None):
        return bool(deadline and datetime.strptime(deadline, '%d.%m.%Y').date() < cls._number_day(today))

    @staticmethod
    def _topic_deadline(conn, topic_id):
        row = conn.execute("SELECT deadline FROM deadlines WHERE kind='topics' AND item_id=?",
                           (topic_id,)).fetchone()
        return row['deadline'] if row else next((item.get('deadline') for item in
            load_catalog()['topics'] if item['id'] == topic_id), None)

    @classmethod
    def _used_topic_numbers(cls, conn, subject, exclude_topic_id=None, today=None):
        return {row['display_number'] for row in conn.execute(
            '''SELECT id, display_number FROM topics WHERE subject=? AND active=1
               AND deleted=0 AND id<>COALESCE(?, -1) AND display_number>0''',
            (subject, exclude_topic_id))
            if not cls._number_deadline_is_past(cls._topic_deadline(conn, row['id']), today)}

    @classmethod
    def _next_topic_number(cls, conn, subject, exclude_topic_id=None, today=None):
        used = cls._used_topic_numbers(conn, subject, exclude_topic_id, today)
        number = 1
        while number in used:
            number += 1
        return number

    @classmethod
    def _topic_number(cls, conn, subject, display_number=None, exclude_topic_id=None,
                      *, today=None, archived=False):
        if display_number in (None, 0):
            return cls._next_topic_number(conn, subject, exclude_topic_id, today)
        if type(display_number) is not int or not 1 <= display_number <= 9999:
            raise ValueError('Номер темы должен быть целым числом от 1 до 9999.')
        if not archived and display_number in cls._used_topic_numbers(conn, subject, exclude_topic_id, today):
            raise ValueError('У этого предмета уже есть тема с таким номером.')
        return display_number

    def create_topic(self, title, subject, is_common, is_multi, group_name, url='',
                     display_number=None, *, deadline=None, today=None):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                now = timestamp()
                display_number = self._topic_number(conn, subject, display_number, today=today,
                                                   archived=self._number_deadline_is_past(deadline, today))
                cursor = conn.execute('''INSERT INTO topics
                    (title, subject, display_number, is_common, is_multi, group_name, url,
                     active, deleted, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)''',
                                      (title, subject, display_number, int(is_common),
                                       int(is_multi), group_name, url, now, now))
                topic = self._topic(conn, cursor.lastrowid)
                if deadline:
                    self._write_deadline(conn, 'topics', topic['id'], deadline)
                scope = 'Общий доклад' if is_common else f'Группа: {group_name}'
                deliver_after = time.time() + TOPIC_NOTIFICATION_BATCH_DELAY
                recipients = None if is_common else {row['user_id'] for row in conn.execute(
                    'SELECT user_id FROM users WHERE group_name=?', (group_name,))}
                # Debounce a burst of additions: the timer restarts for the whole pending batch.
                conn.execute('''UPDATE notification_jobs SET next_attempt=?
                    WHERE sent_at IS NULL AND
                    (event_key LIKE 'topic-added:%' OR event_key LIKE 'topic-changed:%')''',
                             (deliver_after,))
                link = f'\nМатериалы: {url}' if url else ''
                self._enqueue(conn, 'topics',
                              f'{title}\nПредмет: {subject}\n{scope}{link}',
                              event_key=f'topic-added:{topic["id"]}',
                              recipients=recipients,
                              next_attempt=deliver_after)
                return topic
        except sqlite3.IntegrityError as exc:
            raise ValueError('Тема с таким названием уже существует.') from exc

    @staticmethod
    def _draft(row):
        item = dict(row)
        item['is_common'] = bool(item['is_common'])
        item['is_multi'] = bool(item['is_multi'])
        return item

    def get_topic_drafts(self, admin_id):
        with self.connection() as conn:
            return [self._draft(row) for row in conn.execute(
                'SELECT * FROM topic_drafts WHERE admin_id=? ORDER BY id', (admin_id,))]

    def add_topic_drafts(self, admin_id, drafts):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                existing = {row['title'].casefold() for row in conn.execute('SELECT title FROM topics')}
                existing.update(row['title'].casefold() for row in conn.execute(
                    'SELECT title FROM topic_drafts WHERE admin_id=?', (admin_id,)))
                incoming = [item['title'].casefold() for item in drafts]
                if len(incoming) != len(set(incoming)) or any(title in existing for title in incoming):
                    raise ValueError('В списке есть повтор или тема, которая уже существует.')
                now = timestamp()
                conn.executemany('''INSERT INTO topic_drafts
                    (admin_id, title, subject, display_number, deadline, is_common, is_multi,
                     group_name, url, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''', [
                    (admin_id, item['title'], item['subject'], item.get('display_number', 0),
                     item.get('deadline', ''),
                     int(item['is_common']), int(item['is_multi']), item['group_name'],
                     item.get('url', ''), now, now)
                    for item in drafts
                ])
                return [self._draft(row) for row in conn.execute(
                    'SELECT * FROM topic_drafts WHERE admin_id=? ORDER BY id', (admin_id,))]
        except sqlite3.IntegrityError as exc:
            raise ValueError('В списке есть повтор или тема, которая уже существует.') from exc

    def delete_topic_draft(self, admin_id, draft_id):
        with self.connection() as conn:
            cursor = conn.execute('DELETE FROM topic_drafts WHERE id=? AND admin_id=?',
                                  (draft_id, admin_id))
            if not cursor.rowcount:
                raise ValueError('Тема в черновике не найдена.')

    def clear_topic_drafts(self, admin_id):
        with self.connection() as conn:
            return conn.execute('DELETE FROM topic_drafts WHERE admin_id=?', (admin_id,)).rowcount

    def publish_topic_drafts(self, admin_id, *, today=None):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                drafts = list(conn.execute(
                    'SELECT * FROM topic_drafts WHERE admin_id=? ORDER BY id', (admin_id,)))
                if not drafts:
                    raise ValueError('Черновик пуст.')
                now = timestamp()
                deliver_after = time.time() + TOPIC_NOTIFICATION_BATCH_DELAY
                conn.execute('''UPDATE notification_jobs SET next_attempt=?
                    WHERE sent_at IS NULL AND
                    (event_key LIKE 'topic-added:%' OR event_key LIKE 'topic-changed:%')''',
                             (deliver_after,))
                topics = []
                for draft in drafts:
                    display_number = self._topic_number(
                        conn, draft['subject'], draft['display_number'] or None, today=today,
                        archived=self._number_deadline_is_past(draft['deadline'], today))
                    cursor = conn.execute('''INSERT INTO topics
                        (title, subject, display_number, is_common, is_multi, group_name, url,
                         active, deleted, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)''',
                        (draft['title'], draft['subject'], display_number, draft['is_common'],
                         draft['is_multi'], draft['group_name'], draft['url'], now, now))
                    topic = self._topic(conn, cursor.lastrowid)
                    if draft['deadline']:
                        conn.execute('''INSERT INTO deadlines (kind, item_id, deadline)
                            VALUES ('topics', ?, ?)''', (topic['id'], draft['deadline']))
                    scope = 'Общий доклад' if topic['is_common'] else f"Группа: {topic['group_name']}"
                    link = f"\nМатериалы: {topic['url']}" if topic['url'] else ''
                    recipients = None if topic['is_common'] else {
                        row['user_id'] for row in conn.execute(
                            'SELECT user_id FROM users WHERE group_name=?', (topic['group_name'],))}
                    self._enqueue(conn, 'topics',
                                  f"{topic['title']}\nПредмет: {topic['subject']}\n{scope}{link}",
                                  event_key=f"topic-added:{topic['id']}", recipients=recipients,
                                  next_attempt=deliver_after)
                    topics.append(topic)
                conn.execute('DELETE FROM topic_drafts WHERE admin_id=?', (admin_id,))
                return topics
        except sqlite3.IntegrityError as exc:
            raise ValueError('Одна из тем уже существует. Обновите черновик.') from exc

    def log_audit(self, actor_id, action, entity_type, entity_id, summary):
        with self.connection() as conn:
            conn.execute('''INSERT INTO audit_log
                (actor_id, action, entity_type, entity_id, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?)''',
                         (actor_id, action, entity_type, entity_id, summary, timestamp()))
            conn.execute('''DELETE FROM audit_log WHERE id NOT IN
                (SELECT id FROM audit_log ORDER BY id DESC LIMIT 300)''')

    def get_audit_log(self, limit=100):
        limit = max(1, min(int(limit), 300))
        with self.connection() as conn:
            return [dict(row) for row in conn.execute('''SELECT a.*,
                    COALESCE(NULLIF(TRIM(u.first_name || ' ' || u.last_name), ''),
                             'Администратор ' || a.actor_id) AS actor_name
                FROM audit_log a LEFT JOIN users u ON u.user_id=a.actor_id
                ORDER BY a.id DESC LIMIT ?''', (limit,))]

    def update_topic(self, topic_id, title, subject, is_common, is_multi, group_name, url='',
                     display_number=None, *, deadline=None, today=None):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                topic = self._topic(conn, topic_id)
                if not topic:
                    raise ValueError('Тема не найдена.')
                if display_number is None and subject == topic['subject']:
                    display_number = topic['display_number']
                elif display_number is None:
                    same_number = topic['display_number'] in self._used_topic_numbers(conn, subject, topic_id, today)
                    display_number = (None if same_number else topic['display_number'])
                current_deadline = self._topic_deadline(conn, topic_id)
                proposed_deadline = deadline if deadline is not None else current_deadline
                display_number = self._topic_number(
                    conn, subject, display_number, exclude_topic_id=topic_id, today=today,
                    archived=not topic['active'] or self._number_deadline_is_past(proposed_deadline, today))
                if (topic['title'] == title and topic['subject'] == subject and
                        topic['display_number'] == display_number and
                        topic['is_common'] == is_common and topic['is_multi'] == is_multi and
                        topic['group_name'] == group_name and topic['url'] == url and
                        proposed_deadline == current_deadline):
                    return topic
                bookings = conn.execute('SELECT * FROM bookings WHERE topic=?',
                                        (topic['title'],)).fetchall()
                if is_common and len(bookings) > 1:
                    booking_groups = {row['group_name'] for row in bookings}
                    if not is_multi or len(booking_groups) > 1:
                        raise TopicInUse('Новые параметры несовместимы с существующими бронями.')
                if not is_common and any(row['group_name'] != group_name for row in bookings):
                    raise TopicInUse('Сначала снимите брони студентов из другой группы.')
                if not is_multi and len(bookings) > 1:
                    raise TopicInUse('Сначала оставьте только одного выступающего.')
                conn.execute('''UPDATE topics SET title=?, subject=?, display_number=?,
                    is_common=?, is_multi=?, group_name=?, url=?, updated_at=? WHERE id=?''',
                             (title, subject, display_number, int(is_common), int(is_multi),
                              group_name, url, timestamp(), topic_id))
                if deadline is not None and deadline != current_deadline:
                    self._write_deadline(conn, 'topics', topic_id, deadline)
                if topic['title'] != title:
                    conn.execute('UPDATE bookings SET topic=? WHERE topic=?', (title, topic['title']))
                return self._topic(conn, topic_id)
        except sqlite3.IntegrityError as exc:
            raise ValueError('Тема с таким названием уже существует.') from exc

    def enqueue_topic_change(self, topic_id, actor_id=None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            topic = self._topic(conn, topic_id)
            if not topic:
                raise ValueError('Тема не найдена.')
            deliver_after = time.time() + TOPIC_NOTIFICATION_BATCH_DELAY
            conn.execute('''UPDATE notification_jobs SET next_attempt=?
                WHERE sent_at IS NULL AND
                (event_key LIKE 'topic-added:%' OR event_key LIKE 'topic-changed:%')''',
                         (deliver_after,))
            recipients = None if topic['is_common'] else {row['user_id'] for row in conn.execute(
                'SELECT user_id FROM users WHERE group_name=?', (topic['group_name'],))}
            self._enqueue(conn, 'topics', '', event_key=f'topic-changed:{topic_id}:{uuid.uuid4()}',
                          actor_id=actor_id, recipients=recipients, next_attempt=deliver_after)

    def set_topic_active(self, topic_id, active, *, today=None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            topic = self._topic(conn, topic_id)
            if not topic:
                raise ValueError('Тема не найдена.')
            if active:
                self._topic_number(conn, topic['subject'], topic['display_number'], topic_id, today=today,
                    archived=self._number_deadline_is_past(self._topic_deadline(conn, topic_id), today))
            conn.execute('UPDATE topics SET active=?, updated_at=? WHERE id=?',
                         (int(active), timestamp(), topic_id))
            return self._topic(conn, topic_id)

    def delete_topic(self, topic_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            topic = self._topic(conn, topic_id)
            if not topic:
                raise ValueError('Тема не найдена.')
            if conn.execute('SELECT 1 FROM bookings WHERE topic=?', (topic['title'],)).fetchone():
                raise TopicInUse('Нельзя удалить тему с бронированиями. Сначала отмените брони или перенесите тему в архив.')
            conn.execute('UPDATE topics SET active=0, deleted=1, updated_at=? WHERE id=?',
                         (timestamp(), topic_id))
            conn.execute("DELETE FROM deadlines WHERE kind='topics' AND item_id=?", (topic_id,))
            conn.execute('''UPDATE notification_jobs SET sent_at=?
                WHERE sent_at IS NULL AND event_key=?''',
                         (time.time(), f'topic-added:{topic_id}'))
            return True

    def delete_archived_topic(self, topic_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            topic = self._topic(conn, topic_id)
            if not topic:
                raise ValueError('Тема не найдена.')
            booking_count = conn.execute(
                'SELECT COUNT(*) AS total FROM bookings WHERE topic=?', (topic['title'],)).fetchone()['total']
            conn.execute('DELETE FROM bookings WHERE topic=?', (topic['title'],))
            conn.execute('DELETE FROM presentation_queue WHERE topic_id=?', (topic_id,))
            conn.execute('UPDATE topics SET active=0, deleted=1, updated_at=? WHERE id=?',
                         (timestamp(), topic_id))
            conn.execute("DELETE FROM deadlines WHERE kind='topics' AND item_id=?", (topic_id,))
            conn.execute('''UPDATE notification_jobs SET sent_at=?
                WHERE sent_at IS NULL AND (event_key=? OR event_key LIKE ?)''',
                         (time.time(), f'topic-added:{topic_id}', f'deadline:topics:{topic_id}:%'))
            return booking_count

    @staticmethod
    def _lesson_row(row):
        if not row:
            return None
        return {
            'id': row['id'], 'date': row['lesson_date'], 'day': row['day_name'],
            'time': row['lesson_time'], 'type': row['lesson_type'], 'subject': row['subject'],
            'teacher': row['teacher'], 'room': row['room'], 'group': row['group_name'],
            'topicRequired': bool(row['topic_required']),
            'speakerQueue': None if row['speaker_queue'] is None else bool(row['speaker_queue']),
            'url': row['meeting_url'], 'active': bool(row['active'])
        }

    @staticmethod
    def _lesson(conn, lesson_id):
        row = conn.execute('SELECT * FROM lessons WHERE id=? AND deleted=0', (lesson_id,)).fetchone()
        return Database._lesson_row(row)

    def get_lesson(self, lesson_id):
        with self.connection() as conn:
            return self._lesson(conn, lesson_id)

    def get_lessons(self, *, include_inactive=False):
        condition = 'deleted=0' if include_inactive else 'deleted=0 AND active=1'
        with self.connection() as conn:
            lessons = [self._lesson_row(row) for row in conn.execute(
                f'SELECT * FROM lessons WHERE {condition}')]
            return sorted(lessons, key=lambda item: (
                datetime.strptime(item['date'], '%d.%m.%Y'), item['time'], item['id']))

    def clear_material_urls(self, entries):
        """Detach uploaded files from records after archival without touching external links."""
        tables = {'assignments': 'assignments', 'topics': 'topics'}
        changed = 0
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            for kind, item_id, expected_url in entries:
                table = tables.get(kind)
                if table and type(item_id) is int and isinstance(expected_url, str):
                    changed += conn.execute(
                        f"UPDATE {table} SET url='' WHERE id=? AND url=?",
                        (item_id, expected_url)).rowcount
        return changed

    def material_urls(self):
        """Return references that keep uploaded files alive."""
        with self.connection() as conn:
            rows = conn.execute('''
                SELECT url FROM assignments WHERE url<>''
                UNION ALL SELECT url FROM topics WHERE deleted=0 AND url<>''
                UNION ALL SELECT url FROM topic_drafts WHERE url<>''
                UNION ALL SELECT url FROM announcements WHERE url<>''
                UNION ALL SELECT meeting_url AS url FROM lessons WHERE deleted=0 AND meeting_url<>''
            ''')
            return [row['url'] for row in rows]

    def create_lesson(self, lesson):
        with self.connection() as conn:
            now = timestamp()
            cursor = conn.execute('''INSERT INTO lessons
                (lesson_date, day_name, lesson_time, lesson_type, subject, teacher, room,
                 group_name, meeting_url, speaker_queue, topic_required, active, deleted, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 0, ?, ?)''',
                (lesson['date'], lesson['day'], lesson['time'], lesson['type'], lesson['subject'],
                 lesson['teacher'], lesson['room'], lesson['group'], lesson['url'], lesson.get('speakerQueue'),
                 lesson.get('topicRequired', True), now, now))
            return self._lesson(conn, cursor.lastrowid)

    def update_lesson(self, lesson_id, lesson):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not self._lesson(conn, lesson_id):
                raise ValueError('Занятие не найдено.')
            conn.execute('''UPDATE lessons SET lesson_date=?, day_name=?, lesson_time=?, lesson_type=?,
                subject=?, teacher=?, room=?, group_name=?, meeting_url=?,
                speaker_queue=COALESCE(?, speaker_queue), topic_required=COALESCE(?, topic_required),
                updated_at=? WHERE id=?''',
                (lesson['date'], lesson['day'], lesson['time'], lesson['type'], lesson['subject'],
                 lesson['teacher'], lesson['room'], lesson['group'], lesson['url'], lesson.get('speakerQueue'),
                 lesson.get('topicRequired'), timestamp(), lesson_id))
            return self._lesson(conn, lesson_id)

    def set_lesson_active(self, lesson_id, active):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            lesson = self._lesson(conn, lesson_id)
            if not lesson:
                raise ValueError('Занятие не найдено.')
            conn.execute('UPDATE lessons SET active=?, updated_at=? WHERE id=?',
                         (int(active), timestamp(), lesson_id))
            return self._lesson(conn, lesson_id)

    def delete_lesson(self, lesson_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            lesson = self._lesson(conn, lesson_id)
            if not lesson:
                raise ValueError('Занятие не найдено.')
            conn.execute('UPDATE lessons SET active=0, deleted=1, updated_at=? WHERE id=?',
                         (timestamp(), lesson_id))
            return True

    def get_student_presentations(self, lesson_ids):
        lesson_ids = sorted({value for value in lesson_ids if type(value) is int})
        if not lesson_ids:
            return []
        placeholders = ','.join('?' for _ in lesson_ids)
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(f'''SELECT p.id AS presentation_id,
                    p.lesson_id, p.user_id,
                    p.position, p.topic, u.first_name, u.last_name
                FROM student_presentations p JOIN users u ON u.user_id=p.user_id
                WHERE p.lesson_id IN ({placeholders})
                ORDER BY p.lesson_id, p.position''', lesson_ids)]

    @staticmethod
    def _check_queue_open(conn, lesson_id):
        # The admin may have closed the list since the request was validated.
        if not conn.execute('''SELECT 1 FROM lessons WHERE id=? AND active=1 AND deleted=0
                               AND COALESCE(speaker_queue, 1)=1''', (lesson_id,)).fetchone():
            raise BookingConflict('Запись на выступление закрыта.')

    def move_student_presentation(self, lesson_id, first_id, second_id,
                                  first_position, second_position, *, actor_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            self._check_queue_open(conn, lesson_id)
            first = conn.execute('''SELECT position FROM student_presentations
                WHERE lesson_id=? AND id=?''', (lesson_id, first_id)).fetchone()
            target = conn.execute('''SELECT id FROM student_presentations
                WHERE lesson_id=? AND position=?''', (lesson_id, second_position)).fetchone()
            actual_second_id = target['id'] if target else None
            if (not first or first['position'] != first_position or actual_second_id != second_id or
                    first_id == second_id or first_position == second_position):
                raise BookingConflict('Список изменился. Обновите его и выберите место снова.')
            now = timestamp()
            conn.execute('UPDATE student_presentations SET position=0 WHERE id=?', (first_id,))
            if second_id is not None:
                conn.execute('UPDATE student_presentations SET position=?, updated_at=? WHERE id=?',
                             (first_position, now, second_id))
            conn.execute('UPDATE student_presentations SET position=?, updated_at=? WHERE id=?',
                         (second_position, now, first_id))
            conn.execute('''INSERT INTO audit_log
                (actor_id, action, entity_type, entity_id, summary, created_at)
                VALUES (?, ?, 'student_presentation', ?, ?, ?)''',
                         (actor_id, 'swap' if second_id else 'move', lesson_id,
                          f'Изменён порядок выступлений: места {first_position} и {second_position}.', now))
            conn.execute('''DELETE FROM audit_log WHERE id NOT IN
                (SELECT id FROM audit_log ORDER BY id DESC LIMIT 300)''')

    def save_student_presentation(self, lesson_id, user_id, position, topic, topic_key,
                                  *, confirm_occupied=False, expected_occupant_id=None):
        now = timestamp()
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                self._check_queue_open(conn, lesson_id)
                if not topic:
                    if conn.execute('SELECT topic_required FROM lessons WHERE id=?', (lesson_id,)).fetchone()[0]:
                        raise BookingConflict('Укажите тему выступления.')
                    # The unique index covers all entries. A control character cannot occur in a validated title.
                    topic_key = f'\x1f{user_id}'
                duplicate = conn.execute('''SELECT user_id FROM student_presentations
                    WHERE lesson_id=? AND topic_key=? AND user_id<>?''',
                                         (lesson_id, topic_key, user_id)).fetchone()
                if duplicate:
                    raise TopicInUse('Эта тема уже выбрана. Укажите другую.')
                current = conn.execute('''SELECT id, position FROM student_presentations
                    WHERE lesson_id=? AND user_id=?''', (lesson_id, user_id)).fetchone()
                occupied = conn.execute('''SELECT id, user_id FROM student_presentations
                    WHERE lesson_id=? AND position=?''', (lesson_id, position)).fetchone()
                occupied_by_other = occupied and occupied['user_id'] != user_id
                if occupied_by_other and not confirm_occupied:
                    raise BookingConflict('Место уже занято. Подтвердите перестановку.')
                if expected_occupant_id is not None and (
                        not occupied or occupied['id'] != expected_occupant_id):
                    raise BookingConflict('Список изменился. Обновите его и выберите место снова.')
                if occupied_by_other and expected_occupant_id is None:
                    raise BookingConflict('Список изменился. Обновите его и подтвердите перестановку.')
                if current and occupied and occupied['user_id'] != user_id:
                    conn.execute('UPDATE student_presentations SET position=0 WHERE id=?',
                                 (current['id'],))
                    conn.execute('''UPDATE student_presentations SET position=?
                        WHERE lesson_id=? AND user_id=?''',
                                 (current['position'], lesson_id, occupied['user_id']))
                    conn.execute('''UPDATE student_presentations
                        SET position=?, topic=?, topic_key=?, updated_at=? WHERE id=?''',
                                 (position, topic, topic_key, now, current['id']))
                elif current:
                    conn.execute('''UPDATE student_presentations
                        SET position=?, topic=?, topic_key=?, updated_at=? WHERE id=?''',
                                 (position, topic, topic_key, now, current['id']))
                else:
                    if occupied:
                        existing = list(conn.execute('''SELECT id, position FROM student_presentations
                            WHERE lesson_id=? ORDER BY position, id''', (lesson_id,)))
                        cursor = conn.execute('''INSERT INTO student_presentations
                            (lesson_id, user_id, position, topic, topic_key, created_at, updated_at)
                            VALUES (?, ?, 0, ?, ?, ?, ?)''',
                                               (lesson_id, user_id, topic, topic_key, now, now))
                        new_id = cursor.lastrowid
                        for row in existing:
                            conn.execute('UPDATE student_presentations SET position=? WHERE id=?',
                                         (-row['position'], row['id']))
                        for row in existing:
                            new_position = row['position'] + (row['position'] >= position)
                            conn.execute('UPDATE student_presentations SET position=? WHERE id=?',
                                         (new_position, row['id']))
                        conn.execute('UPDATE student_presentations SET position=? WHERE id=?',
                                     (position, new_id))
                    else:
                        conn.execute('''INSERT INTO student_presentations
                            (lesson_id, user_id, position, topic, topic_key, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?)''',
                                     (lesson_id, user_id, position, topic, topic_key, now, now))
        except sqlite3.IntegrityError as exc:
            with self.connection() as conn:
                duplicate = conn.execute('''SELECT 1 FROM student_presentations
                    WHERE lesson_id=? AND topic_key=? AND user_id<>?''',
                                         (lesson_id, topic_key, user_id)).fetchone()
            if duplicate:
                raise TopicInUse('Эта тема уже выбрана. Укажите другую.') from exc
            raise BookingConflict('Не удалось сохранить место. Обновите список и попробуйте ещё раз.') from exc

    @staticmethod
    def _assignment(conn, assignment_id):
        row = conn.execute('SELECT * FROM assignments WHERE id=?', (assignment_id,)).fetchone()
        return dict(row) if row else None

    def get_assignment(self, assignment_id):
        with self.connection() as conn:
            return self._assignment(conn, assignment_id)

    def get_assignments(self):
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(
                "SELECT * FROM assignments ORDER BY substr(deadline, 7, 4), substr(deadline, 4, 2), "
                "substr(deadline, 1, 2), id")]

    def get_assignment_options(self):
        with self.connection() as conn:
            return [dict(row) for row in conn.execute('''
                SELECT o.assignment_id, o.option_number, o.title, o.details, o.claimed_by,
                    CASE WHEN u.user_id IS NULL THEN ''
                         ELSE u.first_name || ' ' || u.last_name END AS student_name,
                    COALESCE(u.group_name, '') AS group_name
                FROM assignment_options o
                LEFT JOIN users u ON u.user_id=o.claimed_by
                ORDER BY o.assignment_id, o.option_number''')]

    def attach_ses_options(self, assignment_id):
        return self._attach_assignment_options(
            assignment_id, SES_SUBJECT, [(n, title, '') for n, title in SES_OPTIONS])

    def attach_essay_options(self, assignment_id):
        return self._attach_assignment_options(assignment_id, ESSAY_SUBJECT, ESSAY_OPTIONS)

    def _attach_assignment_options(self, assignment_id, subject, options):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            assignment = self._assignment(conn, assignment_id)
            if not assignment:
                raise ValueError('Домашнее задание не найдено.')
            if assignment['subject'] != subject:
                raise ValueError('Этот список тем предназначен для другого предмета.')
            if conn.execute('SELECT 1 FROM assignment_options WHERE assignment_id=? LIMIT 1',
                            (assignment_id,)).fetchone():
                return False
            conn.executemany('''INSERT INTO assignment_options
                (assignment_id, option_number, title, details) VALUES (?, ?, ?, ?)''',
                [(assignment_id, number, title, details) for number, title, details in options])
            return True

    def choose_assignment_option(self, assignment_id, option_number, user_id, *, today=None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not self._user(conn, user_id):
                raise ValueError('Сначала зарегистрируйтесь.')
            assignment = self._assignment(conn, assignment_id)
            if not assignment:
                raise BookingConflict('Домашнее задание уже удалено.')
            if today and (datetime.strptime(assignment['deadline'], '%d.%m.%Y').date() <
                          datetime.strptime(today, '%d.%m.%Y').date()):
                raise BookingConflict('Срок выбора варианта прошёл.')
            row = conn.execute('''SELECT claimed_by FROM assignment_options
                WHERE assignment_id=? AND option_number=?''',
                (assignment_id, option_number)).fetchone()
            if not row:
                raise ValueError('Вариант не найден.')
            if row['claimed_by'] == user_id:
                return False
            if row['claimed_by'] is not None:
                raise BookingConflict('Этот вариант уже занят. Выберите другой.')
            conn.execute('''UPDATE assignment_options SET claimed_by=NULL, claimed_at=NULL
                WHERE assignment_id=? AND claimed_by=?''', (assignment_id, user_id))
            conn.execute('''UPDATE assignment_options SET claimed_by=?, claimed_at=?
                WHERE assignment_id=? AND option_number=?''',
                (user_id, timestamp(), assignment_id, option_number))
            return True

    def release_assignment_option(self, assignment_id, option_number, user_id, *, admin=False,
                                  expected_user_id=None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('''SELECT claimed_by FROM assignment_options
                WHERE assignment_id=? AND option_number=?''',
                (assignment_id, option_number)).fetchone()
            if not row or row['claimed_by'] is None:
                return False
            if admin and expected_user_id is not None and row['claimed_by'] != expected_user_id:
                raise BookingConflict('Список изменился. Обновите страницу и повторите.')
            if not admin and row['claimed_by'] != user_id:
                raise BookingConflict('Вы можете освободить только свой вариант.')
            conn.execute('''UPDATE assignment_options SET claimed_by=NULL, claimed_at=NULL
                WHERE assignment_id=? AND option_number=?''',
                (assignment_id, option_number))
            return True

    def create_assignment(self, subject, description, deadline, url=''):
        with self.connection() as conn:
            now = timestamp()
            cursor = conn.execute('''INSERT INTO assignments
                (subject, description, deadline, url, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?)''', (subject, description, deadline, url, now, now))
            assignment = self._assignment(conn, cursor.lastrowid)
            link = f'\n🔗 Материалы: {url}' if url else ''
            self._enqueue(conn, 'assignments',
                          f'📝 Добавлено домашнее задание\n{subject}\n{description}\n'
                          f'📅 Срок: {deadline}{link}', event_key=f'assignment-added:{assignment["id"]}')
            return assignment

    def update_assignment(self, assignment_id, subject, description, deadline, url=''):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            assignment = self._assignment(conn, assignment_id)
            if not assignment:
                raise ValueError('Домашнее задание не найдено.')
            if subject != assignment['subject'] and conn.execute('''SELECT 1 FROM assignment_options
                    WHERE assignment_id=? LIMIT 1''', (assignment_id,)).fetchone():
                raise ValueError('Предмет задания с выбранными темами менять нельзя.')
            if (assignment['subject'], assignment['description'], assignment['deadline'],
                    assignment['url']) == (subject, description, deadline, url):
                return assignment
            conn.execute('''UPDATE assignments SET subject=?, description=?, deadline=?, url=?,
                updated_at=? WHERE id=?''',
                         (subject, description, deadline, url, timestamp(), assignment_id))
            link = f'\nМатериалы: {url}' if url else ''
            conn.execute('''UPDATE notification_jobs SET message=?
                WHERE event_key=? AND sent_at IS NULL''',
                         (f'Добавлено домашнее задание\n{subject}\n{description}\nСрок: {deadline}{link}',
                          f'assignment-added:{assignment_id}'))
            if assignment['deadline'] != deadline:
                conn.execute('''UPDATE notification_jobs SET sent_at=?
                    WHERE sent_at IS NULL AND event_key LIKE ?''',
                             (time.time(), f'deadline:assignments:{assignment_id}:%'))
            return self._assignment(conn, assignment_id)

    def delete_assignment(self, assignment_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            assignment = self._assignment(conn, assignment_id)
            if not assignment:
                raise ValueError('Домашнее задание не найдено.')
            conn.execute('DELETE FROM assignments WHERE id=?', (assignment_id,))
            conn.execute('''UPDATE notification_jobs SET sent_at=?
                WHERE sent_at IS NULL AND (event_key LIKE ? OR event_key=?)''',
                         (time.time(), f'deadline:assignments:{assignment_id}:%', f'assignment-added:{assignment_id}'))
            return True

    @staticmethod
    def _announcement(row):
        return dict(row) if row else None

    def get_announcements(self, limit=50):
        limit = max(1, min(int(limit), 200))
        with self.connection() as conn:
            return [dict(row) for row in conn.execute(
                'SELECT * FROM announcements ORDER BY id DESC LIMIT ?', (limit,))]

    def get_announcement(self, announcement_id):
        with self.connection() as conn:
            row = conn.execute('SELECT * FROM announcements WHERE id=?',
                               (announcement_id,)).fetchone()
            return self._announcement(row)

    def create_announcement(self, title, body, url='', *, actor_id=None):
        with self.connection() as conn:
            now = timestamp()
            cursor = conn.execute('''INSERT INTO announcements
                (title, body, url, created_at, updated_at) VALUES (?, ?, ?, ?, ?)''',
                                  (title, body, url, now, now))
            announcement = self._announcement(conn.execute(
                'SELECT * FROM announcements WHERE id=?', (cursor.lastrowid,)).fetchone())
            link = f'\n🔗 Подробнее: {url}' if url else ''
            self._enqueue(conn, 'announcements',
                          f'📣 {title}\n{body}{link}',
                          event_key=f'announcement:{announcement["id"]}', actor_id=actor_id)
            return announcement

    def update_announcement(self, announcement_id, title, body, url=''):
        with self.connection() as conn:
            if not conn.execute('SELECT 1 FROM announcements WHERE id=?',
                                (announcement_id,)).fetchone():
                raise ValueError('Объявление не найдено.')
            conn.execute('''UPDATE announcements SET title=?, body=?, url=?, updated_at=?
                WHERE id=?''', (title, body, url, timestamp(), announcement_id))
            link = f'\n🔗 Подробнее: {url}' if url else ''
            conn.execute('''UPDATE notification_jobs SET message=?
                WHERE event_key=? AND sent_at IS NULL''',
                         (f'📣 {title}\n{body}{link}', f'announcement:{announcement_id}'))
            return self._announcement(conn.execute(
                'SELECT * FROM announcements WHERE id=?', (announcement_id,)).fetchone())

    def delete_announcement(self, announcement_id):
        with self.connection() as conn:
            cursor = conn.execute('DELETE FROM announcements WHERE id=?', (announcement_id,))
            if not cursor.rowcount:
                raise ValueError('Объявление не найдено.')
            conn.execute('''UPDATE notification_jobs SET sent_at=?
                WHERE event_key=? AND sent_at IS NULL''',
                         (time.time(), f'announcement:{announcement_id}'))
            return True

    def get_presentation_positions(self, queue_date, subject):
        with self.connection() as conn:
            return [dict(row) for row in conn.execute('''SELECT topic_id, position, created_at
                FROM presentation_queue WHERE queue_date=? AND subject=? ORDER BY position''',
                                                        (queue_date, subject))]

    def set_presentation_position(self, queue_date, subject, topic_id, user_id,
                                  position, max_position):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                owns_topic = conn.execute('''SELECT 1 FROM bookings b JOIN topics t ON t.title=b.topic
                    WHERE b.user_id=? AND t.id=? AND t.deleted=0 AND t.subject=?''',
                                          (user_id, topic_id, subject)).fetchone()
                if not owns_topic:
                    raise ValueError('Вы не выступаете с этим докладом.')
                if type(position) is not int or position < 1 or position > max_position:
                    raise ValueError('Выберите свободное место в очереди.')
                current = conn.execute('''SELECT position FROM presentation_queue
                    WHERE queue_date=? AND subject=? AND topic_id=?''',
                                       (queue_date, subject, topic_id)).fetchone()
                if current and current['position'] == position:
                    return False
                occupied = conn.execute('''SELECT topic_id FROM presentation_queue
                    WHERE queue_date=? AND subject=? AND position=?''',
                                        (queue_date, subject, position)).fetchone()
                if occupied and occupied['topic_id'] != topic_id:
                    raise BookingConflict('Это место уже занято. Выберите другое.')
                conn.execute('''DELETE FROM presentation_queue
                    WHERE queue_date=? AND subject=? AND topic_id=?''',
                             (queue_date, subject, topic_id))
                conn.execute('''INSERT INTO presentation_queue
                    (queue_date, subject, topic_id, position, created_at)
                    VALUES (?, ?, ?, ?, ?)''',
                             (queue_date, subject, topic_id, position, timestamp()))
                return True
        except sqlite3.IntegrityError as exc:
            raise BookingConflict('Это место уже занято. Выберите другое.') from exc

    def leave_presentation_queue(self, queue_date, subject, topic_id, user_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            owns_topic = conn.execute('''SELECT 1 FROM bookings b JOIN topics t ON t.title=b.topic
                WHERE b.user_id=? AND t.id=? AND t.deleted=0 AND t.subject=?''',
                                      (user_id, topic_id, subject)).fetchone()
            if not owns_topic:
                raise ValueError('Вы не выступаете с этим докладом.')
            return bool(conn.execute('''DELETE FROM presentation_queue
                WHERE queue_date=? AND subject=? AND topic_id=?''',
                                     (queue_date, subject, topic_id)).rowcount)

    def clear_topic_presentation_positions(self, topic_id):
        with self.connection() as conn:
            return conn.execute('DELETE FROM presentation_queue WHERE topic_id=?',
                                (topic_id,)).rowcount

    def book(self, topic, user_id, *, today=None):
        try:
            with self.connection() as conn:
                conn.execute('BEGIN IMMEDIATE')
                user = self._user(conn, user_id)
                if not user:
                    raise ValueError('Сначала зарегистрируйтесь.')
                if 'id' in topic:
                    topic = self._topic(conn, topic['id'])
                else:
                    row = conn.execute('SELECT id FROM topics WHERE title=? AND deleted=0',
                                       (topic['title'],)).fetchone()
                    topic = self._topic(conn, row['id']) if row else None
                if not topic or not topic['active']:
                    raise BookingConflict('Эта тема уже удалена или находится в архиве.')
                if today:
                    row = conn.execute("SELECT deadline FROM deadlines WHERE kind='topics' AND item_id=?",
                                       (topic['id'],)).fetchone()
                    deadline = row['deadline'] if row else next((item.get('deadline') for item in
                               load_catalog()['topics'] if item['id'] == topic['id']), None)
                    if deadline and (datetime.strptime(deadline, '%d.%m.%Y').date() <
                                     datetime.strptime(today, '%d.%m.%Y').date()):
                        raise BookingConflict('Срок выбора темы прошёл.')
                if not topic['is_common'] and topic['group_name'] != user['group_name']:
                    raise ValueError('Эта тема предназначена для другой группы.')
                existing = conn.execute('SELECT * FROM bookings WHERE topic=? ORDER BY id',
                                        (topic['title'],)).fetchall()
                if any(row['user_id'] == user_id for row in existing):
                    return False
                if topic['is_common'] and existing:
                    if not topic['is_multi']:
                        raise BookingConflict('Эта общая тема уже занята.')
                    if any(row['group_name'] != user['group_name'] for row in existing):
                        raise BookingConflict('Эту общую тему уже выбрала другая группа.')
                if not topic['is_common'] and not topic['is_multi'] and existing:
                    raise BookingConflict('Эта тема уже занята в вашей группе.')
                name = f"{user['first_name']} {user['last_name']}"
                conn.execute('''INSERT INTO bookings (topic, booked_by, user_id, group_name, created_at)
                    VALUES (?, ?, ?, ?, ?)''',
                             (topic['title'], name, user_id, user['group_name'], timestamp()))
                return True
        except sqlite3.IntegrityError as exc:
            raise BookingConflict('Эта тема уже занята в вашей группе.') from exc

    def cancel(self, topic, user_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute('SELECT * FROM bookings WHERE topic=? AND user_id=?', (topic, user_id)).fetchall()
            conn.execute('DELETE FROM bookings WHERE topic=? AND user_id=?', (topic, user_id))
            if not conn.execute('SELECT 1 FROM bookings WHERE topic=?', (topic,)).fetchone():
                conn.execute('''DELETE FROM presentation_queue WHERE topic_id IN
                    (SELECT id FROM topics WHERE title=?)''', (topic,))
            return bool(rows)

    def cancel_booking_as_admin(self, booking_id):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM bookings WHERE id=?', (booking_id,)).fetchone()
            if not row:
                raise ValueError('Бронирование не найдено.')
            conn.execute('DELETE FROM bookings WHERE id=?', (booking_id,))
            if not conn.execute('SELECT 1 FROM bookings WHERE topic=?', (row['topic'],)).fetchone():
                conn.execute('''DELETE FROM presentation_queue WHERE topic_id IN
                    (SELECT id FROM topics WHERE title=?)''', (row['topic'],))
            return dict(row)

    @staticmethod
    def _settings(conn, user_id):
        result = dict(NOTIFICATION_DEFAULTS)
        result.update({r['kind']: bool(r['enabled']) for r in conn.execute(
            'SELECT kind, enabled FROM notification_settings WHERE user_id=?', (user_id,))
                       if r['kind'] in NOTIFICATION_DEFAULTS})
        user = Database._user(conn, user_id)
        if not user or user['group_name'] != ATTENDANCE_GROUP:
            result['attendance'] = False
        return result

    def get_attendance_settings(self):
        with self.connection() as conn:
            row = conn.execute('SELECT value FROM app_meta WHERE key=?', (ATTENDANCE_SETTINGS_KEY,)).fetchone()
        if not row:
            return default_attendance_settings()
        try:
            return validate_attendance_settings(json.loads(row['value']))
        except (ValueError, TypeError):
            return {**default_attendance_settings(), 'enabled': False}

    def save_attendance_settings(self, data):
        value = validate_attendance_settings(data)
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = conn.execute('SELECT value FROM app_meta WHERE key=?', (ATTENDANCE_SETTINGS_KEY,)).fetchone()
            try:
                previous = json.loads(current['value']) if current else None
            except (ValueError, TypeError):
                previous = None
            if previous == value:
                return value
            conn.execute('''INSERT INTO app_meta (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value''',
                         (ATTENDANCE_SETTINGS_KEY, json.dumps(value, ensure_ascii=False)))
            # Cancel unclaimed retries. Keep in-flight identities so an admin edit during
            # delivery cannot erase the daily key and send the same reminder twice.
            # Claimed jobs recheck the current settings immediately before sending.
            conn.execute("""DELETE FROM notification_jobs WHERE kind='attendance'
                AND sent_at IS NULL AND claimed_at IS NULL""")
        return value

    def wants_notification(self, user_id, kind):
        with self.connection() as conn:
            return bool(self._user(conn, user_id) and self._enabled(self._settings(conn, user_id), kind))

    def get_notification_settings(self, user_id):
        with self.connection() as conn:
            return self._settings(conn, user_id)

    def set_notification(self, user_id, kind, enabled):
        if not isinstance(kind, str) or kind not in NOTIFICATION_DEFAULTS or type(enabled) is not bool:
            raise ValueError('Некорректная настройка уведомлений.')
        with self.connection() as conn:
            conn.execute('''INSERT INTO notification_settings (user_id, kind, enabled) VALUES (?, ?, ?)
                ON CONFLICT(user_id, kind) DO UPDATE SET enabled=excluded.enabled''', (user_id, kind, int(enabled)))

    def snapshot(self, user_id):
        with self.connection() as conn:
            conn.execute('BEGIN')
            return (self._user(conn, user_id),
                    [dict(r) for r in conn.execute('SELECT * FROM bookings ORDER BY id')],
                    self._settings(conn, user_id))

    def get_deadlines(self):
        with self.connection() as conn:
            return [dict(r) for r in conn.execute('SELECT * FROM deadlines')]

    @staticmethod
    def _write_deadline(conn, kind, item_id, deadline):
        conn.execute('''INSERT INTO deadlines (kind, item_id, deadline) VALUES (?, ?, ?)
            ON CONFLICT(kind, item_id) DO UPDATE SET deadline=excluded.deadline''', (kind, item_id, deadline))
        conn.execute('''UPDATE notification_jobs SET sent_at=?
            WHERE sent_at IS NULL AND event_key LIKE ? AND event_key<>?''',
                     (time.time(), f'deadline:{kind}:{item_id}:%', f'deadline:{kind}:{item_id}:{deadline}'))

    def set_deadline(self, kind, item_id, deadline, *, today=None):
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if kind == 'topics':
                topic = self._topic(conn, item_id)
                if topic and topic['active']:
                    self._topic_number(conn, topic['subject'], topic['display_number'], item_id, today=today,
                                       archived=self._number_deadline_is_past(deadline, today))
            self._write_deadline(conn, kind, item_id, deadline)

    @staticmethod
    def _enabled(settings, kind):
        return settings.get(kind, False)

    def _enqueue(self, conn, kind, message, *, event_key=None, actor_id=None, recipients=None,
                 next_attempt=0):
        event_key = event_key or str(uuid.uuid4())
        for row in conn.execute('SELECT user_id FROM users').fetchall():
            user_id = row['user_id']
            if recipients is not None and user_id not in recipients:
                continue
            if user_id != actor_id and self._enabled(self._settings(conn, user_id), kind):
                conn.execute('''INSERT OR IGNORE INTO notification_jobs
                    (event_key, user_id, kind, message, next_attempt) VALUES (?, ?, ?, ?, ?)''',
                    (event_key, user_id, kind, message, next_attempt))

    def enqueue_notification(self, kind, message, event_key, recipients=None, *, next_attempt=0):
        with self.connection() as conn:
            self._enqueue(conn, kind, message, event_key=event_key, recipients=recipients,
                          next_attempt=next_attempt)

    def claim_notifications(self, limit=30, now=None, *, complete_topic_batches=False):
        now = time.time() if now is None else now
        with self.connection() as conn:
            conn.execute('BEGIN IMMEDIATE')
            rows = conn.execute('''SELECT * FROM notification_jobs WHERE sent_at IS NULL
                AND next_attempt<=? AND (claimed_at IS NULL OR claimed_at<?)
                ORDER BY rowid LIMIT ?''', (now, now - 300, limit)).fetchall()
            if complete_topic_batches:
                # A per-job limit can split one student's 20-topic publication over
                # two cycles when the same publication has many recipients.
                recipients = sorted({row['user_id'] for row in rows if row['kind'] == 'topics' and
                    row['event_key'].startswith(('topic-added:', 'topic-changed:'))})
                if recipients:
                    placeholders = ','.join('?' for _ in recipients)
                    extra = conn.execute(f'''SELECT * FROM notification_jobs WHERE sent_at IS NULL
                        AND kind='topics' AND user_id IN ({placeholders})
                        AND (event_key LIKE 'topic-added:%' OR event_key LIKE 'topic-changed:%')
                        AND next_attempt<=? AND (claimed_at IS NULL OR claimed_at<?)
                        ORDER BY rowid''', (*recipients, now, now - 300)).fetchall()
                    selected = {(row['event_key'], row['user_id']) for row in rows}
                    rows.extend(row for row in extra if (row['event_key'], row['user_id']) not in selected)
            ready = []
            for row in rows:
                identity = (row['event_key'], row['user_id'])
                if not self._user(conn, row['user_id']) or not self._enabled(self._settings(conn, row['user_id']), row['kind']):
                    conn.execute('UPDATE notification_jobs SET sent_at=? WHERE event_key=? AND user_id=?', (now, *identity))
                    continue
                conn.execute('UPDATE notification_jobs SET claimed_at=? WHERE event_key=? AND user_id=?', (now, *identity))
                ready.append(dict(row))
            return ready

    def finish_notification(self, job, *, success, now=None):
        now = time.time() if now is None else now
        with self.connection() as conn:
            conn.execute('''UPDATE notification_jobs SET sent_at=?, claimed_at=NULL,
                attempts=attempts+1, next_attempt=? WHERE event_key=? AND user_id=?''',
                (now if success else None, now + min(3600, 60 * 2 ** min(job['attempts'], 6)),
                 job['event_key'], job['user_id']))

    def defer_notification(self, job, next_attempt):
        with self.connection() as conn:
            conn.execute('''UPDATE notification_jobs SET claimed_at=NULL, next_attempt=?
                WHERE event_key=? AND user_id=? AND sent_at IS NULL''',
                         (next_attempt, job['event_key'], job['user_id']))


if __name__ == '__main__':
    Database().init()
    print('База данных готова к работе.')
