"""Compact report digests shared by delivery and the admin draft preview."""
MAX_SUMMARY_GROUPS = 3


def _short(value, limit):
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


def topic_notification_message(topics, kinds=None):
    if not topics:
        return ''
    count = len(topics)
    kinds = set(kinds or {'topic-added'})
    if kinds == {'topic-added'}:
        heading = 'Добавлена новая тема доклада' if count == 1 else f'Добавлены новые темы докладов: {count}'
    elif kinds == {'topic-changed'}:
        heading = 'Изменена тема доклада' if count == 1 else f'Изменены темы докладов: {count}'
    else:
        heading = f'Обновления тем докладов: {count}'
    sections = []
    if count == 1:
        topic = topics[0]
        number = f"№{topic['number']}. " if topic.get('number') else ''
        rows = [_short(topic['subject'], 100), number + _short(topic['title'], 180)]
        if topic.get('deadline'):
            rows.append('Срок: ' + _short(topic['deadline'], 20))
        sections.append('\n'.join(rows))
    else:
        groups = {}
        for topic in topics:
            key = (topic['subject'], topic.get('deadline') or '')
            groups[key] = groups.get(key, 0) + 1
        for (subject, deadline), amount in list(groups.items())[:MAX_SUMMARY_GROUPS]:
            details = f'Тем: {amount}'
            if deadline:
                details += ' · Срок: ' + _short(deadline, 20)
            sections.append(_short(subject, 100) + '\n' + details)
        remaining = sum(list(groups.values())[MAX_SUMMARY_GROUPS:])
        if remaining:
            sections.append(f'Ещё тем: {remaining}.')
    # Material URLs are deliberately absent; they remain in the report cards.
    return heading + '\n\n' + '\n\n'.join(sections) + '\n\nПодробнее — в разделе «Доклады».'
