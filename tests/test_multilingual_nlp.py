import io
import json
import os
import sys
import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import app as app_mod
from extensions import db
from models import User, ChatSession, Message, TranslationCache
import multilingual_nlp as nlp


@pytest.fixture(autouse=True)
def setup_test_user():
    with app_mod.app.app_context():
        db.create_all()
        user = User.query.filter_by(username='nlp_test_user').first()
        if not user:
            user = User(username='nlp_test_user', password_hash='hash', preferred_language='Auto')
            db.session.add(user)
            db.session.commit()
        else:
            user.preferred_language = 'Auto'
            db.session.commit()
        # Clear translation cache rows between tests for determinism
        TranslationCache.query.delete()
        db.session.commit()
        nlp._mem_cache._store.clear()
        yield user.id


def test_supported_languages_registry():
    langs = nlp.get_supported_languages()
    keys = {l['key'] for l in langs}
    expected = {'English', 'Kannada', 'Hindi', 'Tamil', 'Telugu', 'Malayalam', 'Marathi'}
    assert expected.issubset(keys)
    assert len(langs) >= 7
    # Ensure speech codes & IndicTrans2 codes present for scalability
    for l in langs:
        assert l['code']
        assert l['native_name']
        assert l['speech_code']
        assert l['indictrans_code']


def test_preprocessing_and_tokenization():
    raw = "  ನನ್ನ\u200b  ನಾಯಿಗೆ   102.5°F ಜ್ವರ  ಇದೆ.\n\nದಯವಿಟ್ಟು  5 ml   ನೀರು ಕೊಡಿ!  "
    clean = nlp.preprocess_text(raw)
    assert '\u200b' not in clean
    assert '  ' not in clean
    tok = nlp.tokenize_text(clean)
    assert tok['sentence_count'] == 2
    assert tok['token_count'] >= 5


def test_automatic_language_detection_native_scripts():
    assert nlp.detect_language("My dog is not eating food today.")['language'] == 'English'
    assert nlp.detect_language("ನನ್ನ ನಾಯಿ ಊಟ ಮಾಡುತ್ತಿಲ್ಲ")['language'] == 'Kannada'
    assert nlp.detect_language("मेरा कुत्ता खाना नहीं खा रहा है")['language'] == 'Hindi'
    assert nlp.detect_language("என் நாய் சாப்பிடவில்லை")['language'] == 'Tamil'
    assert nlp.detect_language("నా కుక్క అన్నం తినడం లేదు")['language'] == 'Telugu'
    assert nlp.detect_language("എന്റെ പട്ടി ഭക്ഷണം കഴിക്കുന്നില്ല")['language'] == 'Malayalam'
    assert nlp.detect_language("माझा कुत्रा जेवण खात नाही आहे आणि त्याला खूप ताप आहे")['language'] == 'Marathi'


def test_mixed_language_detection():
    # Kannada + English code-switch
    res_kn = nlp.detect_language("ನನ್ನ dog ಗೆ fever ಇದೆ what should I do?")
    assert res_kn['language'] == 'Kannada'
    assert res_kn['is_mixed'] is True
    assert 'English' in res_kn['secondary_languages']

    # Hindi + English code-switch
    res_hi = nlp.detect_language("मेरा puppy आज food नहीं खा रहा hai please help")
    assert res_hi['language'] == 'Hindi'
    assert res_hi['is_mixed'] is True


def test_romanized_regional_language_detection():
    assert nlp.detect_language("nanna naayi oota madthilla")['language'] == 'Kannada'
    assert nlp.detect_language("nanna naayi oota madthilla")['is_romanized'] is True

    assert nlp.detect_language("mera kutta khana nahi kha raha hai")['language'] == 'Hindi'
    assert nlp.detect_language("en naai saapida maatenguthu romba dull")['language'] == 'Tamil'
    assert nlp.detect_language("naa kukka thintaledu jwaram undi")['language'] == 'Telugu'
    assert nlp.detect_language("ente patti bhakshanam kazhikkunnilla")['language'] == 'Malayalam'
    assert nlp.detect_language("majha kutra jevat nahi aahe khup taap")['language'] == 'Marathi'


