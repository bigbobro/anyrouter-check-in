import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import checkin
from utils.config import AccountConfig, AppConfig, ProviderConfig, load_accounts_config


def test_builtin_anyrouter_uses_checkin_endpoint(monkeypatch):
	monkeypatch.delenv('PROVIDERS', raising=False)

	config = AppConfig.load_from_env()

	assert config.providers['anyrouter'].sign_in_path == '/api/user/checkin'


def test_loads_mixed_account_configuration(monkeypatch):
	monkeypatch.setenv(
		'ANYROUTER_ACCOUNTS',
		json.dumps(
			[
				{'name': 'token-a', 'provider': 'anyrouter', 'token': 'pat_test_a'},
				{'name': 'token-b', 'token': 'pat_test_b'},
				{'name': 'password-a', 'provider': 'agentrouter', 'email': 'a@example.com', 'password': '<password>'},
				{'name': 'password-b', 'provider': 'agentrouter', 'email': 'b@example.com', 'password': '<password>'},
			]
		),
	)

	accounts = load_accounts_config()

	assert accounts is not None
	assert len(accounts) == 4
	assert [account.provider for account in accounts] == ['anyrouter', 'anyrouter', 'agentrouter', 'agentrouter']
	assert [account.token for account in accounts[:2]] == ['pat_test_a', 'pat_test_b']
	assert all(account.api_user is None and account.cookies is None for account in accounts[:2])
	assert all(account.has_login_credentials() and account.token is None for account in accounts[2:])
	assert 'pat_test_a' not in repr(accounts[0])


@pytest.mark.parametrize('token', [42, '', 'pat_bad\nvalue'])
def test_rejects_invalid_token_without_logging_it(monkeypatch, capsys, token):
	monkeypatch.setenv('ANYROUTER_ACCOUNTS', json.dumps([{'token': token}]))
	assert load_accounts_config() is None
	assert capsys.readouterr().out == 'ERROR: Account 1 token must be a nonempty string without whitespace\n'


@pytest.mark.parametrize(
	('domain', 'sign_in_path'),
	[
		('http://custom.example.com', '/api/user/checkin'),
		('https://someone@custom.example.com', '/api/user/checkin'),
		('https://custom.example.com', '/api/user/sign_in'),
	],
)
def test_pat_requires_https_and_new_api_endpoint(monkeypatch, domain, sign_in_path):
	def unexpected_client(**kwargs):
		pytest.fail('an invalid provider must be rejected before opening an HTTP client')

	monkeypatch.setattr(checkin.httpx, 'Client', unexpected_client)
	provider = ProviderConfig(name='custom', domain=domain, sign_in_path=sign_in_path)
	account = AccountConfig(cookies=None, provider='custom', token='pat_test')
	assert checkin.run_check_in_requests({}, account, 'token-account', provider) == (False, None, None)


def test_provider_defaults_keep_legacy_custom_and_explicit_paths(monkeypatch):
	monkeypatch.setenv(
		'PROVIDERS',
		json.dumps(
			{
				'legacy': {'domain': 'https://legacy.example.com'},
				'explicit': {'domain': 'https://explicit.example.com', 'sign_in_path': '/custom'},
				'manual_disabled': {'domain': 'https://automatic.example.com', 'sign_in_path': None},
			}
		),
	)
	providers = AppConfig.load_from_env().providers
	assert providers['legacy'].sign_in_path == '/api/user/sign_in'
	assert providers['explicit'].sign_in_path == '/custom'
	assert providers['manual_disabled'].sign_in_path is None
	assert providers['anyrouter'].sign_in_path == '/api/user/checkin'
	assert providers['agentrouter'].sign_in_path is None
	assert ProviderConfig(name='legacy', domain='https://legacy.example.com').sign_in_path == '/api/user/sign_in'


