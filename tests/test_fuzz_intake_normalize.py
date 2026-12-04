"""Adversarial webhook and normalization contracts."""
import copy

from hypothesis import example, given, settings, strategies as st

from nightwatch.intake.normalize import fingerprint, normalize, strip_nul
from nightwatch.intake.webhooks import explode

text = st.text(alphabet=st.characters(blacklist_categories=()), max_size=80)
scalar = st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False, allow_infinity=False) | text
json_values = st.recursive(scalar, lambda children: st.lists(children, max_size=4) | st.dictionaries(text, children, max_size=4), max_leaves=15)


def check(source, raw):
    cleaned = strip_nul(raw)
    def no_nul(value):
        if isinstance(value, str):
            assert "\0" not in value
        elif isinstance(value, dict):
            for key, child in value.items():
                no_nul(key)
                no_nul(child)
        elif isinstance(value, list):
            for child in value:
                no_nul(child)
    no_nul(cleaned)
    alerts = explode(source, raw)
    assert isinstance(alerts, list)
    for alert in alerts:
        assert isinstance(alert, dict) or alert == raw
        n = normalize(source, alert)
        assert isinstance(n.title, str) and len(n.title) <= 500
        assert n.service is None or isinstance(n.service, str) and len(n.service) <= 200
        assert n.severity is None or isinstance(n.severity, str) and len(n.severity) <= 16
        fp = fingerprint(n.source, n.source_alert_id, n.title, n.service, 'org-a')
        assert fp == fingerprint(n.source, n.source_alert_id, n.title, n.service, 'org-a')
        assert fp != fingerprint(n.source, n.source_alert_id, n.title, n.service, 'org-b')


@given(json_values)
@settings(max_examples=60, deadline=None)
@example({'title': '\ud800', 'service': '\0\u202e\u200b'})
def test_arbitrary_json(raw):
    check('test', raw)


@st.composite
def mutated_payload(draw):
    samples = [
        {'alerts': [{'status': 'firing', 'labels': {'alertname': 'HighErrorRate', 'service': 'checkout', 'severity': 'critical'}, 'annotations': {'summary': '5xx above 30%'}, 'fingerprint': 'abc'}]},
        {'event': {'event_type': 'incident.triggered', 'data': {'id': 'PQR', 'title': 'DB errors', 'service': {'summary': 'orders-db'}}}},
        {'id': '123', 'title': 'CPU high', 'alert_priority': 'P2', 'tags': 'env:prod,service:web'},
        {'Type': 'Notification', 'MessageId': 'm1', 'Message': '{"AlarmName":"HighCPU","NewStateValue":"ALARM"}'},
    ]
    raw = copy.deepcopy(draw(st.sampled_from(samples)))
    key = draw(st.sampled_from(list(raw)))
    action = draw(st.sampled_from(['delete', 'replace', 'nest']))
    if action == 'delete':
        del raw[key]
    elif action == 'replace':
        raw[key] = draw(json_values | st.sampled_from(['x' * 10000, '\0\u202e\u200b\ud800']))
    else:
        raw[key] = {'nested': raw[key]}
    return raw


@given(mutated_payload())
@settings(max_examples=40, deadline=None)
def test_mutated_real_shapes(raw):
    check('test', raw)


@given(st.dictionaries(text, json_values, max_size=8))
@settings(max_examples=40, deadline=None)
def test_fingerprint_key_order_independent(raw):
    reordered = dict(reversed(list(raw.items())))
    first, second = normalize('test', raw), normalize('test', reordered)
    assert fingerprint(first.source, first.source_alert_id, first.title, first.service) == fingerprint(second.source, second.source_alert_id, second.title, second.service)
