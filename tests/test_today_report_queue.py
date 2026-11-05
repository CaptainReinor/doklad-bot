from datetime import datetime

import pytest
from conftest import ADMIN, register

from service import ActionError

SUBJECT = 'Развитие компетенций руководителя проекта и проектных команд'
DAY = '05.11.2026'


def clock(monkeypatch, *, day=5, hour=12, minute=0):
    class Now(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, day, hour, minute, tzinfo=tz)
    monkeypatch.setattr('service.datetime', Now)


def setup_reports(service, monkeypatch):
    clock(monkeypatch)
    service.perform(ADMIN, {'action': 'create_lesson', 'subject': SUBJECT, 'date': DAY,
        'time': '18:30-21:20', 'type': 'ПЗ', 'teacher': 'Кучина О.В.', 'room': 'СДО', 'group': ''})
    reports = []
    for uid in (1, 2, 3):
        register(service, uid)
        title = f'Тестовый доклад {uid}'
        service.perform(ADMIN, {'action': 'create_topic', 'title': title, 'subject': SUBJECT,
            'isCommon': True, 'deadline': DAY})
        topic = next(t for t in service.topics() if t['title'] == title)
        service.perform(uid, {'action': 'book_topic', 'topicId': topic['id']})
        reports.append(topic)
    return reports


def choose(topic, position, **changes):
    return {'action': 'choose_presentation_position', 'date': DAY, 'subject': SUBJECT,
            'topicId': topic['id'], 'position': position, **changes}


def test_today_only_queue_and_ownership_and_occupied_position(service, monkeypatch):
    a, b, c = setup_reports(service, monkeypatch)
    queues = service.state(1)['presentationQueues']
    assert len(queues) == 1 and queues[0]['slotCount'] == 3 and queues[0]['editable']
    service.perform(1, choose(a, 2))
    with pytest.raises(ActionError) as occupied:
        service.perform(2, choose(b, 2))
    assert occupied.value.status == 409
    with pytest.raises(ActionError) as foreign:
        service.perform(2, choose(a, 1))
    assert foreign.value.status == 403
    service.perform(2, choose(b, 1))
    service.perform(1, choose(a, 3))
    assert [r['position'] for r in service.db.get_presentation_positions(DAY, SUBJECT)] == [1, 3]
    service.perform(1, choose(a, None, action='leave_presentation_queue'))
    assert len(service.db.get_presentation_positions(DAY, SUBJECT)) == 1
    with pytest.raises(ActionError) as disabled:
        service.perform(3, choose(c, 2, subject='Управление программами и портфелями проектов'))
    assert disabled.value.status == 409


def test_finished_lesson_read_only_and_tomorrow_queue_disappears(service, monkeypatch):
    a, _, _ = setup_reports(service, monkeypatch)
    service.perform(1, choose(a, 1))
    clock(monkeypatch, hour=21, minute=20)
    assert service.state(1)['presentationQueues'][0]['editable'] is False
    with pytest.raises(ActionError, match='закончилось'):
        service.perform(1, choose(a, 2))
    clock(monkeypatch, day=6)
    assert service.state(1)['presentationQueues'] == []
    with pytest.raises(ActionError):
        service.perform(1, choose(a, 2))
    assert service.db.get_presentation_positions(DAY, SUBJECT)[0]['position'] == 1


@pytest.mark.parametrize('subject', [None, [], {}, 1])
def test_invalid_queue_scope_is_rejected(service, subject):
    with pytest.raises(ActionError) as rejected:
        service.perform(1, {'action': 'choose_presentation_position', 'date': DAY, 'subject': subject})
    assert rejected.value.status == 409
