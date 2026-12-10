"""Validated actions used by Telegram handlers and HTTP routes."""
import re
import unicodedata
from datetime import datetime, timedelta
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from attendance import DATES as ATTENDANCE_DATES
from attendance import GROUP as ATTENDANCE_GROUP
from attendance import SUBJECT as ATTENDANCE_SUBJECT
from attendance import TEACHER as ATTENDANCE_TEACHER
from catalog import load_catalog
from database import BookingConflict, TopicInUse
from settings import ADMIN_IDS, APP_TIMEZONE
from topic_notifications import topic_notification_message

ALLOWED_GROUPS = ('МН-4-25-01', 'МН-4-25-02')
SESSION_TYPES = ('Консультация', 'Зачёт', 'Зачёт с оценкой', 'Экзамен', 'Защита курсового проекта')
ENGLISH_SUBJECT = 'Иностранный язык профессиональных коммуникаций'
# Keep the old report-slot implementation and its data available for a future return.
# Lesson-specific Zolotukhin lists use student_presentations and are independent.
LEGACY_REPORT_QUEUES_ENABLED = False
# One-off return requested for this lesson only; other dates keep topic-number order.
REPORT_QUEUE_EXCEPTIONS = frozenset({
    ('05.11.2026', 'Развитие компетенций руководителя проекта и проектных команд'),
})
STUDENT_PRESENTATION_SUBJECTS = frozenset({
    'Управление бизнес-процессами',
    'Методы реализации научно-исследовательских проектов',
})


def is_course_defense_queue(lesson):
    return (lesson.get('date') == '10.12.2026'
            and lesson.get('type') == 'Защита курсового проекта'
            and lesson.get('subject') == 'Управление программами и портфелями проектов')


class ActionError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def clean_text(value, label, minimum=2, maximum=80):
    if not isinstance(value, str):
        raise ActionError(f'Укажите {label}.')
    value = ' '.join(value.split())
    if not minimum <= len(value) <= maximum or any(unicodedata.category(c).startswith('C') for c in value):
        raise ActionError(f'{label}: допустимо от {minimum} до {maximum} символов.')
    if value.startswith('/'):
        raise ActionError(f'Введите {label}, а не команду.')
    return value


def clean_name(value, label):
    value = clean_text(value, label, 2, 50)
    separators = "-'’"
    if (not value[0].isalpha() or not value[-1].isalpha() or
            any(not (char.isalpha() or char in separators) for char in value) or
            any(left in separators and right in separators
                for left, right in zip(value, value[1:], strict=False))):
        raise ActionError(f'{label.capitalize()}: используйте только буквы, дефис или апостроф.')
    return value


def clean_description(value):
    if not isinstance(value, str):
        raise ActionError('Укажите описание задания.')
    value = value.replace('\r\n', '\n').replace('\r', '\n').strip()
    value = '\n'.join(line.strip() for line in value.split('\n'))
    if not 3 <= len(value) <= 2000 or any(
            unicodedata.category(char).startswith('C') and char != '\n' for char in value):
        raise ActionError('Описание задания: допустимо от 3 до 2000 символов.')
    return value


def clean_group(value):
    value = clean_text(value, 'группу', 3, 40)
    value = re.sub(r'\s*[-‐‑–—−]\s*', '-', value).upper()
    if re.search('[А-ЯЁ]', value):
        value = value.translate(str.maketrans('ABCEHKMOPTXY', 'АВСЕНКМОРТХУ'))
    if value not in ALLOWED_GROUPS:
        raise ActionError('Выберите группу МН-4-25-01 или МН-4-25-02.')
    return value


