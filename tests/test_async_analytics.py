import json
from threading import Event

import httpx

import plexpy
from plexpy.background import BackgroundJobs
from tests.test_async_requests import upstream as upstream


def test_opted_in_install_sends_analytics_without_disclosing_the_plex_token(app_config, monkeypatch, upstream):
    app_config.SYSTEM_ANALYTICS = 1
    app_config.PMS_UUID = 'test-installation'
    app_config.PMS_TOKEN = 'test-plex-token'
    requests = []
    sent = Event()

    async def receive(outbound):
        requests.append(outbound)
        if outbound.url.path == '/:/ip':
            return httpx.Response(200, text='8.8.8.8')
        if outbound.url.path == '/api/v2/geoip':
            return httpx.Response(200, text='<location country="United Kingdom" code="GB"/>')
        if len(requests) == 4:
            sent.set()
        return httpx.Response(204)

    upstream(receive)
    jobs = BackgroundJobs()
    monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', jobs)
    try:
        plexpy.run_analytics(first_run=True)
        assert sent.wait(5)
    finally:
        jobs.close()

    public_ip, geoip, install, start = requests
    assert public_ip.url.host == geoip.url.host == 'plex.tv'
    assert public_ip.headers['X-Plex-Token'] == 'test-plex-token'
    assert geoip.url.params['ip_address'] == '8.8.8.8'
    analytics_events = []
    for outbound in (install, start):
        assert outbound.method == 'POST'
        assert outbound.url.host == 'www.google-analytics.com'
        assert outbound.url.path == '/mp/collect'
        assert 'X-Plex-Token' not in outbound.headers
        assert b'test-plex-token' not in outbound.content
        assert b'8.8.8.8' not in outbound.content
        payload = json.loads(outbound.content)
        assert payload['client_id'] == 'test-installation'
        event, = payload['events']
        assert event['params']['country'] == 'United Kingdom'
        assert event['params']['countryCode'] == 'GB'
        analytics_events.append(event)

    assert [event['name'] for event in analytics_events] == ['install', 'start']
    assert analytics_events[0]['params']['session_id'] == analytics_events[1]['params']['session_id']


def test_opted_out_start_does_not_submit_background_work(app_config, monkeypatch):
    class NoAnalytics:
        def submit(self, *args, **kwargs):
            raise AssertionError('Opted-out analytics submitted work')

    app_config.SYSTEM_ANALYTICS = 0
    monkeypatch.setattr(plexpy, '_BACKGROUND_JOBS', NoAnalytics())

    plexpy.run_analytics()