def test_intent_urgency_and_medical_entity_preservation():
    emerg = nlp.analyze_intent_and_context("My dog ate chocolate and is having a seizure!")
    assert emerg['urgency'] == 'emergency'
    assert emerg['primary_intent'] == 'emergency'

    sym_kn = nlp.analyze_intent_and_context("ನನ್ನ ನಾಯಿಗೆ ಜ್ವರ ಮತ್ತು ವಾಂತಿ ಇದೆ")
    assert 'symptom_check' in sym_kn['intents']

    # Ensure dosages, drug names, URLs, phones, HTML cards survive NMT protection
    sample = (
        "Give Amoxicillin 5 ml twice daily at 102.5°F. "
        "Rabies vaccine due in 2 weeks. Call +91 9876543210 or visit https://example.com/vet"
    )
    protected, placeholders = nlp.protect_protected_spans(sample)
    assert 'Amoxicillin' not in protected
    assert '5 ml' not in protected
    assert 'https://example.com/vet' not in protected
    assert '+91 9876543210' not in protected
    restored = nlp.restore_protected_spans(protected, placeholders)
    assert restored == sample


def test_language_preference_persistence(setup_test_user):
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    # Save Kannada preference
    r_post = client.post('/api/user/language', json={'language': 'Kannada'})
    assert r_post.status_code == 200
    assert r_post.get_json()['preferred_language'] == 'Kannada'

    # Fetch preference via API
    r_get = client.get('/api/user/language')
    assert r_get.status_code == 200
    assert r_get.get_json()['preferred_language'] == 'Kannada'

    # Simulate page refresh: index.html should inject saved preference
    r_page = client.get('/')
    assert r_page.status_code == 200
    assert b'window.USER_PREFERRED_LANGUAGE = "Kannada"' in r_page.data
    assert b'id="language-select"' in r_page.data
    assert b'Kannada (\xe0\xb2\x95\xe0\xb2\xa8\xe0\xb3\x8d\xe0\xb2\xa8\xe0\xb2\xa1)' in r_page.data


def test_chat_cross_language_routing_and_overrides(monkeypatch, setup_test_user):
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    with app_mod.app.app_context():
        s = ChatSession(user_id=user_id, title='Multilingual Test')
        db.session.add(s)
        db.session.commit()
        session_id = s.id

    captured = {}

    def fake_reply(content, language='English', custom_instructions='', image_path=None, detection_info=None, intent_info=None, context_text='', enable_search=False):
        captured['language'] = language
        captured['detected'] = detection_info['language'] if detection_info else None
        fake_outputs = {
            'Kannada': 'ನಿಮ್ಮ ನಾಯಿಗೆ ಪಶುವೈದ್ಯರ ತಪಾಸಣೆ ಅಗತ್ಯವಿರಬಹುದು.',
            'Telugu': 'మీ కుక్కకు పశువైద్యుల పరీక్ష అవసరం కావచ్చు.',
            'English': 'Your dog may require veterinary attention.',
        }
        return fake_outputs.get(language, f"[{language}] {content}")

    monkeypatch.setattr(app_mod, 'generate_ai_reply', fake_reply)
    monkeypatch.setattr(app_mod, 'get_gemini_api_key', lambda: None)  # keep unit test offline/deterministic

    # 1. English input -> Kannada output (manual override)
    r1 = client.post('/api/chat', data={
        'session_id': str(session_id),
        'content': 'My dog is not eating food.',
        'language': 'Kannada',
    })
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1['nlp_metadata']['detected_language'] == 'English'
    assert d1['nlp_metadata']['response_language'] == 'Kannada'
    assert 'ನಾಯಿ' in d1['model_message']['content']

    # 2. Kannada input -> Kannada output (Auto Detect)
    r2 = client.post('/api/chat', data={
        'session_id': str(session_id),
        'content': 'ನನ್ನ ನಾಯಿ ಊಟ ಮಾಡುತ್ತಿಲ್ಲ',
        'language': 'Auto',
    })
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2['nlp_metadata']['detected_language'] == 'Kannada'
    assert d2['nlp_metadata']['response_language'] == 'Kannada'

    # 3. Hindi input -> Telugu output (manual override)
    r3 = client.post('/api/chat', data={
        'session_id': str(session_id),
        'content': 'मेरा कुत्ता खाना नहीं खा रहा है',
        'language': 'Telugu',
    })
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3['nlp_metadata']['detected_language'] == 'Hindi'
    assert d3['nlp_metadata']['response_language'] == 'Telugu'
    assert 'కుక్క' in d3['model_message']['content']

    # 4. Tamil input -> English output (manual override)
    r4 = client.post('/api/chat', data={
        'session_id': str(session_id),
        'content': 'என் நாய் சாப்பிடவில்லை',
        'language': 'English',
    })
    assert r4.status_code == 200
    d4 = r4.get_json()
    assert d4['nlp_metadata']['detected_language'] == 'Tamil'
    assert d4['nlp_metadata']['response_language'] == 'English'
    assert d4['model_message']['content'] == 'Your dog may require veterinary attention.'


