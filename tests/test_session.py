from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from conftest import ADMIN, register

from notifications import check_notifications, lesson_day_message, notification_html
from service import ENGLISH_SUBJECT, SESSION_TYPES, ActionError


def test_session_is_shared_and_start_only_survives_edit(service):
    register(service, 1, 'МН-4-25-01')
    register(service, 2, 'МН-4-25-02')
    for subject, kind in [(ENGLISH_SUBJECT, 'Экзамен'),
                          ('Методы реализации научно-исследовательских проектов', 'Зачёт')]:
        data = dict(subject=subject, type=kind, date='15.09.2026', time='18:30',
                    teacher='Золотухин В.А.', room='СДО')
        service.perform(ADMIN, dict(data, action='create_lesson'))
        for uid in (1, 2):
            lesson = next(x for x in service.visible_lessons(uid) if x['type'] == kind)
            assert lesson['time'] == '18.30'
            assert all(q['lessonId'] != lesson['id'] for q in service.state(uid)['studentPresentations'])
        service.perform(ADMIN, dict(data, action='update_lesson', lessonId=lesson['id'],
                                    url='https://example.org/session'))
        assert service.db.get_lesson(lesson['id'])['type'] == kind


@pytest.mark.parametrize('kind', SESSION_TYPES)
def test_session_message(kind):
    tz = ZoneInfo('Europe/Moscow')
    now = datetime(2026, 12, 8, 23, 30, tzinfo=tz)
    lesson = dict(date='09.12.2026', time='00.30', type=kind, subject='А & Б',
                  teacher='Иванов', room='СДО')
    message = notification_html(lesson_day_message([lesson], now, tz))
    assert message == f'Завтра, {kind}, 00:30\nА &amp; Б\nИванов'
    today = now + timedelta(minutes=40)
    for room in ('СДО РАНХиГС', 'сдо', ''):
        text = lesson_day_message([dict(lesson, room=room)], today, tz)
        assert text == f'{kind}, 00:30\nА & Б\nИванов'
    assert 'Ауд. 305' in lesson_day_message([dict(lesson, room='305')], today, tz)
    lesson['url'] = 'https://example.org/?a=1&b=2'
    second = dict(lesson, type='Консультация', time='02.00')
    message = notification_html(lesson_day_message([lesson, second], now + timedelta(minutes=25), tz))
    assert 'Консультация, 02:00' in message
    assert message.count('<a href="https://example.org/?a=1&amp;b=2">') == 2
    assert 'Подключиться к консультации' in message and 'к паре' not in message


def test_private_catalog_and_state(service):
    register(service, 1)
    service.perform(ADMIN, dict(action='create_lesson', subject=ENGLISH_SUBJECT,
                    type='Экзамен', date='09.12.2026', time='18:30', teacher='Иванов',
                    room='СДО', url='https://example.org/private'))
    for uid in (None, 99):
        assert 'example.org/private' not in str(service.catalog(uid, public=True))
    assert 'example.org/private' in str(service.catalog(1, public=True))
    state = service.state(99)
    assert not any(state[k] for k in ('assignmentOptions', 'studentPresentations',
                                      'bookings', 'announcements', 'presentationQueues'))


def test_opt_out_during_delivery(service):
    for uid in (1, 2):
        register(service, uid)
        service.db.set_notification(uid, 'lessons', True)
    sent = []

    def deliver(uid, message):
        sent.append(uid)
        service.db.set_notification(3 - uid, 'lessons', False)

    check_notifications(service, deliver, now=datetime(2026, 9, 5, 14))
    assert len(sent) == 1


def test_lesson_expires_while_delivering(service, monkeypatch):
    import notifications

    for uid in (1, 2):
        register(service, uid)
        service.db.set_notification(uid, 'lessons', True)
    clock = [datetime(2026, 9, 5, 14, tzinfo=ZoneInfo('Europe/Moscow'))]
    monkeypatch.setattr(notifications, 'study_now', lambda: clock[0])
    sent = []

    def deliver(uid, message):
        sent.append(uid)
        clock[0] += timedelta(hours=6)

    check_notifications(service, deliver)
    assert len(sent) == 1


