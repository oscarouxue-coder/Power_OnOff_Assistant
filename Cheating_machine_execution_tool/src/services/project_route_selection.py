"""Match the longest complete project name or ID without changing member state."""
import socket


def computer_name():
    return socket.gethostname() or '本机'


def project_label(project):
    return project['name'] + ' · ' + (project.get('computer') or project.get('peer') or computer_name())


def match_project(text, projects):
    explicit = text.startswith(('切换项目 ', '项目 '))
    expression = text.partition(' ')[2].strip() if explicit else text
    # A saved project name can itself start with the literal word “项目 ”.
    expressions = [expression, text] if text.startswith('项目 ') else [expression]
    for candidate in expressions:
        matches = []
        for project in projects:
            size = max((len(key) for key in (project['id'], project['name'])
                        if key and (candidate == key or candidate.startswith(key + ' '))), default=0)
            if size:
                matches.append((size, project))
        if matches:
            size = max(length for length, _ in matches)
            question = candidate[size:].strip()
            if text.startswith('切换项目 ') and question:
                return True, [], text
            return explicit, [p for length, p in matches if length == size], question
    named = text.startswith('项目') and ' ' in text
    return explicit or named, [], text