def test_individual_response_translation_caching_and_fallback(monkeypatch, setup_test_user):
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    with app_mod.app.app_context():
        s = ChatSession(user_id=user_id, title='Translate Test')
        db.session.add(s)
        db.session.commit()
        m = Message(session_id=s.id, role='model', content='Your dog may require veterinary attention. Give 5 ml water.', language='English')
        db.session.add(m)
        db.session.commit()
        msg_id = m.id

    call_count = {'n': 0}

    def fake_gemini_nmt(prompt):
        call_count['n'] += 1
        # Preserve placeholder tokens verbatim
        return prompt.split('TEXT TO TRANSLATE:\n', 1)[1].replace(
            'Your dog may require veterinary attention.',
            'ನಿಮ್ಮ ನಾಯಿಗೆ ಪಶುವೈದ್ಯರ ಗಮನ ಬೇಕಾಗಬಹುದು.'
        )

    monkeypatch.setattr(app_mod, 'get_gemini_api_key', lambda: 'dummy-key')
    monkeypatch.setattr(app_mod, '_call_gemini_text', lambda prompt, image_path=None, enable_search=False: fake_gemini_nmt(prompt))

    # First call: invokes NMT provider
    r1 = client.post('/api/translate', json={'message_id': msg_id, 'target_language': 'Kannada'})
    assert r1.status_code == 200
    j1 = r1.get_json()
    assert j1['fallback_used'] is False
    assert j1['cached'] is False
    assert 'ನಿಮ್ಮ ನಾಯಿಗೆ' in j1['translated_text']
    assert '5 ml' in j1['translated_text']  # dosage preserved verbatim
    assert call_count['n'] == 1

    # Second call: served from cache (no extra NMT call!)
    r2 = client.post('/api/translate', json={'message_id': msg_id, 'target_language': 'Kannada'})
    assert r2.status_code == 200
    j2 = r2.get_json()
    assert j2['cached'] is True
    assert call_count['n'] == 1

    # Ensure original message in DB was NOT overwritten
    with app_mod.app.app_context():
        reloaded = Message.query.get(msg_id)
        assert reloaded.content == 'Your dog may require veterinary attention. Give 5 ml water.'

    # Test translation failure fallback
    monkeypatch.setattr(app_mod, '_call_gemini_text', lambda *a, **kw: (_ for _ in ()).throw(RuntimeError('API down')))
    monkeypatch.setattr(nlp, '_translate_with_deep_translator', lambda *a, **kw: None)

    r_fail = client.post('/api/translate', json={'message_id': msg_id, 'target_language': 'Malayalam'})
    assert r_fail.status_code == 200
    j_fail = r_fail.get_json()
    assert j_fail['fallback_used'] is True
    assert j_fail['warning'] is not None
    assert j_fail['translated_text'] == 'Your dog may require veterinary attention. Give 5 ml water.'


