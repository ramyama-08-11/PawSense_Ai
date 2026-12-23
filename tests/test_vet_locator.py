import os
import sys
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app as app_mod
from extensions import db
from models import User, ChatSession
from multilingual_nlp import detect_vet_search_intent


@pytest.fixture(autouse=True)
def test_user():
    with app_mod.app.app_context():
        db.create_all()
        u = User.query.filter_by(username='vet_test_user').first()
        if not u:
            u = User(username='vet_test_user', password_hash='hash', preferred_language='Auto')
            db.session.add(u)
            db.session.commit()
        yield u.id


@pytest.mark.parametrize("query,expected_loc", [
    ("Show nearby hospitals.", None),
    ("Find a vet near me.", None),
    ("Nearby veterinary clinics.", None),
    ("Find a pet hospital.", None),
    ("Emergency veterinary hospital.", None),
    ("Find a pet hospital in Indiranagar", "Indiranagar"),
    ("vet clinic near 560001", "560001"),
    # Kannada
    ("ಹತ್ತಿರದ ಪಶು ಆಸ್ಪತ್ರೆ ತೋರಿಸಿ", None),
    ("hattirada pashu aspatre", None),
    # Hindi
    ("नजदीकी पशु अस्पताल दिखाएं", None),
    ("mere paas vet hospital", None),
    # Tamil
    ("அருகிலுள்ள கால்நடை மருத்துவமனை காட்டு", None),
    ("pakathula veterinary hospital", None),
    # Telugu
    ("దగ్గరలోని పశు వైద్యశాల చూపించు", None),
    ("naa daggara pashu aasupatri", None),
])
def test_multilingual_vet_search_intent_positive(query, expected_loc):
    matched, loc = detect_vet_search_intent(query)
    assert matched is True, f"Failed to match vet search query: {query}"
    if expected_loc is not None:
        assert loc == expected_loc


@pytest.mark.parametrize("query", [
    "My dog is not eating food.",
    "What vaccinations does my puppy need?",
    "How often should I bathe my cat?",
    "Should I ask my vet about vitamin supplements?",
])
def test_vet_search_intent_negative(query):
    matched, _ = detect_vet_search_intent(query)
    assert matched is False, f"Falsely matched non-locator query: {query}"


def test_progressive_radius_expansion_5_10_20(monkeypatch):
    # User at Bengaluru center (12.9716, 77.5946)
    # Place a single real-structure OSM clinic ~13 km away (so 5km=empty, 10km=empty, 20km=found!)
    called_radii = []

    class FakeResp:
        status_code = 200
        def __init__(self, elements):
            self._elements = elements
        def json(self):
            return {'elements': self._elements}

    def fake_post(url, data=None, headers=None, timeout=None):
        q = (data or {}).get('data', '')
        for r in (5000, 10000, 20000):
            if f'around:{r},' in q:
                called_radii.append(r)
                if r == 20000:
                    return FakeResp([
                        {
                            'lat': 13.0900,  # ~13.17 km north
                            'lon': 77.5946,
                            'tags': {
                                'name': 'Yelahanka Veterinary Hospital',
                                'addr:street': 'BB Road',
                                'addr:city': 'Bengaluru',
                                'phone': '+91 80 28461234',
                                'opening_hours': 'Mo-Sa 09:00-18:00',
                            }
                        }
                    ])
                return FakeResp([])
        return FakeResp([])

    monkeypatch.setattr(app_mod, 'GOOGLE_SERVER_KEY', None)
    monkeypatch.setattr(app_mod, 'genai_api_key', None)
    monkeypatch.delenv('GOOGLE_SERVER_KEY', raising=False)
    monkeypatch.delenv('GOOGLE_API_KEY', raising=False)
    monkeypatch.setattr(app_mod, 'requests', type('R', (), {'post': fake_post, 'get': lambda *a, **kw: None}))

    hospitals, used_radius, provider, api_failed = app_mod.get_nearby_hospitals(12.9716, 77.5946, return_meta=True)
    assert api_failed is False
    assert provider == 'openstreetmap'
    assert used_radius == 20
    assert called_radii == [5000, 10000, 20000]
    assert len(hospitals) == 1
    h = hospitals[0]
    assert h['name'] == 'Yelahanka Veterinary Hospital'
    assert h['address'] == 'BB Road, Bengaluru'
    assert h['phone'] == '+91 80 28461234'
    assert h['opening_hours'] == 'Mo-Sa 09:00-18:00'
    assert 12.0 < h['distance_km'] < 15.0
    assert 'google.com/maps/dir/' in h['directions_url']


