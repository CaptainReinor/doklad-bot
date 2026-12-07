from conftest import ADMIN, register

from service import ENGLISH_SUBJECT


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