class Service:
    def __init__(self, db, admin_id=None, admin_ids=None):
        self.db = db
        if admin_ids is not None:
            self.admin_ids = frozenset(int(value) for value in admin_ids)
        elif admin_id is not None:
            self.admin_ids = frozenset({int(admin_id)})
        else:
            self.admin_ids = ADMIN_IDS
        if not self.admin_ids:
            raise ValueError('At least one administrator is required.')

    def is_admin(self, user_id):
        return user_id in self.admin_ids

    @staticmethod
    def _valid_deadline(value):
        if not isinstance(value, str) or not re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', value):
            raise ActionError('Укажите дату в формате ДД.ММ.ГГГГ.')
        try:
            datetime.strptime(value, '%d.%m.%Y')
        except ValueError as exc:
            raise ActionError('Такой календарной даты не существует.') from exc
        return value

    @staticmethod
    def _lesson_data(data):
        value = data.get('date')
        if not isinstance(value, str) or not re.fullmatch(r'\d{2}\.\d{2}\.\d{4}', value):
            raise ActionError('Укажите дату занятия в формате ДД.ММ.ГГГГ.')
        try:
            lesson_date = datetime.strptime(value, '%d.%m.%Y')
        except ValueError as exc:
            raise ActionError('Дата занятия не существует.') from exc
        raw_time = data.get('time')
        if not isinstance(raw_time, str):
            raise ActionError('Укажите время в формате 18.30–19.50.')
        lesson_type = clean_text(data.get('type'), 'тип занятия', 1, 40)
        if lesson_type.upper() in ('Л', 'ПЗ'):
            lesson_type = lesson_type.upper()
        if lesson_type not in ('Л', 'ПЗ', *SESSION_TYPES):
            raise ActionError('Выберите тип занятия.')
        parts = re.split(r'[-–—]', raw_time.strip())
        if len(parts) != 2 and not (len(parts) == 1 and lesson_type in SESSION_TYPES):
            raise ActionError('Укажите время в формате 18.30–19.50.')
        times = []
        for part in parts:
            match = re.fullmatch(r'([01]?[0-9]|2[0-3])[.:]([0-5][0-9])', part.strip())
            if not match:
                raise ActionError('Проверьте время начала и окончания занятия.')
            times.append(f'{int(match[1]):02d}.{match[2]}')
        if len(times) == 2 and times[0] >= times[1]:
            raise ActionError('Проверьте время начала и окончания занятия.')
        day_names = ('Пн.', 'Вт.', 'Ср.', 'Чт.', 'Пт.', 'Сб.', 'Вс.')
        if 'topicRequired' in data and type(data['topicRequired']) is not bool:
            raise ActionError('Проверьте настройку обязательности темы.')
        if 'speakerQueue' in data and type(data['speakerQueue']) is not bool:
            raise ActionError('Проверьте настройку очереди выступлений.')
        meeting_url = Service._optional_url(data.get('url', ''), 'пару')
        subject = clean_text(data.get('subject'), 'название дисциплины', 3, 200)
        separate = subject == ENGLISH_SUBJECT and lesson_type not in SESSION_TYPES
        if separate and not data.get('group'):
            raise ActionError('Выберите группу для занятия по английскому.')
        return {
            'date': value,
            'day': day_names[lesson_date.weekday()],
            'speakerQueue': data.get('speakerQueue'),
            **({'topicRequired': data['topicRequired']} if 'topicRequired' in data else {}),
            'time': '–'.join(times),
            'type': lesson_type,
            'subject': subject,
            'teacher': clean_text(data.get('teacher'), 'преподавателя', 2, 100),
            'room': clean_text(data.get('room'), 'аудиторию', 1, 100),
            # Only professional English has separate timetables for the two groups.
            'group': clean_group(data.get('group')) if separate else '',
            'url': meeting_url
        }

    @staticmethod
    def _optional_url(value, target='материалы'):
        if not isinstance(value, str):
            raise ActionError('Ссылка должна быть текстом.')
        value = value.strip()
        if value:
            parsed = urlsplit(value)
            local_http = parsed.scheme == 'http' and parsed.hostname in ('127.0.0.1', 'localhost')
            if (len(value) > 1000 or (parsed.scheme != 'https' and not local_http) or not parsed.hostname or
                    any(char.isspace() for char in value)):
                raise ActionError(f'Укажите полную HTTPS-ссылку на {target}.')
        return value

    @staticmethod
    def _deadline_is_past(value):
        if not value:
            return False
        try:
            deadline = datetime.strptime(value, '%d.%m.%Y').date()
        except (TypeError, ValueError):
            return False
        return deadline < datetime.now(ZoneInfo(APP_TIMEZONE)).date()

    def _topic_subject(self, value):
        subject = clean_text(value, 'название предмета', 2, 200)
        available = {item['subject'] for item in self.db.get_lessons()}
        if subject not in available:
            raise ActionError('Выберите предмет из расписания.')
        return subject

    @staticmethod
    def _topic_scope(data):
        is_common = data.get('isCommon', False)
        is_multi = data.get('isMulti', False)
        if type(is_common) is not bool or type(is_multi) is not bool:
            raise ActionError('Укажите тип доступности темы и количество выступающих.')
        group_name = '' if is_common else clean_group(data.get('group', ALLOWED_GROUPS[0]))
        return is_common, is_multi, group_name

    @staticmethod
    def _optional_topic_number(value):
        if value in (None, ''):
            return None
        if type(value) is not int or not 1 <= value <= 9999:
            raise ActionError('Номер темы должен быть целым числом от 1 до 9999.')
        return value

    def topics(self, *, include_inactive=False):
        deadlines = {(row['kind'], row['item_id']): row['deadline'] for row in self.db.get_deadlines()}
        default_deadlines = {item['id']: item.get('deadline') for item in load_catalog()['topics']}
        result = []
        for row in self.db.get_topics(include_inactive=include_inactive):
            deadline = deadlines.get(('topics', row['id']), default_deadlines.get(row['id']))
            archived = not row['active'] or self._deadline_is_past(deadline)
            result.append({'id': row['id'], 'number': row['display_number'],
                           'title': row['title'], 'subject': row['subject'],
                           'active': row['active'], 'archived': archived,
                           'isCommon': row['is_common'], 'isMulti': row['is_multi'],
                           'group': row['group_name'], 'deadline': deadline,
                           'url': row.get('url', '')})
        return result if include_inactive else [topic for topic in result if not topic['archived']]

    def assignments(self):
        return [{**row, 'archived': self._deadline_is_past(row.get('deadline'))}
                for row in self.db.get_assignments()]

    def announcements(self):
        return [{
            'id': row['id'], 'title': row['title'], 'body': row['body'],
            'url': row['url'], 'createdAt': row['created_at'], 'updatedAt': row['updated_at']
        } for row in self.db.get_announcements()]

    def visible_topics(self, user_id=None, *, include_inactive=False):
        topics = self.topics(include_inactive=include_inactive)
        if user_id is not None and self.is_admin(user_id):
            return topics
        user = self.db.get_user(user_id) if user_id is not None else None
        if not user:
            return [topic for topic in topics if topic['isCommon']]
        return [topic for topic in topics
                if topic['isCommon'] or topic['group'] == user['group_name']]

    def visible_lessons(self, user_id=None, *, include_inactive=False, personal=False):
        lessons = self.db.get_lessons(include_inactive=include_inactive)
        if not personal and user_id is not None and self.is_admin(user_id):
            return lessons
        user = self.db.get_user(user_id) if user_id is not None else None
        group_name = user['group_name'] if user else None
        return [lesson for lesson in lessons
                if lesson['type'] in SESSION_TYPES or lesson['subject'] != ENGLISH_SUBJECT or lesson['group'] == group_name]

    def find_topic(self, topic_id, *, include_inactive=False):
        for topic in self.topics(include_inactive=include_inactive):
            if type(topic_id) is int and topic['id'] == topic_id:
                return topic
        return None

    @staticmethod
    def _today_string():
        return datetime.now(ZoneInfo(APP_TIMEZONE)).strftime('%d.%m.%Y')

    def presentation_queues(self, user_id, queue_date=None, *, lessons=None,
                            topics=None, booking_rows=None):
        queue_date = queue_date or self._today_string()
        if queue_date != self._today_string():
            return []
        lessons = [item for item in (lessons if lessons is not None else self.visible_lessons(user_id))
                   if item['date'] == queue_date]
        subjects = sorted({item['subject'] for item in lessons
                           if self._report_queue_enabled(queue_date, item['subject'])})
        topics = [item for item in (topics if topics is not None else self.visible_topics(
            user_id, include_inactive=True))
                  if not item['archived'] and item.get('deadline') == queue_date
                  and item['subject'] in subjects]
        booking_rows = booking_rows if booking_rows is not None else self.db.get_all_bookings()
        result = []
        for subject in subjects:
            subject_lessons = [item for item in lessons if item['subject'] == subject]
            reports = []
            for topic in topics:
                if topic['subject'] != subject:
                    continue
                owners = [row for row in booking_rows if row['topic'] == topic['title']]
                if not owners:
                    continue
                reports.append({
                    'topicId': topic['id'], 'title': topic['title'],
                    'url': topic.get('url', ''),
                    'owners': [{'name': row['booked_by'], 'group': row['group_name']}
                               for row in owners],
                    'isMine': any(row['user_id'] == user_id for row in owners)
                })
            if not reports:
                continue
            positions = {row['topic_id']: row['position']
                         for row in self.db.get_presentation_positions(queue_date, subject)}
            for report in reports:
                report['position'] = positions.get(report['topicId'])
            result.append({
                'date': queue_date,
                'subject': subject,
                'times': [item['time'] for item in subject_lessons],
                'teacher': subject_lessons[0]['teacher'],
                'room': subject_lessons[0]['room'],
                'editable': datetime.now(ZoneInfo(APP_TIMEZONE)) < max(
                    self._student_presentation_end(item) for item in subject_lessons),
                'slotCount': len(reports),
                'reports': sorted(reports, key=lambda item: (
                    item['position'] is None, item['position'] or 0, item['topicId']))
            })
        return result

    @staticmethod
    def _report_queue_enabled(queue_date, subject):
        return LEGACY_REPORT_QUEUES_ENABLED or (
            isinstance(queue_date, str) and isinstance(subject, str) and
            (queue_date, subject) in REPORT_QUEUE_EXCEPTIONS)

    @staticmethod
    def _student_presentation_end(lesson):
        times = re.findall(r'\d{1,2}[.:]\d{2}', lesson.get('time', ''))
        if len(times) == 1 and lesson.get('type') in SESSION_TYPES:
            # No end time was published. Keep signup open through the event day.
            day = datetime.strptime(lesson['date'], '%d.%m.%Y')
            return day.replace(tzinfo=ZoneInfo(APP_TIMEZONE)) + timedelta(days=1)
        if len(times) < 2:
            raise ValueError('В расписании указано некорректное время пары.')
        lesson_day = datetime.strptime(lesson['date'], '%d.%m.%Y').date()
        end_hour, end_minute = map(int, re.split(r'[.:]', times[1]))
        return datetime(lesson_day.year, lesson_day.month, lesson_day.day,
                        end_hour, end_minute, tzinfo=ZoneInfo(APP_TIMEZONE))

    @staticmethod
    def _is_student_presentation_lesson(lesson):
        if lesson.get('speakerQueue') is not None:
            return lesson['speakerQueue']
        if is_course_defense_queue(lesson):
            return True
        return (lesson.get('type') not in SESSION_TYPES and lesson.get('subject') in STUDENT_PRESENTATION_SUBJECTS and
                'золотухин' in (lesson.get('teacher') or '').casefold())

    def student_presentations(self, user_id, *, lessons=None, now=None):
        now = now or datetime.now(ZoneInfo(APP_TIMEZONE))
        if now.tzinfo is None:
            now = now.replace(tzinfo=ZoneInfo(APP_TIMEZONE))
        else:
            now = now.astimezone(ZoneInfo(APP_TIMEZONE))
        today = now.date()
        visible_lessons = lessons if lessons is not None else self.visible_lessons(user_id)
        selected = []
        for lesson in visible_lessons:
            if not self._is_student_presentation_lesson(lesson):
                continue
            lesson_day = datetime.strptime(lesson['date'], '%d.%m.%Y').date()
            if today <= lesson_day <= today + timedelta(days=7):
                selected.append(lesson)
        rows = self.db.get_student_presentations([lesson['id'] for lesson in selected])
        by_lesson = {}
        for row in rows:
            by_lesson.setdefault(row['lesson_id'], []).append({
                'presentationId': row['presentation_id'],
                'position': row['position'],
                'topic': row['topic'],
                'name': f"{row['first_name']} {row['last_name']}".strip(),
                'isMine': row['user_id'] == user_id,
            })
        result = []
        for lesson in selected:
            entries = by_lesson.get(lesson['id'], [])
            result.append({
                'lessonId': lesson['id'],
                'date': lesson['date'],
                'time': lesson['time'],
                'subject': lesson['subject'],
                'teacher': lesson['teacher'],
                'room': lesson['room'],
                'entries': entries,
                'topicRequired': lesson.get('topicRequired', True),
                'slotCount': max(20, max((item['position'] for item in entries), default=0) + 1),
                'editable': now < self._student_presentation_end(lesson),
                'canSwap': self.is_admin(user_id),
            })
        return result

    def catalog(self, user_id=None, *, public=False):
        result = load_catalog()
        result['schedule'] = (self.visible_lessons(user_id) if public else self.db.get_lessons())
        result['topics'] = (self.visible_topics(user_id, include_inactive=True)
                            if public else self.topics())
        result['assignments'] = self.assignments()
        if public and (user_id is None or (not self.is_admin(user_id) and not self.db.get_user(user_id))):
            for key in ('schedule', 'topics', 'assignments'):
                result[key] = [dict(item, url='') for item in result[key]]
        result['timezone'] = APP_TIMEZONE
        return result

    @staticmethod
    def public_profile(user):
        if not user:
            return None
        return {**user, 'name': f"{user['first_name']} {user['last_name']}",
                'telegramId': user['user_id'], 'username': user.get('username') or ''}

    def state(self, user_id, *, catalog_data=None):
        user, rows, settings = self.db.snapshot(user_id)
        is_admin = self.is_admin(user_id)
        if not user and not is_admin:
            return dict(user=None, bookings=[], notifications=settings, participants=0, isAdmin=False,
                        assignmentOptions=[], announcements=[], studentPresentations=[], presentationQueues=[])
        all_topics = (catalog_data['topics'] if catalog_data is not None
                      else self.topics(include_inactive=True))
        if catalog_data is not None or is_admin:
            visible_topics = all_topics
        elif not user:
            visible_topics = [topic for topic in all_topics if topic['isCommon']]
        else:
            visible_topics = [topic for topic in all_topics
                              if topic['isCommon'] or topic['group'] == user['group_name']]
        topics = {t['title']: t for t in visible_topics}
        visible_titles = set(topics)
        visible_rows = rows if self.is_admin(user_id) else [row for row in rows if row['topic'] in visible_titles]
        bookings = [{'id': topics.get(r['topic'], {}).get('id'), 'title': r['topic'],
                      'subject': topics.get(r['topic'], {}).get('subject', ''), 'user': r['booked_by'],
                      'group': r['group_name'], 'isMine': r['user_id'] == user_id,
                      'archived': topics.get(r['topic'], {}).get('archived', False),
                      'url': topics.get(r['topic'], {}).get('url', ''),
                      'date': r['created_at']} for r in visible_rows]
        announcements = self.announcements()
        queue_lessons = catalog_data['schedule'] if catalog_data is not None else None
        result = {'user': self.public_profile(user), 'bookings': bookings,
                   'notifications': settings, 'participants': len({r['user_id'] for r in visible_rows}),
                   'isAdmin': is_admin,
                   'assignmentOptions': [{
                       'assignmentId': row['assignment_id'],
                       'number': row['option_number'], 'title': row['title'], 'details': row['details'],
                       'student': row['student_name'], 'group': row['group_name'],
                       'isMine': row['claimed_by'] == user_id and user is not None
                   } for row in self.db.get_assignment_options()],
                   'announcements': announcements,
                   'studentPresentations': self.student_presentations(
                       user_id, lessons=queue_lessons),
                   'presentationQueues': self.presentation_queues(
                       user_id, lessons=queue_lessons, topics=visible_topics, booking_rows=rows)}
        if result['isAdmin']:
            result['adminTopics'] = [{**topic, 'bookings': [
                {'bookingId': row['id'], 'user': row['booked_by'], 'group': row['group_name']}
                for row in rows if row['topic'] == topic['title']
            ]} for topic in all_topics]
            result['autoQueueSubjects'] = sorted(STUDENT_PRESENTATION_SUBJECTS)
            result['adminLessons'] = [
                dict(item, speakerQueue=self._is_student_presentation_lesson(item))
                for item in self.db.get_lessons(include_inactive=True)
            ]
            result['adminAssignments'] = (catalog_data['assignments'] if catalog_data is not None
                                          else self.assignments())
            result['adminAnnouncements'] = announcements
            result['adminStats'] = self.db.get_admin_stats()
            result['attendanceReminder'] = {**self.db.get_attendance_settings(),
                'availableDates': list(ATTENDANCE_DATES), 'group': ATTENDANCE_GROUP,
                'subject': ATTENDANCE_SUBJECT, 'teacher': ATTENDANCE_TEACHER}
            result['topicDrafts'] = [{
                'id': row['id'], 'title': row['title'], 'subject': row['subject'],
                'number': row['display_number'],
                'deadline': row['deadline'], 'isCommon': row['is_common'],
                'isMulti': row['is_multi'], 'group': row['group_name'], 'url': row['url']
            } for row in self.db.get_topic_drafts(user_id)]
            result['topicDraftNotification'] = topic_notification_message(result['topicDrafts'])
            result['auditLog'] = [{
                'id': row['id'], 'action': row['action'], 'entityType': row['entity_type'],
                'entityId': row['entity_id'], 'summary': row['summary'],
                'actor': row['actor_name'], 'createdAt': row['created_at']
            } for row in self.db.get_audit_log()]
        return result

    def record_visit(self, user_id):
        return self.db.record_visit(user_id)

    def perform(self, user_id, data, telegram_user=None):
        if not isinstance(data, dict):
            raise ActionError('Ожидается объект с действием.')
        action = data.get('action')
        if not isinstance(action, str):
            raise ActionError('Укажите действие.')
        current = self.db.get_user(user_id)
        try:
            if action == 'save_attendance_reminder':
                if not self.is_admin(user_id):
                    raise ActionError('Настраивать напоминания об отметках может только администратор.', 403)
                self.db.save_attendance_settings(data.get('settings'))
                self.db.log_audit(user_id, 'update', 'attendance_reminder', None,
                                  'Изменены напоминания об отметках в СДО для второй группы')
                return 'Напоминания об отметках сохранены.'
            if action in ('create_announcement', 'update_announcement', 'delete_announcement'):
                if not self.is_admin(user_id):
                    raise ActionError('Публиковать объявления может только администратор.', 403)
                if action == 'create_announcement':
                    title = clean_text(data.get('title'), 'заголовок объявления', 3, 120)
                    body = clean_text(data.get('body'), 'текст объявления', 3, 2000)
                    url = self._optional_url(data.get('url', ''))
                    item = self.db.create_announcement(title, body, url, actor_id=user_id)
                    self.db.log_audit(user_id, 'create', 'announcement', item['id'],
                                      f'Опубликовано объявление: {title}')
                    return 'Объявление опубликовано.'
                announcement_id = data.get('announcementId')
                existing = self.db.get_announcement(announcement_id) if type(announcement_id) is int else None
                if not existing:
                    raise ActionError('Объявление не найдено.')
                if action == 'update_announcement':
                    title = clean_text(data.get('title'), 'заголовок объявления', 3, 120)
                    body = clean_text(data.get('body'), 'текст объявления', 3, 2000)
                    url = self._optional_url(data.get('url', ''))
                    self.db.update_announcement(announcement_id, title, body, url)
                    self.db.log_audit(user_id, 'update', 'announcement', announcement_id,
                                      f'Изменено объявление: {title}')
                    return 'Объявление сохранено.'
                self.db.delete_announcement(announcement_id)
                self.db.log_audit(user_id, 'delete', 'announcement', announcement_id,
                                  f"Удалено объявление: {existing['title']}")
                return 'Объявление удалено.'
            if action == 'admin_swap_student_presentations':
                if not self.is_admin(user_id):
                    raise ActionError('Менять порядок выступающих может только администратор.', 403)
                lesson_id = data.get('lessonId')
                fields = ('firstId', 'firstPosition', 'secondPosition')
                if type(lesson_id) is not int or any(
                        type(data.get(field)) is not int or data[field] < 1 for field in fields):
                    raise ActionError('Выберите выступающего и новое место.')
                second_id = data.get('secondId')
                if second_id is not None and (type(second_id) is not int or second_id < 1):
                    raise ActionError('Обновите список и выберите место снова.', 409)
                if data['firstId'] == second_id or data['firstPosition'] == data['secondPosition']:
                    raise ActionError('Выберите другое место.')
                lesson = next((item for item in self.visible_lessons(user_id)
                               if item['id'] == lesson_id and
                               self._is_student_presentation_lesson(item)), None)
                if not lesson:
                    raise ActionError('Пара не найдена.')
                if datetime.now(ZoneInfo(APP_TIMEZONE)) >= self._student_presentation_end(lesson):
                    raise ActionError('Пара уже закончилась.', 409)
                entries = self.db.get_student_presentations([lesson_id])
                slot_count = max(20, max((item['position'] for item in entries), default=0) + 1)
                if data['secondPosition'] > slot_count:
                    raise ActionError('Выберите место из списка.')
                self.db.move_student_presentation(
                    lesson_id, data['firstId'], second_id,
                    data['firstPosition'], data['secondPosition'], actor_id=user_id)
                return 'Выступающие поменялись местами.' if second_id else 'Место выступающего изменено.'
            if action == 'save_student_presentation':
                if not current:
                    raise ActionError('Сначала заполните профиль.', 403)
                lesson_id, position = data.get('lessonId'), data.get('position')
                if type(lesson_id) is not int or type(position) is not int or position < 1:
                    raise ActionError('Выберите место в списке выступлений.')
                confirm_occupied = data.get('confirmOccupied', False)
                expected_occupant_id = data.get('expectedOccupantId')
                if type(confirm_occupied) is not bool:
                    raise ActionError('Не удалось проверить выбранное место.')
                if expected_occupant_id is not None and (
                        type(expected_occupant_id) is not int or expected_occupant_id < 1):
                    raise ActionError('Обновите список выступающих и выберите место снова.', 409)
                lesson = next((item for item in self.visible_lessons(user_id)
                               if item['id'] == lesson_id and
                               self._is_student_presentation_lesson(item)), None)
                if not lesson:
                    raise ActionError('Пара не найдена.')
                now = datetime.now(ZoneInfo(APP_TIMEZONE))
                if now >= self._student_presentation_end(lesson):
                    raise ActionError('Пара уже закончилась.', 409)
                raw_topic = data.get('topic', '')
                if isinstance(raw_topic, str) and not raw_topic.strip():
                    if lesson.get('topicRequired', True):
                        raise ActionError('Укажите тему выступления.')
                    topic = ''
                else:
                    topic = clean_text(raw_topic, 'тему выступления', 3, 200)
                entries = self.db.get_student_presentations([lesson_id])
                slot_count = max(20, max((item['position'] for item in entries), default=0) + 1)
                if position > slot_count:
                    raise ActionError('Выберите место из списка.')
                topic_key = unicodedata.normalize('NFKC', topic).casefold()
                self.db.save_student_presentation(
                    lesson_id, user_id, position, topic, topic_key,
                    confirm_occupied=confirm_occupied,
                    expected_occupant_id=expected_occupant_id)
                return 'Запись сохранена.'
            if action in ('choose_presentation_position', 'leave_presentation_queue'):
                if not self._report_queue_enabled(data.get('date'), data.get('subject')):
                    raise ActionError('Выбор очереди для докладов отключён. Порядок определяется номером темы.', 409)
                if not current:
                    raise ActionError('Сначала заполните профиль.', 403)
                queue_date = data.get('date')
                subject = clean_text(data.get('subject'), 'название предмета', 2, 200)
                topic_id = data.get('topicId')
                if queue_date != self._today_string() or type(topic_id) is not int:
                    raise ActionError('Эта очередь сейчас недоступна.', 409)
                queue = next((item for item in self.presentation_queues(user_id, queue_date)
                              if item['subject'] == subject), None)
                report = next((item for item in (queue or {}).get('reports', [])
                               if item['topicId'] == topic_id and item['isMine']), None)
                if not queue or not report:
                    raise ActionError('Вы не можете занять место в этой очереди.', 403)
                if not queue['editable']:
                    raise ActionError('Занятие уже закончилось. Очередь доступна только для просмотра.', 409)
                if action == 'leave_presentation_queue':
                    changed = self.db.leave_presentation_queue(
                        queue_date, subject, topic_id, user_id)
                    return 'Место освобождено.' if changed else 'Доклад ещё не стоит в очереди.'
                changed = self.db.set_presentation_position(
                    queue_date, subject, topic_id, user_id, data.get('position'), queue['slotCount'])
                return 'Место в очереди выбрано.' if changed else 'Этот доклад уже стоит на выбранном месте.'
            if action == 'admin_cancel_booking':
                if not self.is_admin(user_id):
                    raise ActionError('Снимать чужие брони может только администратор.', 403)
                booking_id = data.get('bookingId')
                if type(booking_id) is not int:
                    raise ActionError('Бронирование не найдено.')
                booking = self.db.cancel_booking_as_admin(booking_id)
                self.db.log_audit(user_id, 'cancel_booking', 'booking', booking_id,
                                  f"Снята бронь «{booking['topic']}» у {booking['booked_by']}")
                return 'Бронирование снято.'
            if action == 'admin_release_assignment_option':
                if not self.is_admin(user_id):
                    raise ActionError('Снять чужой выбор может только администратор.', 403)
                assignment_id, number = data.get('assignmentId'), data.get('number')
                if type(assignment_id) is not int or type(number) is not int:
                    raise ActionError('Вариант не найден.')
                option = next((row for row in self.db.get_assignment_options()
                               if row['assignment_id'] == assignment_id
                               and row['option_number'] == number), None)
                if not option or not option['claimed_by']:
                    raise ActionError('Вариант не занят.', 409)
                self.db.release_assignment_option(assignment_id, number, user_id, admin=True,
                                                  expected_user_id=option['claimed_by'])
                self.db.log_audit(user_id, 'release', 'assignment_option', assignment_id,
                                  f"Снят выбор № {number} у {option['student_name']}")
                return 'Вариант освобождён.'
            if action in ('create_assignment', 'update_assignment', 'delete_assignment',
                          'attach_ses_options', 'attach_essay_options'):
                if not self.is_admin(user_id):
                    raise ActionError('Управлять домашними заданиями может только администратор.', 403)
                if action == 'create_assignment':
                    subject = self._topic_subject(data.get('subject'))
                    description = clean_description(data.get('description'))
                    deadline = self._valid_deadline(data.get('deadline'))
                    url = self._optional_url(data.get('url', ''))
                    assignment = self.db.create_assignment(subject, description, deadline, url)
                    self.db.log_audit(user_id, 'create', 'assignment', assignment['id'],
                                      f'Добавлена домашка: {subject}')
                    return 'Домашнее задание добавлено.'
                assignment_id = data.get('assignmentId')
                if type(assignment_id) is not int or not self.db.get_assignment(assignment_id):
                    raise ActionError('Домашнее задание не найдено.')
                if action in ('attach_ses_options', 'attach_essay_options'):
                    is_essay = action == 'attach_essay_options'
                    changed = (self.db.attach_essay_options(assignment_id) if is_essay
                               else self.db.attach_ses_options(assignment_id))
                    if changed:
                        self.db.log_audit(user_id, 'attach', 'assignment_option', assignment_id,
                                          'Добавлен список тем эссе' if is_essay else 'Добавлен список типов СЭС')
                    return 'Список добавлен.' if changed else 'Список уже добавлен.'
                if action == 'update_assignment':
                    subject = self._topic_subject(data.get('subject'))
                    description = clean_description(data.get('description'))
                    deadline = self._valid_deadline(data.get('deadline'))
                    url = self._optional_url(data.get('url', ''))
                    self.db.update_assignment(assignment_id, subject, description, deadline, url)
                    self.db.log_audit(user_id, 'update', 'assignment', assignment_id,
                                      f'Изменена домашка: {subject}')
                    return 'Домашнее задание сохранено.'
                assignment = self.db.get_assignment(assignment_id)
                self.db.delete_assignment(assignment_id)
                self.db.log_audit(user_id, 'delete', 'assignment', assignment_id,
                                  f"Удалена домашка: {assignment['subject']}")
                return 'Домашнее задание удалено.'
            if action in ('create_lesson', 'update_lesson', 'set_lesson_active', 'delete_lesson'):
                if not self.is_admin(user_id):
                    raise ActionError('Управлять расписанием может только администратор.', 403)
                if action == 'create_lesson':
                    lesson = self.db.create_lesson(self._lesson_data(data))
                    self.db.log_audit(user_id, 'create', 'lesson', lesson['id'],
                                      f"Добавлена пара: {lesson['date']} · {lesson['subject']}")
                    return 'Занятие добавлено.'
                lesson_id = data.get('lessonId')
                if type(lesson_id) is not int or not self.db.get_lesson(lesson_id):
                    raise ActionError('Занятие не найдено.')
                if action == 'update_lesson':
                    lesson = self.db.update_lesson(lesson_id, self._lesson_data(data))
                    self.db.log_audit(user_id, 'update', 'lesson', lesson_id,
                                      f"Изменена пара: {lesson['date']} · {lesson['subject']}")
                    return 'Занятие сохранено.'
                if action == 'set_lesson_active':
                    active = data.get('active')
                    if type(active) is not bool:
                        raise ActionError('Некорректный статус занятия.')
                    self.db.set_lesson_active(lesson_id, active)
                    lesson = self.db.get_lesson(lesson_id)
                    self.db.log_audit(user_id, 'restore' if active else 'archive', 'lesson', lesson_id,
                                      f"{'Восстановлена' if active else 'Архивирована'} пара: {lesson['date']} · {lesson['subject']}")
                    return 'Занятие возвращено в расписание.' if active else 'Занятие перенесено в архив.'
                lesson = self.db.get_lesson(lesson_id)
                self.db.delete_lesson(lesson_id)
                self.db.log_audit(user_id, 'delete', 'lesson', lesson_id,
                                  f"Удалена пара: {lesson['date']} · {lesson['subject']}")
                return 'Занятие удалено.'
            if action in ('add_topic_drafts', 'delete_topic_draft', 'clear_topic_drafts',
                          'publish_topic_drafts'):
                if not self.is_admin(user_id):
                    raise ActionError('Управлять черновиками может только администратор.', 403)
                if action == 'add_topic_drafts':
                    titles = data.get('titles')
                    if not isinstance(titles, list) or not 1 <= len(titles) <= 50:
                        raise ActionError('Добавьте от 1 до 50 тем.')
                    titles = [clean_text(title, 'название темы', 3, 200) for title in titles]
                    if len({title.casefold() for title in titles}) != len(titles):
                        raise ActionError('Удалите повторяющиеся темы из списка.')
                    subject = self._topic_subject(data.get('subject'))
                    is_common, is_multi, group_name = self._topic_scope(data)
                    start_number = self._optional_topic_number(data.get('startNumber'))
                    if start_number is not None and start_number + len(titles) - 1 > 9999:
                        raise ActionError('Номера тем должны быть от 1 до 9999.')
                    deadline = self._valid_deadline(data['deadline']) if data.get('deadline') else ''
                    url = self._optional_url(data.get('url', ''))
                    self.db.add_topic_drafts(user_id, [{
                        'title': title, 'subject': subject, 'deadline': deadline,
                        'display_number': start_number + index if start_number is not None else 0,
                        'is_common': is_common, 'is_multi': is_multi, 'group_name': group_name,
                        'url': url
                    } for index, title in enumerate(titles)])
                    return f'В черновик добавлено тем: {len(titles)}.'
                if action == 'delete_topic_draft':
                    draft_id = data.get('draftId')
                    if type(draft_id) is not int:
                        raise ActionError('Тема в черновике не найдена.')
                    self.db.delete_topic_draft(user_id, draft_id)
                    return 'Тема удалена из черновика.'
                if action == 'clear_topic_drafts':
                    self.db.clear_topic_drafts(user_id)
                    return 'Черновик очищен.'
                topics = self.db.publish_topic_drafts(user_id, today=self._today_string())
                self.db.log_audit(user_id, 'publish', 'topic_batch', None,
                                  f'Опубликовано тем: {len(topics)}')
                return f'Опубликовано тем: {len(topics)}. Пользователи получат одну подборку.'
            if action in ('create_topic', 'update_topic', 'set_topic_active', 'delete_topic',
                          'delete_archived_topic'):
                if not self.is_admin(user_id):
                    raise ActionError('Управлять темами может только администратор.', 403)
                if action == 'create_topic':
                    title = clean_text(data.get('title'), 'название темы', 3, 200)
                    subject = self._topic_subject(data.get('subject'))
                    is_common, is_multi, group_name = self._topic_scope(data)
                    display_number = self._optional_topic_number(data.get('number'))
                    deadline = self._valid_deadline(data['deadline']) if data.get('deadline') else None
                    url = self._optional_url(data.get('url', ''))
                    topic = self.db.create_topic(title, subject, is_common, is_multi, group_name,
                                                 url, display_number, deadline=deadline, today=self._today_string())
                    self.db.log_audit(user_id, 'create', 'topic', topic['id'],
                                      f'Добавлена тема: {title}')
                    return 'Тема добавлена.'
                item_id = data.get('topicId')
                existing_topic = self.find_topic(item_id, include_inactive=True)
                if type(item_id) is not int or not existing_topic:
                    raise ActionError('Тема не найдена.')
                if action == 'update_topic':
                    title = clean_text(data.get('title'), 'название темы', 3, 200)
                    subject = self._topic_subject(data.get('subject'))
                    is_common, is_multi, group_name = self._topic_scope(data)
                    display_number = self._optional_topic_number(data.get('number'))
                    deadline = self._valid_deadline(data['deadline']) if data.get('deadline') else None
                    url = self._optional_url(data.get('url', ''))
                    changed = any((existing_topic['title'] != title,
                                   existing_topic['subject'] != subject,
                                   existing_topic['number'] != (display_number or existing_topic['number']),
                                   existing_topic['isCommon'] != is_common,
                                   existing_topic['isMulti'] != is_multi,
                                   existing_topic['group'] != group_name,
                                   existing_topic.get('url', '') != url,
                                   bool(deadline) and existing_topic.get('deadline') != deadline))
                    topic = self.db.update_topic(item_id, title, subject, is_common, is_multi,
                                                 group_name, url, display_number, deadline=deadline,
                                                 today=self._today_string())
                    if changed:
                        self.db.clear_topic_presentation_positions(item_id)
                        self.db.enqueue_topic_change(item_id, user_id)
                    self.db.log_audit(user_id, 'update', 'topic', item_id,
                                      f'Изменена тема: {topic["title"]}')
                    return 'Тема сохранена.'
                if action == 'set_topic_active':
                    active = data.get('active')
                    if type(active) is not bool:
                        raise ActionError('Некорректный статус темы.')
                    self.db.set_topic_active(item_id, active, today=self._today_string())
                    self.db.log_audit(user_id, 'restore' if active else 'archive', 'topic', item_id,
                                      f"{'Восстановлена' if active else 'Архивирована'} тема: {existing_topic['title']}")
                    return 'Тема возвращена из архива.' if active else 'Тема перенесена в архив.'
                if action == 'delete_archived_topic':
                    if not existing_topic['archived']:
                        raise ActionError('Удалить этим способом можно только тему из архива.', 409)
                    booking_count = self.db.delete_archived_topic(item_id)
                    self.db.log_audit(user_id, 'delete', 'topic', item_id,
                                      f"Удалена архивная тема: {existing_topic['title']}; снято броней: {booking_count}")
                    return ('Тема удалена из архива.' if not booking_count else
                            f'Тема удалена из архива. Снято бронирований: {booking_count}.')
                self.db.delete_topic(item_id)
                self.db.clear_topic_presentation_positions(item_id)
                self.db.log_audit(user_id, 'delete', 'topic', item_id,
                                  f"Удалена тема: {existing_topic['title']}")
                return 'Тема удалена.'
            if action == 'set_deadline':
                if not self.is_admin(user_id):
                    raise ActionError('Изменять сроки может только администратор.', 403)
                kind, item_id = data.get('kind'), data.get('itemId')
                if kind != 'topics' or type(item_id) is not int:
                    raise ActionError('Укажите тему доклада.')
                items = self.topics(include_inactive=True)
                item = next((candidate for candidate in items if candidate['id'] == item_id), None)
                if item is None:
                    raise ActionError('Задание или тема не найдены.')
                deadline = self._valid_deadline(data.get('deadline'))
                if item.get('deadline') != deadline:
                    self.db.set_deadline(kind, item_id, deadline, today=self._today_string())
                    self.db.clear_topic_presentation_positions(item_id)
                    self.db.enqueue_topic_change(item_id, user_id)
                    self.db.log_audit(user_id, 'deadline', 'topic', item_id,
                                      f"Изменён срок темы «{item['title']}»: {deadline}")
                return 'Срок сохранён.'
            if action in ('register', 'edit_profile'):
                if action == 'edit_profile' and not current:
                    raise ActionError('Сначала зарегистрируйтесь.', 403)
                profile = data.get('user')
                if not isinstance(profile, dict):
                    raise ActionError('Укажите данные профиля.')
                first = clean_name(profile.get('first_name'), 'имя')
                last = clean_name(profile.get('last_name'), 'фамилию')
                group = clean_group(profile.get('group_name', (current or {}).get('group_name')))
                username = (telegram_user or {}).get('username', (current or {}).get('username', '')) or ''
                self.db.save_user(user_id, first, last, group, username)
                return 'Профиль сохранён.'
            if not current:
                raise ActionError('Сначала заполните профиль.', 403)
            if action in ('choose_assignment_option', 'release_assignment_option'):
                assignment_id, number = data.get('assignmentId'), data.get('number')
                if type(assignment_id) is not int or type(number) is not int:
                    raise ActionError('Выберите вариант из списка.')
                assignment = self.db.get_assignment(assignment_id)
                if not assignment or not any(
                        row['assignment_id'] == assignment_id and row['option_number'] == number
                        for row in self.db.get_assignment_options()):
                    raise ActionError('Вариант не найден.')
                if self._deadline_is_past(assignment['deadline']):
                    raise ActionError('Срок выбора варианта прошёл.', 409)
                if action == 'choose_assignment_option':
                    changed = self.db.choose_assignment_option(assignment_id, number, user_id,
                                                                today=self._today_string())
                    return 'Вариант выбран.' if changed else 'Этот вариант уже выбран вами.'
                changed = self.db.release_assignment_option(assignment_id, number, user_id)
                return 'Вариант освобождён.' if changed else 'Вариант уже свободен.'
            if action in ('book_topic', 'cancel_topic'):
                topic = self.find_topic(data.get('topicId'), include_inactive=True)
                if not topic:
                    raise ActionError('Неизвестная тема.')
                if action == 'book_topic':
                    if topic['archived']:
                        raise ActionError('Эта тема находится в архиве.', 409)
                    if topic['id'] not in {item['id'] for item in self.visible_topics(user_id)}:
                        raise ActionError('Эта тема предназначена для другой группы.', 403)
                    changed = self.db.book({
                        'id': topic['id'],
                        'title': topic['title'], 'is_common': topic['isCommon'],
                        'is_multi': topic['isMulti'], 'group_name': topic['group']
                    }, user_id, today=self._today_string())
                    return 'Тема забронирована.' if changed else 'Эта тема уже забронирована вами.'
                changed = self.db.cancel(topic['title'], user_id)
                return 'Бронирование отменено.' if changed else 'У вас нет брони на эту тему.'
            if action == 'notification_settings':
                kind = data.get('type')
                if kind == 'attendance' and current['group_name'] != ATTENDANCE_GROUP:
                    raise ActionError('Это напоминание доступно только второй группе.', 403)
                self.db.set_notification(user_id, kind, data.get('enabled'))
                return 'Настройки уведомлений сохранены.'
            raise ActionError('Неизвестное действие.')
        except BookingConflict as exc:
            raise ActionError(str(exc), 409) from exc
        except TopicInUse as exc:
            raise ActionError(str(exc), 409) from exc
        except ValueError as exc:
            if isinstance(exc, ActionError):
                raise
            raise ActionError(str(exc)) from exc