def test_haversine_sorting_and_deduplication(monkeypatch):
    class FakeResp:
        status_code = 200
        def json(self):
            return {
                'elements': [
                    {'lat': 12.9990, 'lon': 77.5946, 'tags': {'name': 'Farther Vet Clinic'}},
                    {'lat': 12.9750, 'lon': 77.5946, 'tags': {'name': 'Nearest Vet Clinic'}},
                    {'lat': 12.9750, 'lon': 77.5946, 'tags': {'name': 'Nearest Vet Clinic'}},  # duplicate
                    {'lat': 12.9850, 'lon': 77.5946, 'tags': {'name': 'Mid Vet Clinic'}},
                ]
            }

    monkeypatch.setattr(app_mod, 'GOOGLE_SERVER_KEY', None)
    monkeypatch.setattr(app_mod, 'genai_api_key', None)
    monkeypatch.delenv('GOOGLE_SERVER_KEY', raising=False)
    monkeypatch.delenv('GOOGLE_API_KEY', raising=False)
    monkeypatch.setattr(app_mod, 'requests', type('R', (), {'post': lambda *a, **kw: FakeResp(), 'get': lambda *a, **kw: None}))

    hospitals, used_radius, provider, api_failed = app_mod.get_nearby_hospitals(12.9716, 77.5946, return_meta=True)
    assert used_radius == 5
    assert api_failed is False
    assert [h['name'] for h in hospitals] == ['Nearest Vet Clinic', 'Mid Vet Clinic', 'Farther Vet Clinic']
    assert hospitals[0]['distance_km'] <= hospitals[1]['distance_km'] <= hospitals[2]['distance_km']


def test_manual_location_geocoding_endpoint(monkeypatch, test_user):
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = test_user

    monkeypatch.setattr(app_mod, 'geocode_location', lambda q: (12.9719, 77.6412, 'Indiranagar, Bengaluru, India') if q == '560038' else (None, None, None))
    monkeypatch.setattr(app_mod, 'get_nearby_hospitals', lambda lat, lon, radii=(5, 10, 20), return_meta=False: (
        [{
            'name': 'Indiranagar Vet Care',
            'address': '100 Feet Road, Indiranagar',
            'phone': '+91 80 41234567',
            'opening_hours': '09:00-21:00',
            'lat': 12.9730,
            'lng': 77.6400,
            'distance_km': 0.18,
            'directions_url': 'https://www.google.com/maps/dir/?api=1&origin=12.9719,77.6412&destination=12.9730,77.6400',
            'maps_url': 'https://www.google.com/maps/search/?api=1&query=Indiranagar+Vet+Care',
            'source': 'openstreetmap',
        }], 5, 'openstreetmap', False
    ))

    # Valid PIN code search
    r_ok = client.get('/api/nearby-vets?location=560038&language=English')
    assert r_ok.status_code == 200
    d_ok = r_ok.get_json()
    assert d_ok['location_source'] == 'manual'
    assert d_ok['search_radius_km'] == 5
    assert d_ok['nearby_hospitals'][0]['name'] == 'Indiranagar Vet Care'
    assert d_ok['nearby_hospitals'][0]['opening_hours'] == '09:00-21:00'

    # Invalid manual location
    r_bad = client.get('/api/nearby-vets?location=zzzznotarealplace')
    assert r_bad.status_code == 404
    assert r_bad.get_json()['needs_manual_location'] is True


def test_chat_endpoint_returns_find_nearby_vets_action(monkeypatch, test_user):
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = test_user

    with app_mod.app.app_context():
        s = ChatSession(user_id=test_user, title='Vet Intent Test')
        db.session.add(s)
        db.session.commit()
        session_id = s.id

    monkeypatch.setattr(app_mod, 'get_gemini_api_key', lambda: None)

    resp = client.post('/api/chat', data={
        'session_id': str(session_id),
        'content': 'Find a pet hospital in Indiranagar',
        'language': 'English',
    })
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['action'] == 'find_nearby_vets'
    assert data['location_query'] == 'Indiranagar'
