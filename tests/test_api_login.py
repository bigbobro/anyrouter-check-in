import asyncio
import json

import httpx
import pytest

import checkin
from utils.config import AccountConfig, AppConfig, ProviderConfig


def _make_provider(**overrides) -> ProviderConfig:
	config = ProviderConfig(
		name='agentrouter',
		domain='https://example.com',
		sign_in_path=None,
		api_login=True,
	)
	for key, value in overrides.items():
		setattr(config, key, value)
	return config


def _patch_client(monkeypatch, handler):
	"""把 checkin 里的 httpx.Client 换成 MockTransport 版本。"""
	monkeypatch.delenv('CHECKIN_PROXY_URL', raising=False)
	transport = httpx.MockTransport(handler)
	real_client = httpx.Client
	monkeypatch.setattr(httpx, 'Client', lambda **kwargs: real_client(transport=transport, **kwargs))


def test_builtin_agentrouter_prefers_api_login(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)

	config = AppConfig.load_from_env()

	assert config.providers['agentrouter'].api_login is True
	assert config.providers['anyrouter'].api_login is False


def test_provider_api_login_can_override_builtin(monkeypatch):
	monkeypatch.setenv(
		'PROVIDERS',
		json.dumps({'agentrouter': {'domain': 'https://agentrouter.org', 'api_login': False}}),
	)

	config = AppConfig.load_from_env()

	assert config.providers['agentrouter'].api_login is False


def test_browser_fallback_enabled_by_default(monkeypatch):
	monkeypatch.delenv('CHECKIN_BROWSER_FALLBACK', raising=False)

	assert checkin.browser_fallback_enabled() is True


def test_browser_fallback_can_be_disabled(monkeypatch):
	monkeypatch.setenv('CHECKIN_BROWSER_FALLBACK', '0')

	assert checkin.browser_fallback_enabled() is False


def test_api_login_success_returns_session_cookies_and_user_id(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		assert request.url.path == '/api/user/login'
		assert request.url.params.get('turnstile') == ''
		payload = json.loads(request.content)
		assert payload == {'username': 'user@example.com', 'password': 'secret'}
		return httpx.Response(
			200,
			json={'success': True, 'message': '', 'data': {'id': 42, 'checked_in': True}},
			headers={'set-cookie': 'session=session-value; Path=/; HttpOnly'},
		)

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'secret')

	assert fallback is False
	assert result is not None
	assert result.cookies.get('session') == 'session-value'
	assert result.api_user == '42'


@pytest.mark.parametrize(('checked_in', 'confirmed'), [(True, True), (False, False), (None, False), ('false', False)])
def test_agentrouter_retains_explicit_checkin_confirmation_when_profile_returns_html(
	monkeypatch, checked_in, confirmed
):
	def handler(request: httpx.Request) -> httpx.Response:
		if request.method == 'POST' and request.url.path == '/api/user/login':
			return httpx.Response(
				200,
				json={'success': True, 'data': {'id': 42, 'checked_in': checked_in}},
				headers={'set-cookie': 'session=test-session; Path=/; HttpOnly'},
			)
		assert request.method == 'GET' and request.url.path == '/api/user/self'
		return httpx.Response(200, html='<html>Access Verification</html>')

	_patch_client(monkeypatch, handler)
	account = AccountConfig(cookies=None, provider='agentrouter', email='user@example.com', password='test-password')
	config = AppConfig(providers={'agentrouter': _make_provider()})
	success, _, profile = asyncio.run(checkin.check_in_account(account, 0, config))

	assert success is confirmed
	assert profile is not None and profile['success'] is False
	assert '账户资料接口返回网页' in profile['error']


def test_api_login_rejected_credentials_disables_browser_fallback(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		return httpx.Response(200, json={'success': False, 'message': '用户名或密码错误'})

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'wrong')

	assert result is None
	assert fallback is False


def test_api_login_waf_html_triggers_browser_fallback(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		return httpx.Response(200, text='<html>Access Verification</html>', headers={'content-type': 'text/html'})

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'secret')

	assert result is None
	assert fallback is True


def test_api_login_http_error_triggers_browser_fallback(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		return httpx.Response(403, text='Forbidden')

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'secret')

	assert result is None
	assert fallback is True


def test_api_login_turnstile_required_triggers_browser_fallback(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		return httpx.Response(200, json={'success': False, 'message': 'Turnstile 校验失败'})

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'secret')

	assert result is None
	assert fallback is True


def test_api_login_without_session_cookie_triggers_browser_fallback(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		return httpx.Response(
			200,
			json={'success': True, 'message': '', 'data': {'id': 42, 'checked_in': True}},
		)

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'secret')

	assert result is None
	assert fallback is True


def test_api_login_network_error_triggers_browser_fallback(monkeypatch):
	def handler(request: httpx.Request) -> httpx.Response:
		raise httpx.ConnectError('connection refused')

	_patch_client(monkeypatch, handler)

	result, fallback = checkin.login_via_api('AG', _make_provider(), 'user@example.com', 'secret')

	assert result is None
	assert fallback is True