def test_multilingual_voice_transcription(monkeypatch, setup_test_user):
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    class FakeResp:
        text = 'ನನ್ನ ನಾಯಿ ಊಟ ಮಾಡುತ್ತಿಲ್ಲ'

    class FakeModel:
        def generate_content(self, parts):
            return FakeResp()

    monkeypatch.setattr(app_mod, 'get_gemini_api_key', lambda: 'dummy-key')
    monkeypatch.setattr(app_mod.genai, 'GenerativeModel', lambda *_a, **_kw: FakeModel())

    audio = io.BytesIO(b'fake-audio-bytes')
    resp = client.post(
        '/api/transcribe',
        data={'audio': (audio, 'voice.webm'), 'language': 'Auto'},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['detected_language'] == 'Kannada'
    assert data['speech_code'] == 'kn-IN'
    assert 'ನಾಯಿ' in data['transcript']


def test_scan_multilingual_with_disclaimer(monkeypatch, setup_test_user):
    from PIL import Image
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    fake_json = json.dumps({
        'observations': [{'label': 'ಚರ್ಮದ ಕೆಂಪು', 'confidence': 0.82, 'description': 'ಸೌಮ್ಯ ಕೆಂಪು ಕಂಡುಬಂದಿದೆ.'}],
        'severity': 'medium',
        'recommended_action': 'ಪಶುವೈದ್ಯರನ್ನು ಸಂಪರ್ಕಿಸಿ.',
        'confidence_overall': 0.8,
        'tags': ['ಚರ್ಮ', 'ತಪಾಸಣೆ'],
    }, ensure_ascii=False)

    class FakeResp:
        text = fake_json

    class FakeModel:
        def generate_content(self, parts):
            return FakeResp()

    monkeypatch.setattr(app_mod, 'get_gemini_api_key', lambda: 'dummy-key')
    monkeypatch.setattr(app_mod.genai, 'GenerativeModel', lambda *_a, **_kw: FakeModel())
    monkeypatch.setattr(app_mod, 'run_translation', lambda text, target_lang, source_lang='Auto', protect_entities=True: {
        'translated_text': 'ಇದು ದೃಢೀಕೃತ ವೈದ್ಯಕೀಯ ರೋಗನಿರ್ಣಯವಲ್ಲ.',
        'fallback_used': False,
    })

    bio = io.BytesIO()
    Image.new('RGB', (20, 20), (200, 100, 100)).save(bio, format='JPEG')
    bio.seek(0)

    resp = client.post(
        '/api/scan',
        data={'image': (bio, 'paw.jpg'), 'language': 'Kannada'},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['language'] == 'Kannada'
    assert data['scan_analysis']['observations'][0]['label'] == 'ಚರ್ಮದ ಕೆಂಪು'
    assert data['scan_analysis']['disclaimer'] == 'ಇದು ದೃಢೀಕೃತ ವೈದ್ಯಕೀಯ ರೋಗನಿರ್ಣಯವಲ್ಲ.'


def test_nearby_vets_multilingual_preserves_hospital_details(monkeypatch, setup_test_user):
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    sample_hospitals = [
        {
            'name': 'Bangalore Pet Hospital',
            'address': '42 MG Road, Bengaluru',
            'phone': '+91 80 12345678',
            'lat': 12.9716,
            'lng': 77.5946,
            'distance_km': 1.2,
            'directions_url': 'https://www.google.com/maps/dir/?api=1&destination=12.9716,77.5946',
            'maps_url': 'https://www.google.com/maps/search/?api=1&query=Bangalore+Pet+Hospital',
        }
    ]
    monkeypatch.setattr(app_mod, 'get_nearby_hospitals', lambda lat, lon: sample_hospitals)
    monkeypatch.setattr(app_mod, 'run_translation', lambda text, target_lang, source_lang='Auto', protect_entities=True: {
        'translated_text': f'[KN] {text}',
        'fallback_used': False,
    })

    resp = client.get('/api/nearby-vets?lat=12.9716&lon=77.5946&language=Kannada')
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['language'] == 'Kannada'
    assert data['emergency_instructions'].startswith('[KN]')
    assert data['guidance'].startswith('[KN]')
    # Hospital name, address, phone, and Google Maps links MUST be preserved verbatim
    h = data['nearby_hospitals'][0]
    assert h['name'] == 'Bangalore Pet Hospital'
    assert h['address'] == '42 MG Road, Bengaluru'
    assert h['phone'] == '+91 80 12345678'
    assert h['maps_url'] == 'https://www.google.com/maps/search/?api=1&query=Bangalore+Pet+Hospital'


def test_nlp_detect_endpoint(setup_test_user):
    user_id = setup_test_user
    client = app_mod.app.test_client()
    with client.session_transaction() as sess:
        sess['user_id'] = user_id

    resp = client.post('/api/nlp/detect', json={'text': 'nanna naayi oota madthilla', 'use_ai': False})
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['detection']['language'] == 'Kannada'
    assert data['detection']['is_romanized'] is True
    assert 'symptom_check' in data['intent']['intents']
    assert data['tokenization']['token_count'] == 4
