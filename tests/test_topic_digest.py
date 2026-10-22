from datetime import datetime

import pytest
from conftest import ADMIN, register

from notifications import check_notifications, send_notification
from topic_notifications import topic_notification_message

SUBJECT = 'Развитие компетенций руководителя проекта и проектных команд'
URL = 'https://example.edu/files/materials.pdf?name=Большой%20файл.pdf'


@pytest.mark.parametrize('count', [20, 50])
def test_bulk_creation_is_one_short_message_without_material_links(service, count):
    register(service)
    titles = [f'Тема {i}: ' + 'Подробное название темы выступления ' * 4 for i in range(1, count + 1)]
    service.perform(ADMIN, {'action': 'add_topic_drafts', 'titles': titles, 'subject': SUBJECT,
        'isCommon': True, 'deadline': '05.11.2026', 'url': URL, 'startNumber': 1})
    preview = service.state(ADMIN)['topicDraftNotification']
    assert preview.count(SUBJECT) == 1
    assert f'Тем: {count} · Срок: 05.11.2026' in preview
    assert len(preview) < 300
    assert 'https://' not in preview and 'Материалы' not in preview
    assert all(title not in preview for title in titles)
    service.perform(ADMIN, {'action': 'publish_topic_drafts'})
    with service.db.connection() as conn:
        conn.execute("UPDATE notification_jobs SET next_attempt=0 WHERE event_key LIKE 'topic-added:%'")
    sent = []
    def deliver(user_id, message):
        assert message == preview
        send_notification(lambda uid, text, **kwargs: sent.append((uid, text, kwargs)), user_id, message)
    check_notifications(service, deliver)
    assert len(sent) == 1 and sent[0][0] == 1
    assert '<a ' not in sent[0][1]
    assert all(topic['url'] == URL for topic in service.topics() if topic['title'] in titles)
    check_notifications(service, deliver)
    assert len(sent) == 1


def test_single_topic_keeps_title_and_number_without_material_link():
    topic = {'title': 'Личный бренд руководителя проекта', 'number': 7, 'subject': SUBJECT,
             'deadline': '05.11.2026', 'url': URL}
    message = topic_notification_message([topic])
    assert '№7. Личный бренд руководителя проекта' in message
    assert '05.11.2026' in message
    assert URL not in message and 'Материалы' not in message


def test_twenty_topics_for_thirty_five_students_do_not_split_at_500_jobs(service):
    for user_id in range(1, 36):
        register(service, user_id)
    service.perform(ADMIN, {'action': 'add_topic_drafts', 'titles': [f'Тема доклада {i}' for i in range(20)],
        'subject': SUBJECT, 'isCommon': True, 'deadline': '05.11.2026', 'url': URL})
    service.perform(ADMIN, {'action': 'publish_topic_drafts'})
    with service.db.connection() as conn:
        conn.execute("UPDATE notification_jobs SET next_attempt=0 WHERE event_key LIKE 'topic-added:%'")
        assert conn.execute("SELECT COUNT(*) FROM notification_jobs WHERE kind='topics'").fetchone()[0] == 700
    sent = []
    check_notifications(service, lambda uid, text: sent.append((uid, text)))
    assert len(sent) == 35 and {uid for uid, _ in sent} == set(range(1, 36))
    assert all('Добавлены новые темы докладов: 20' in message and len(message) < 300 for _, message in sent)
    check_notifications(service, lambda uid, text: sent.append((uid, text)))
    assert len(sent) == 35


def test_complete_digest_claim_does_not_take_future_or_in_flight_jobs(service):
    register(service)
    for number in range(4):
        service.db.enqueue_notification('topics', '', f'topic-added:{number}', {1})
    with service.db.connection() as conn:
        conn.execute("UPDATE notification_jobs SET next_attempt=2000 WHERE event_key='topic-added:2'")
        conn.execute("UPDATE notification_jobs SET claimed_at=999 WHERE event_key='topic-added:3'")
    jobs = service.db.claim_notifications(limit=1, now=1000, complete_topic_batches=True)
    assert [job['event_key'] for job in jobs] == ['topic-added:0', 'topic-added:1']
    assert service.db.claim_notifications(limit=1, now=1001, complete_topic_batches=True) == []


def test_many_subjects_and_deadlines_stay_bounded_without_hiding_total():
    topics = [{'subject': f'Предмет {i}' + 'x' * 190, 'deadline': f'{i:02}.11.2026',
               'title': 'Длинное название ' * 15, 'url': URL} for i in range(1, 21)]
    message = topic_notification_message(topics, {'topic-changed'})
    assert 'Изменены темы докладов: 20' in message
    assert 'Ещё тем: 17.' in message
    assert message.count('Срок:') == 3
    assert len(message) < 600
    assert 'https://' not in message


def test_different_deadlines_are_not_combined_into_one_date():
    topics = [{'subject': SUBJECT, 'deadline': deadline} for deadline in
              ['05.11.2026', '05.11.2026', '14.11.2026', '']]
    message = topic_notification_message(topics)
    assert 'Тем: 2 · Срок: 05.11.2026' in message
    assert 'Тем: 1 · Срок: 14.11.2026' in message
    assert message.endswith('Подробнее — в разделе «Доклады».')


def test_short_digest_does_not_remove_material_links_from_deadline_reminders(service):
    register(service)
    service.perform(ADMIN, {'action': 'create_topic', 'title': 'Доклад с материалами',
        'subject': SUBJECT, 'isCommon': True, 'url': URL, 'deadline': '25.09.2026'})
    topic = next(topic for topic in service.topics() if topic['title'] == 'Доклад с материалами')
    service.perform(1, {'action': 'book_topic', 'topicId': topic['id']})
    with service.db.connection() as conn:
        conn.execute("UPDATE notification_jobs SET next_attempt=0 WHERE event_key LIKE 'topic-added:%'")
    sent = []
    check_notifications(service, lambda uid, text: sent.append(text), now=datetime(2026, 9, 24, 9))
    reminder = next(message for message in sent if message.startswith('Срок сдачи завтра'))
    assert URL in reminder
    additions = [message for message in sent if message.startswith('Добавлена новая тема')]
    assert additions and all(URL not in message for message in additions)