def test_defense_signup_is_scoped_and_closes_at_midnight(service):
    lesson = dict(id=50, date='10.12.2026', time='18.30', type='Защита курсового проекта',
                  subject='Управление программами и портфелями проектов', teacher='Суслов', room='СДО')
    lessons = [lesson, dict(lesson, id=51, date='11.12.2026'), dict(lesson, id=52, type='Экзамен')]
    now = datetime(2026, 12, 10, 23, 59)
    queue, = service.student_presentations(ADMIN, lessons=lessons, now=now)
    assert queue['lessonId'] == 50 and queue['editable'] and queue['canSwap']
    assert not service.student_presentations(1, lessons=lessons, now=now)[0]['canSwap']
    assert not service.student_presentations(1, lessons=lessons, now=now + timedelta(minutes=1))


def test_admin_controls_any_queue_without_losing_entries(service):
    register(service, 1)
    data = dict(subject='Новая дисциплина', type='Экзамен', date='15.09.2026', time='18:30',
                teacher='Иванов', room='305', speakerQueue=True)
    service.perform(ADMIN, dict(data, action='create_lesson'))
    lesson = next(x for x in service.state(ADMIN)['adminLessons'] if x['subject'] == data['subject'])
    lid = lesson['id']
    edit = dict(data, action='update_lesson', lessonId=lid)
    signup = dict(action='save_student_presentation', lessonId=lid, position=7, topic='Новая тема')
    with pytest.raises(ActionError):
        service.perform(1, edit)
    with pytest.raises(ActionError):
        service.perform(ADMIN, dict(edit, speakerQueue='false'))
    service.perform(1, signup)
    service.perform(ADMIN, dict(edit, speakerQueue=False))
    assert all(x['lessonId'] != lid for x in service.student_presentations(1))
    with pytest.raises(ActionError):
        service.perform(1, dict(signup, position=4))
    service.perform(ADMIN, edit)
    queue = next(x for x in service.student_presentations(ADMIN) if x['lessonId'] == lid)
    assert queue['canSwap'] and queue['entries'][0]['position'] == 7
    service.perform(ADMIN, dict(action='admin_swap_student_presentations', lessonId=lid,
                               firstId=queue['entries'][0]['presentationId'], firstPosition=7,
                               secondPosition=4, secondId=None))
    assert service.db.get_student_presentations([lid])[0]['position'] == 4


def test_optional_topics_are_independent_and_survive_rule_changes(service):
    for uid in (1, 2):
        register(service, uid)
    data = dict(subject='Защита проекта', type='Защита курсового проекта', date='15.09.2026',
                time='18:30', teacher='Иванов', room='305', speakerQueue=True, topicRequired=False)
    service.perform(ADMIN, dict(data, action='create_lesson'))
    lid = next(x['id'] for x in service.state(ADMIN)['adminLessons'] if x['subject'] == data['subject'])
    save = dict(action='save_student_presentation', lessonId=lid)
    service.perform(1, dict(save, position=1))
    service.perform(2, dict(save, position=2, topic='   '))
    service.perform(1, dict(save, position=3, topic='Мой проект'))
    with pytest.raises(ActionError):
        service.perform(2, dict(save, position=2, topic='МОЙ ПРОЕКТ'))
    service.perform(1, dict(save, position=3, topic=''))
    edit = dict(data, action='update_lesson', lessonId=lid)
    with pytest.raises(ActionError):
        service.perform(1, edit)
    with pytest.raises(ActionError):
        service.perform(ADMIN, dict(edit, topicRequired='false'))
    service.perform(ADMIN, dict(edit, topicRequired=True))
    with pytest.raises(ActionError):
        service.perform(2, dict(save, position=4, topic=''))
    queue = next(x for x in service.student_presentations(1) if x['lessonId'] == lid)
    assert queue['topicRequired']
    assert {(x['position'], x['topic']) for x in queue['entries']} == {(2, ''), (3, '')}
    service.perform(ADMIN, edit)
    service.perform(2, dict(save, position=4))
