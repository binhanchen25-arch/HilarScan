"""Capture a single user-supplied license label or evidence link."""


def supplied_license(ask, target):
    if ask is None:
        return None
    answer = (ask(target) or '').strip()
    if not answer:
        return None
    if answer.casefold().startswith(('https://', 'http://')):
        return {'source': 'user', 'url': answer}
    return {'source': 'user', 'license': answer}