@pytest.mark.parametrize(
	('scenario', 'state', 'requests_expected'),
	[
		('award', 'awarded', ['profile', 'status', 'submit', 'profile']),
		('already', 'already_checked', ['profile', 'status']),
		('preflight_html', 'failed', ['profile', 'status']),
		('disabled', 'failed', ['profile', 'status']),
		('scope_denied', 'failed', ['profile', 'status']),
		('login_redirect', 'failed', ['profile', 'status']),
		('profile_denied', 'failed', ['profile']),
		('profile_html', 'failed', ['profile']),
		('read_timeout', 'confirmed', ['profile', 'status', 'submit', 'status', 'profile']),
		('concurrent_checkin', 'confirmed', ['profile', 'status', 'submit', 'status', 'profile']),
		('submit_html', 'failed', ['profile', 'status', 'submit', 'status']),
		('invalid_award', 'failed', ['profile', 'status', 'submit', 'status']),
		('human_verification', 'failed', ['profile', 'status', 'submit']),
	],
)
def test_new_api_pat_via_account_entry_point(monkeypatch, scenario, state, requests_expected):
	monkeypatch.delenv('CHECKIN_PROXY_URL', raising=False)
	monkeypatch.delenv('PROVIDERS', raising=False)
	account = AccountConfig(cookies=None, provider='anyrouter', api_user='old-user-id', token='pat_test')
	requests: list[str] = []

	async def unexpected_browser(*args, **kwargs):
		pytest.fail('PAT requests must use the documented API directly')

	def respond(request: httpx.Request):
		assert request.url.host == 'anyrouter.top'
		assert request.headers['Authorization'] == 'Bearer pat_test'
		assert request.headers['Accept'] == 'application/json'
		assert 'Cookie' not in request.headers
		assert 'New-Api-User' not in request.headers
		if request.url.path == '/api/user/self':
			requests.append('profile')
			if scenario == 'profile_denied':
				return httpx.Response(401)
			if scenario == 'profile_html':
				return httpx.Response(200, headers={'Content-Type': 'text/html'}, text='<html>secret body</html>')
			return httpx.Response(200, json={'success': True, 'data': {'quota': 0, 'used_quota': 0}})

		assert request.url.path == '/api/user/checkin'
		if request.method == 'POST':
			requests.append('submit')
			if scenario == 'submit_html':
				return httpx.Response(200, headers={'Content-Type': 'text/html'}, text='<html>success</html>')
			if scenario == 'read_timeout':
				raise httpx.ReadTimeout('lost response', request=request)
			if scenario == 'concurrent_checkin':
				return httpx.Response(200, json={'success': False, 'message': 'Already checked in today'})
			if scenario == 'invalid_award':
				return httpx.Response(200, json={'success': True, 'data': {'quota_awarded': True}})
			if scenario == 'human_verification':
				return httpx.Response(200, json={'success': False, 'message': 'Turnstile token is empty'})
			return httpx.Response(
				200, json={'success': True, 'data': {'checkin_date': '2026-12-08', 'quota_awarded': 500000}}
			)

		requests.append('status')
		if scenario == 'preflight_html':
			return httpx.Response(200, headers={'Content-Type': 'text/html'}, text='<html>secret body</html>')
		if scenario == 'disabled':
			return httpx.Response(200, json={'success': False, 'message': 'Check-in feature is not enabled'})
		if scenario == 'scope_denied':
			return httpx.Response(403, json={'success': False, 'code': 'ACCESS_TOKEN_SCOPE_DENIED'})
		if scenario == 'login_redirect':
			return httpx.Response(302, headers={'Location': '/login'})
		checked = scenario == 'already' or (scenario in ('read_timeout', 'concurrent_checkin') and 'submit' in requests)
		return httpx.Response(
			200, json={'success': True, 'data': {'enabled': True, 'stats': {'checked_in_today': checked}}}
		)

	client = httpx.Client(transport=httpx.MockTransport(respond))
	monkeypatch.setattr(checkin.httpx, 'Client', lambda **kwargs: client)
	monkeypatch.setattr(checkin, 'prepare_cookies', unexpected_browser)
	monkeypatch.setattr(checkin, 'login_with_credentials', unexpected_browser)

	success, _, after = asyncio.run(checkin.check_in_account(account, 0, AppConfig.load_from_env()))

	assert success is (state != 'failed')
	assert after['new_api_checkin'].state == state
	assert 'secret body' not in after['new_api_checkin'].message
	assert requests == requests_expected
