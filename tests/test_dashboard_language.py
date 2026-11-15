"""Dashboard localization and white-canvas regression checks (no browser required).

These are intentionally dependency-light; browser smoke checks cover dynamic route
rendering, language switching, and responsive layout during UI development.
"""
from html.parser import HTMLParser
from pathlib import Path
import re

DASHBOARD = Path(__file__).resolve().parents[1] / 'app' / 'static' / 'index.html'


class TranslationElements(HTMLParser):
    def __init__(self):
        super().__init__()
        self.attrs = []

    def handle_starttag(self, tag, attrs):
        self.attrs.append((tag, dict(attrs)))


def _source():
    return DASHBOARD.read_text(encoding='utf-8')


def test_white_background_and_explicit_language_controls():
    html = _source()
    parser = TranslationElements()
    parser.feed(html)
    lang_buttons = {
        attrs.get('data-lang'): attrs
        for tag, attrs in parser.attrs
        if tag == 'button' and attrs.get('data-lang') in ('de', 'en')
    }
    assert set(lang_buttons) == {'de', 'en'}
    assert lang_buttons['de']['aria-pressed'] == 'true'
    assert lang_buttons['en']['aria-pressed'] == 'false'
    assert 'background:#fff!important' in html
    assert 'id="map"' in html


def test_every_declared_translation_key_has_both_languages():
    html = _source()
    parser = TranslationElements()
    parser.feed(html)
    keys = set()
    for _, attrs in parser.attrs:
        for attribute in ('data-i18n', 'data-i18n-title',
                          'data-i18n-placeholder', 'data-i18n-aria'):
            if attrs.get(attribute):
                keys.add(attrs[attribute])
    js = html.split('<script>\n', 1)[1].split('</script>', 1)[0]
    match = re.search(r'const dict=\{de:\{(.*?)\},en:\{(.*?)\}\};', js, re.S)
    assert match, 'German and English dictionaries must be present'
    for locale in match.groups():
        for key in keys:
            assert re.search(r'(?<![\w])' + re.escape(key) + r':', locale), key


def test_language_switch_is_explicit_and_rerenders_dynamic_results():
    html = _source()
    assert "$('langDe').addEventListener('click',()=>setLanguage('de'))" in html
    assert "$('langEn').addEventListener('click',()=>setLanguage('en'))" in html
    assert "document.documentElement.lang=lang" in html
    assert "localStorage.setItem('routepilot_language',lang)" in html
    assert 'if(result)showResult()' in html
    assert "tr('orderID')" in html
    assert "tr('warningsLabel')" in html
    assert "tr('matrixOsrm')" in html
    assert "tr('matrixFallback')" in html
