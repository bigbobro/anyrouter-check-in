"""浏览器登录辅助函数"""

from __future__ import annotations

import asyncio
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from cloakbrowser.human.config import resolve_config
from cloakbrowser.human.mouse_async import async_human_move
from playwright.async_api import TimeoutError as BrowserTimeout
from playwright.async_api import async_playwright

from utils.debug import debug_print, is_debug_enabled
from utils.newapi import NEW_API_AUTH_REFRESH_PATH, NEW_API_REFRESH_COOKIE_NAME
from utils.popups import dismiss_popups, setup_popup_guard
from utils.proxy import get_playwright_proxy, get_proxy_server

if TYPE_CHECKING:
	from playwright.async_api import BrowserContext, Locator, Page, Response

EMAIL_LOGIN_BUTTON_NAMES = (
	re.compile(r'邮箱或用户名'),
	re.compile(r'使用.*邮箱'),
	re.compile(r'Email or Username', re.I),
	re.compile(r'Sign in with Email', re.I),
	re.compile(r'Sign in with Email or Username', re.I),
)
EMAIL_LOGIN_ENTRY_SELECTORS = (
	'.semi-card button:has(.semi-icon-mail):not(form.semi-form button)',
	'.semi-card button:has([aria-label="mail"]):not(form.semi-form button)',
	'.semi-card button.semi-button-primary:has(.semi-icon-mail)',
	'button:has(.semi-icon-mail):not(form.semi-form button)',
)
LOGIN_PAGE_READY_SELECTORS = (
	'.semi-card button:has(.semi-icon-mail)',
	'.semi-card',
	'button:has(.semi-icon-mail)',
	'input[name="username"]',
	'form button[type="submit"]',
)
LOGIN_FORM_SELECTOR = 'form.semi-form'
USERNAME_SELECTORS = ('#username', 'input[name="username"]', 'input[name="email"]', 'input[type="email"]')
PASSWORD_SELECTORS = ('#password', 'input[name="password"]', 'input[type="password"]')  # nosec B105
SUBMIT_SELECTORS = (
	f'{LOGIN_FORM_SELECTOR} button[type="submit"]',
	'button[type="submit"]',
)
SESSION_COOKIE_NAMES = ('session', NEW_API_REFRESH_COOKIE_NAME, 'new_api_has_session')
USER_SELF_API_SUFFIX = '/api/user/self'
AUTH_LOGIN_API_SUFFIX = '/api/user/login'
CONSOLE_PATHS = ('/console', '/dashboard')
DEFAULT_SCREENSHOT_DIR = 'checkin_screenshots'
DEFAULT_TIMEOUT_MS = 60_000
_pending_notify_screenshots: list[Path] = []
FORM_ACTION_TIMEOUT_MS = 15_000
EMAIL_TAB_TIMEOUT_MS = 8_000
WAF_READY_TIMEOUT_MS = 30_000
SESSION_WAIT_TIMEOUT_MS = 45_000

SLIDER_HANDLE_SELECTORS = (
	'#nc_1_n1z',
	'span.btn_slide',
	'.nc-container .btn_slide',
	'span[id*="_n1z"]',
	'div.nc_scale span.btn_slide',
	'.nc_iconfont.btn_slide',
	'#nc_2_n1z',
	'[aria-label*="slide" i]',
	'[class*="slide_btn" i]',
	'div[id*="nc_"] span.btn_slide',
)
SLIDER_TRACK_SELECTORS = (
	'#nc_1__scale_text',
	'.nc_scale',
	'div.nc_scale',
	'div[id*="_scale"]',
	'#nc_1_wrapper',
	'.nc-container',
	'#nocaptcha',
)
SLIDER_REFRESH_SELECTORS = (
	'#aliyunCaptcha-refresh',
	'.aliyunCaptcha-refresh',
	'.aliyunCaptcha-sliding-refresh',
	'.aliyunCaptcha-sliding-error',
	'.aliyunCaptcha-btn-refresh',
	'[class*="sliding-error"]',
	'[class*="sliding-refresh"]',
	'#nc_1_refresh1',
	'.nc_scale .errloading a',
	'a[href*="javascript:noCaptcha"]',
	'span.nc_iconfont.icon_refresh',
	'.errloading',
)

_VISIBLE_CHECK_JS = """
	const isVisible = (el) => {
		if (!el || !el.isConnected) return false;
		const style = window.getComputedStyle(el);
		if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
			return false;
		}
		const rect = el.getBoundingClientRect();
		return rect.width > 0 && rect.height > 0;
	};
	const countVisible = (selector) => [...document.querySelectorAll(selector)].filter(isVisible).length;
"""

_SITE_READY_JS = f"""() => {{
{_VISIBLE_CHECK_JS}
	const text = document.body?.innerText || '';
	const title = document.title || '';
	const blocked = /Verification|Access Verification|请进行验证|为了更好的访问体验|访问受限|Access denied|verify you are human|Please slide to verify/i.test(text) || /Verification/i.test(title);
	if (blocked) return false;
	const wafBlockers = document.querySelector(
		'iframe[src*="captcha"], iframe[src*="verify"], iframe[src*="slide"], .nc-container, #nocaptcha'
	);
	if (wafBlockers) {{
		const rect = wafBlockers.getBoundingClientRect?.();
		if (rect && rect.width > 0 && rect.height > 0) return false;
	}}
	if (/\\/(login|sign-in|signin)/.test(location.pathname)) {{
		return (
			countVisible('.semi-card') > 0 ||
			countVisible('#username') > 0 ||
			countVisible('input[name="username"]') > 0 ||
			countVisible('button') >= 2
		);
	}}
	return countVisible('a') > 0 || countVisible('button') > 0;
}}"""

_LOGIN_SHELL_READY_JS = f"""() => {{
{_VISIBLE_CHECK_JS}
	const text = document.body?.innerText || '';
	const title = document.title || '';
	const blocked = /Verification|Access Verification|请进行验证|为了更好的访问体验|访问受限|Access denied|verify you are human|Please slide to verify/i.test(text) || /Verification/i.test(title);
	if (blocked) return false;
	return (
		countVisible('.semi-card') > 0 ||
		countVisible('#username') > 0 ||
		countVisible('input[name="username"]') > 0 ||
		countVisible('button') >= 2
	);
}}"""

_OPEN_EMAIL_FORM_JS = """() => {
	const isVisible = (el) => {
		if (!el || !el.isConnected) return false;
		const style = window.getComputedStyle(el);
		if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
			return false;
		}
		const rect = el.getBoundingClientRect();
		return rect.width > 0 && rect.height > 0;
	};

	const inDialog = (el) => !!el?.closest('[role="dialog"][aria-modal="true"], .semi-modal-content[role="dialog"]');

	const usernameSelectors = ['#username', 'input[name="username"]', 'input[name="email"]', 'input[type="email"]'];
	const findUsername = () => {
		for (const selector of usernameSelectors) {
			const el = document.querySelector(selector);
			if (isVisible(el)) return el;
		}
		return null;
	};

	if (findUsername()) return true;

	const entrySelectors = [
		'.semi-card button:has(.semi-icon-mail)',
		'.semi-card button:has([aria-label="mail"])',
	];
	for (const selector of entrySelectors) {
		for (const btn of document.querySelectorAll(selector)) {
			if (!isVisible(btn) || inDialog(btn) || btn.closest('form.semi-form')) continue;
			btn.click();
			if (findUsername()) return true;
		}
	}

	for (const btn of document.querySelectorAll('.semi-card button')) {
		if (!isVisible(btn) || inDialog(btn) || btn.closest('form.semi-form')) continue;
		const t = (btn.innerText || '').toLowerCase();
		if (t.includes('email') || t.includes('username') || t.includes('邮箱') || t.includes('用户名') || t.includes('sign in with email')) {
			btn.click();
			if (findUsername()) return true;
		}
	}

	for (const tab of document.querySelectorAll('.semi-card .semi-tabs-tab')) {
		if (!isVisible(tab) || inDialog(tab)) continue;
		tab.click();
		if (findUsername()) return true;
	}

	return !!findUsername();
}"""


@dataclass(frozen=True)
class BrowserLoginResult:
	cookies: dict[str, str]
	api_user: str | None = None
	access_token: str | None = None
	checkin_confirmed: bool = False


@dataclass(frozen=True)
class BrowserLoginSettings:
	headless: bool
	humanize: bool
	wait_timeout_ms: int
	profile_dir: Path
	cloakbrowser_binary_path: str | None
	persist_profile: bool


def _env_bool(name: str, default: bool) -> bool:
	raw = os.getenv(name)
	if raw is None:
		return default
	return raw.strip().lower() in {'1', 'true', 'yes', 'on'}


def load_browser_login_settings(
	account_name: str, provider: str, *, persist_profile: bool = True
) -> BrowserLoginSettings:
	profile_base = Path(os.getenv('CHECKIN_BROWSER_PROFILE_DIR', '.browser_profiles'))
	profile_dir = profile_base / provider / account_name
	humanize = _env_bool('CHECKIN_HUMANIZE', True)
	if provider == 'agentrouter':
		humanize = _env_bool('CHECKIN_HUMANIZE_AGENTROUTER', humanize)
	return BrowserLoginSettings(
		headless=_env_bool('CHECKIN_HEADLESS', True),
		humanize=humanize,
		wait_timeout_ms=int(os.getenv('CHECKIN_WAIT_TIMEOUT_MS', str(DEFAULT_TIMEOUT_MS))),
		profile_dir=profile_dir,
		cloakbrowser_binary_path=os.getenv('CLOAKBROWSER_BINARY_PATH', '').strip() or None,
		persist_profile=persist_profile,
	)


def _ensure_binary_path(settings: BrowserLoginSettings) -> None:
	if settings.cloakbrowser_binary_path:
		os.environ['CLOAKBROWSER_BINARY_PATH'] = settings.cloakbrowser_binary_path


class _EphemeralBrowserContext:
	def __init__(self, context: BrowserContext, browser) -> None:
		self._context = context
		self._browser = browser

	def __getattr__(self, name: str):
		return getattr(self._context, name)

	async def close(self, *args, **kwargs) -> None:
		try:
			await self._context.close(*args, **kwargs)
		finally:
			await self._browser.close()


async def launch_login_context(settings: BrowserLoginSettings, *, use_proxy: bool = False) -> BrowserContext:
	_ensure_binary_path(settings)

	launch_kwargs: dict = {
		'headless': settings.headless,
		'humanize': settings.humanize,
		'viewport': {'width': 1920, 'height': 1080},
	}
	if settings.humanize:
		launch_kwargs['human_preset'] = 'careful'

	proxy = get_playwright_proxy(use_proxy=use_proxy)
	if proxy:
		launch_kwargs['proxy'] = proxy
		if is_debug_enabled():
			print(f'[INFO] Browser proxy enabled: {proxy["server"]}')
		else:
			print('[INFO] Browser proxy enabled')
	elif use_proxy:
		print('[WARN] Provider requires proxy but CHECKIN_PROXY_URL is not set')

	if settings.persist_profile:
		from cloakbrowser import launch_persistent_context_async

		settings.profile_dir.mkdir(parents=True, exist_ok=True)
		return await launch_persistent_context_async(str(settings.profile_dir), **launch_kwargs)

	from cloakbrowser import launch_async

	context_kwargs = {'viewport': launch_kwargs.pop('viewport')}
	browser = await launch_async(**launch_kwargs)
	context = await browser.new_context(**context_kwargs)
	return _EphemeralBrowserContext(context, browser)


def get_screenshot_dir() -> Path:
	return Path(os.getenv('CHECKIN_SCREENSHOT_DIR', DEFAULT_SCREENSHOT_DIR))


def _sanitize_screenshot_part(value: str) -> str:
	cleaned = re.sub(r'[^\w.-]+', '_', value.strip())
	return cleaned or 'unknown'


async def save_login_screenshot(
	page: Page,
	provider: str,
	account_name: str,
	label: str,
) -> Path | None:
	if not is_debug_enabled():
		return None

	screenshot_dir = get_screenshot_dir()
	screenshot_dir.mkdir(parents=True, exist_ok=True)
	timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
	filename = (
		f'{_sanitize_screenshot_part(provider)}_{_sanitize_screenshot_part(account_name)}'
		f'_{timestamp}_{_sanitize_screenshot_part(label)}.png'
	)
	path = screenshot_dir / filename
	try:
		await page.screenshot(path=str(path), full_page=True, timeout=15_000)
		_pending_notify_screenshots.append(path)
		print(f'[INFO] Screenshot saved: {path}')
		return path
	except Exception as exc:
		print(f'[WARN] Failed to save screenshot ({label}): {exc}')
		return None


def take_pending_screenshots() -> list[Path]:
	"""取出待推送的登录截图列表并清空缓存。"""
	paths = list(_pending_notify_screenshots)
	_pending_notify_screenshots.clear()
	return paths


_FIND_SLIDER_JS = """() => {
	const isVisible = (el) => {
		if (!el || !el.isConnected) return false;
		const style = window.getComputedStyle(el);
		if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
			return false;
		}
		const rect = el.getBoundingClientRect();
		return rect.width > 0 && rect.height > 0;
	};

	const text = document.body?.innerText || '';
	const title = document.title || '';
	const isWafPage = /Verification|Access Verification|请进行验证|为了更好的访问体验|Please slide to verify/i.test(text) || /Verification/i.test(title);

	const selectors = [
		'#nc_1_n1z',
		'.btn_slide',
		'[id*="_n1z"]',
		'[id*="n1z"]',
		'[class*="btn_slide"]',
		'[class*="btn_warn"]',
		'[class*="btn_ok"]',
		'.nc_iconfont.btn_slide',
		'span.nc_iconfont',
		'div.nc_scale span',
		'div.nc_scale div',
		'.nc-container .btn_slide',
		'#nocaptcha .btn_slide',
		'[aria-label*="slide" i]',
		'[class*="slide_btn" i]',
		'[class*="slider" i]',
	];

	let handleEl = null;
	for (const s of selectors) {
		for (const el of document.querySelectorAll(s)) {
			if (isVisible(el)) {
				handleEl = el;
				break;
			}
		}
		if (handleEl) break;
	}

	if (!handleEl && isWafPage) {
		for (const el of document.querySelectorAll('div, span, i, a, p')) {
			if (!isVisible(el)) continue;
			const rect = el.getBoundingClientRect();
			const style = window.getComputedStyle(el);
			if (rect.width >= 20 && rect.width <= 90 && rect.height >= 20 && rect.height <= 90 && rect.top > 0) {
				const isDraggable = style.cursor === 'move' || style.cursor === 'pointer' ||
					el.className.toLowerCase().includes('btn') ||
					el.className.toLowerCase().includes('slide') ||
					el.id.toLowerCase().includes('n1z');
				if (isDraggable) {
					handleEl = el;
					break;
				}
			}
		}
	}

	if (!handleEl) {
		return { isWafPage, found: false };
	}

	const hRect = handleEl.getBoundingClientRect();

	let trackEl = null;
	const trackSelectors = [
		'#aliyunCaptcha-sliding-track',
		'.aliyunCaptcha-sliding-track',
		'#aliyunCaptcha-sliding-bar',
		'#nc_1__scale_text',
		'.nc_scale',
		'div.nc_scale',
		'div[id*="_scale"]',
		'#aliyunCaptcha-sliding',
		'.aliyunCaptcha-sliding-container',
		'.aliyunCaptcha-sliding-panel',
		'#nc_1_wrapper',
		'.nc-container',
		'#nocaptcha',
	];
	for (const ts of trackSelectors) {
		const t = document.querySelector(ts);
		if (t && isVisible(t)) {
			const r = t.getBoundingClientRect();
			if (r.width >= 180 && r.width <= 400 && r.height >= 20 && r.height <= 80) {
				trackEl = t;
				break;
			}
		}
	}

	if (!trackEl) {
		let p = handleEl.parentElement;
		while (p && p !== document.body) {
			const pRect = p.getBoundingClientRect();
			if (pRect.width >= 180 && pRect.width <= 400 && pRect.height >= 20 && pRect.height <= 80) {
				trackEl = p;
				break;
			}
			p = p.parentElement;
		}
	}

	const tRect = trackEl ? trackEl.getBoundingClientRect() : null;
	let maxDistance = 255;
	if (tRect && tRect.width >= 180 && tRect.width <= 400) {
		maxDistance = Math.round((tRect.x + tRect.width) - (hRect.x + hRect.width));
	}
	maxDistance = Math.min(Math.max(maxDistance, 190), 340);

	return {
		isWafPage: true,
		found: true,
		handle: {
			x: hRect.x,
			y: hRect.y,
			width: hRect.width,
			height: hRect.height,
		},
		track: tRect ? {
			x: tRect.x,
			y: tRect.y,
			width: tRect.width,
			height: tRect.height,
		} : null,
		maxDistance,
		tag: handleEl.tagName,
		className: handleEl.className,
		id: handleEl.id,
	};
}"""


async def solve_waf_slider(page: Page, max_retries: int = 3) -> bool:
	"""检测并尝试通过阿里云 WAF / Access Verification 等滑块人机验证。"""
	for attempt in range(max_retries):
		slider_info = None
		slider_frame = None

		for frame in page.frames:
			try:
				info = await frame.evaluate(_FIND_SLIDER_JS)
				if info and info.get('found'):
					slider_info = info
					slider_frame = frame
					break
			except Exception:  # nosec B112
				continue

		if not slider_info:
			is_waf = False
			for frame in page.frames:
				try:
					info = await frame.evaluate(_FIND_SLIDER_JS)
					if info and info.get('isWafPage'):
						is_waf = True
						break
				except Exception:  # nosec B112
					continue

			if not is_waf:
				return False

			await asyncio.sleep(1.5)
			for frame in page.frames:
				try:
					info = await frame.evaluate(_FIND_SLIDER_JS)
					if info and info.get('found'):
						slider_info = info
						slider_frame = frame
						break
				except Exception:  # nosec B112
					continue

			if not slider_info:
				return False

		h = slider_info['handle']
		t = slider_info.get('track')
		handle_width = h.get('width', 40.0)
		if slider_info.get('maxDistance'):
			distance = float(slider_info['maxDistance'])
		elif t and t.get('width') and 150.0 <= t['width'] <= 450.0:
			distance = max(t['width'] - handle_width, 240.0)
		else:
			distance = 260.0

		track_width = t['width'] if t and t.get('width') else distance + handle_width

		start_x = h['x'] + handle_width / 2
		start_y = h['y'] + h['height'] / 2

		print(
			f'[WAF] Found slider handle <{slider_info.get("tag")} id="{slider_info.get("id")}" '
			f'class="{slider_info.get("className")}"> at ({start_x:.1f}, {start_y:.1f}), '
			f'track width {track_width:.1f}px (attempt {attempt + 1}/{max_retries}), dragging {distance:.1f}px...'
		)

		try:
			# 从随机起点沿贝塞尔曲线接近手柄，模拟真人移动鼠标
			cfg = resolve_config('careful')
			pre_x = max(10.0, start_x - random.uniform(150, 500))
			pre_y = max(10.0, start_y + random.uniform(-150, 150))
			await page.mouse.move(pre_x, pre_y)
			await asyncio.sleep(random.uniform(0.3, 0.8))
			await async_human_move(page.mouse, pre_x, pre_y, start_x, start_y, cfg)
			await asyncio.sleep(random.uniform(0.15, 0.35))

			# 按住后拖满全程并稍微过冲（轨道末端会被 DOM 钳位）
			await page.mouse.down()
			await asyncio.sleep(random.uniform(0.1, 0.25))
			target = distance + random.uniform(3, 8)
			await async_human_move(page.mouse, start_x, start_y, start_x + target, start_y, cfg)
			await asyncio.sleep(random.uniform(0.4, 0.8))
			await page.mouse.up()

			await asyncio.sleep(3)

			passed = await page.evaluate("""() => {
				const text = document.body?.innerText || '';
				const title = document.title || '';
				const isWaf = /Verification|Access Verification|请进行验证|为了更好的访问体验|Please slide to verify/i.test(text) || /Verification/i.test(title);
				if (isWaf) {
					const ok = document.querySelector('.nc_iconfont.icon_ok, .nc-lang-cnt, .nc_ok, .aliyunCaptcha-sliding-success, [class*="sliding-success"], [class*="icon_ok"]');
					return !!ok;
				}
				return true;
			}""")

			if passed:
				print(
					f'[WAF] Access Verification slider solved successfully (attempt {attempt + 1}), waiting for page transition...'
				)
				try:
					await page.wait_for_load_state('domcontentloaded', timeout=10_000)
				except Exception:  # nosec B110
					pass
				await asyncio.sleep(3)
				# WAF 通过后页面会自动 reload 原地址，SPA 资源经代理加载较慢，多等一会
				await _wait_for_optional_load_state(page, 'networkidle', 30_000)
				return True

			refreshed = False
			for frame in page.frames:
				try:
					clicked = await frame.evaluate("""() => {
						const err = document.querySelector('.aliyunCaptcha-sliding-error, [class*="sliding-error"], [class*="refresh"], #aliyunCaptcha-refresh, #nc_1_refresh1');
						if (err) {
							err.click();
							return true;
						}
						for (const el of document.querySelectorAll('span, div, a, p')) {
							if (/Refresh to retry|刷新重试/i.test(el.innerText || '')) {
								el.click();
								return true;
							}
						}
						return false;
					}""")
					if clicked:
						print('[WAF] Slider reload button clicked')
						refreshed = True
						await asyncio.sleep(2)
						break
				except Exception:  # nosec B112
					continue

			if not refreshed and slider_frame:
				for r_selector in SLIDER_REFRESH_SELECTORS:
					r_loc = slider_frame.locator(r_selector).first
					try:
						if await r_loc.is_visible():
							print('[WAF] Slider reload button detected, refreshing slider...')
							await r_loc.click()
							await asyncio.sleep(2)
							break
					except Exception:  # nosec B112
						continue

		except Exception as exc:
			debug_print(f'[WAF] Slider solving exception on attempt {attempt + 1}: {exc}')
			await asyncio.sleep(1)

	return False


def _attach_network_debug_logging(page: Page) -> None:
	"""DEBUG_MODE 下记录失败请求、异常响应与 JS 控制台错误，定位 SPA 资源加载问题。"""

	def on_request_failed(request) -> None:
		debug_print(f'[NET] Request failed: {request.method} {request.url} - {request.failure}')

	def on_response(response) -> None:
		content_type = response.headers.get('content-type', '')
		if response.status >= 400:
			debug_print(f'[NET] HTTP {response.status}: {response.url}')
		elif '.js' in response.url and 'javascript' not in content_type:
			debug_print(f'[NET] Suspicious JS response (content-type={content_type}): {response.url}')

	def on_console(message) -> None:
		if message.type in {'error', 'warning'}:
			debug_print(f'[CONSOLE] {message.type}: {message.text[:200]}')

	def on_page_error(error) -> None:
		debug_print(f'[PAGEERROR] {str(error)[:300]}')

	page.on('requestfailed', on_request_failed)
	page.on('response', on_response)
	page.on('console', on_console)
	page.on('pageerror', on_page_error)


async def prepare_anyrouter_pat_session(cookie_names: list[str], *, use_proxy: bool) -> dict[str, str] | None:
	"""Load the public sign-in page in a fresh Chrome context. Never give Chrome the PAT."""
	origin = 'https://anyrouter.top'
	try:
		proxy = get_proxy_server(use_proxy=use_proxy)
		async with async_playwright() as playwright:
			browser = await playwright.chromium.launch(
				channel='chrome',
				headless=True,
				proxy={'server': proxy} if proxy else None,
				env={
					key: os.environ[key]
					for key in ('PATH', 'HOME', 'TMPDIR', 'LANG', 'DISPLAY', 'XAUTHORITY')
					if key in os.environ
				},
			)
			try:
				page = await browser.new_page()
				status = 0

				def record_navigation(response: Response) -> None:
					nonlocal status
					if response.request.is_navigation_request() and response.frame == page.main_frame:
						status = response.status

				page.on('response', record_navigation)
				await page.goto(origin + '/sign-in', wait_until='domcontentloaded')
				# The first document may be an intermediate page. Wait for the real login form.
				await page.wait_for_function(_SITE_READY_JS, timeout=WAF_READY_TIMEOUT_MS)
				form = page.locator(
					'input[type=password]:visible, input[name=username]:visible, #username:visible'
				).first
				await form.wait_for(state='visible', timeout=WAF_READY_TIMEOUT_MS)
				await page.wait_for_load_state('load', timeout=WAF_READY_TIMEOUT_MS)
				parts = urlsplit(page.url)
				if _origin(page.url) != _origin(origin) or parts.path.rstrip('/') != '/sign-in':
					print('[FAILED] AnyRouter 登录页已跳转到非预期地址，停止签到')
					return None
				if status != 200 or not await page.evaluate(_SITE_READY_JS) or not await form.is_visible():
					print('[FAILED] AnyRouter 登录页未就绪或需要人工验证，请在站点页面确认')
					return None
				cookies = await page.context.cookies(origin + '/api/user/self')
				return {item['name']: item['value'] for item in cookies if item['name'] in cookie_names}
			finally:
				await browser.close()
	except BrowserTimeout:
		print('[FAILED] AnyRouter 页面未就绪，可能需要人工验证或访问受限，请在站点页面确认')
	except Exception as exc:
		print(f'[FAILED] AnyRouter 标准 Chrome 加载失败 ({type(exc).__name__})，请检查浏览器安装和网络')
	return None


async def prepare_browser_page(page: Page) -> None:
	await setup_popup_guard(page)
	if is_debug_enabled():
		_attach_network_debug_logging(page)


async def wait_for_site_ready(page: Page, timeout_ms: int = WAF_READY_TIMEOUT_MS) -> None:
	"""等待 WAF 通过并关闭弹窗。"""
	waf_timeout = min(timeout_ms, WAF_READY_TIMEOUT_MS)
	await page.wait_for_load_state('domcontentloaded', timeout=waf_timeout)
	await solve_waf_slider(page)
	try:
		await page.wait_for_function(_SITE_READY_JS, timeout=waf_timeout)
	except Exception:
		await solve_waf_slider(page)
		await asyncio.sleep(3)
	closed = await dismiss_popups(page)
	if closed:
		print(f'[INFO] Dismissed {closed} popup dialog(s)')


async def _wait_for_optional_load_state(page: Page, state: str, timeout_ms: int) -> bool:
	try:
		await page.wait_for_load_state(state, timeout=timeout_ms)
		return True
	except Exception as exc:  # nosec B110
		debug_print(f'[INFO] Optional load state "{state}" not reached within {timeout_ms}ms: {exc}')
		return False


async def _settle_page(page: Page, delay_seconds: float, networkidle_timeout_ms: int) -> None:
	await asyncio.sleep(delay_seconds)
	await _wait_for_optional_load_state(page, 'networkidle', networkidle_timeout_ms)


async def _wait_for_login_shell(page: Page, timeout_ms: int) -> bool:
	shell_timeout = min(timeout_ms, 60_000)
	await solve_waf_slider(page)
	try:
		await page.wait_for_function(_LOGIN_SHELL_READY_JS, timeout=shell_timeout)
		return True
	except Exception:  # nosec B110
		if await solve_waf_slider(page):
			try:
				await page.wait_for_function(_LOGIN_SHELL_READY_JS, timeout=10_000)
				return True
			except Exception:  # nosec B110
				pass
		return False


async def navigate_login_page(
	page: Page,
	login_url: str,
	timeout_ms: int,
	*,
	provider: str = '',
	account_name: str = '',
) -> None:
	"""导航登录页并等待 SPA 渲染完成。"""
	attempt_timeout = min(timeout_ms, 60_000)

	for attempt in range(3):
		print(f'[INFO] Navigating login page (attempt {attempt + 1}/3): {login_url}')
		await page.goto(login_url, wait_until='load', timeout=attempt_timeout)
		await _settle_page(page, 5, 20_000)
		slider_solved = await solve_waf_slider(page)

		if await _wait_for_login_shell(page, attempt_timeout):
			await wait_for_site_ready(page, timeout_ms)
			if await page.evaluate(_LOGIN_SHELL_READY_JS):
				return

		# 如果一次没好，再次尝试滑块处理
		if await solve_waf_slider(page):
			slider_solved = True
			if await _wait_for_login_shell(page, attempt_timeout):
				await wait_for_site_ready(page, timeout_ms)
				if await page.evaluate(_LOGIN_SHELL_READY_JS):
					return

		print(f'[WARN] Login page shell not ready on attempt {attempt + 1}')
		await _log_login_page_state(page)
		if provider and account_name:
			await save_login_screenshot(page, provider, account_name, f'login-shell-attempt-{attempt + 1}')
		if attempt < 2 or slider_solved:
			# 滑块刚通过时 WAF cookie 已种下，reload 后 SPA 应能快速渲染，多给一次机会
			await asyncio.sleep(5)
			try:
				await page.reload(wait_until='load', timeout=attempt_timeout)
			except Exception:  # nosec B110
				pass
			if slider_solved and await _wait_for_login_shell(page, min(attempt_timeout, 45_000)):
				await wait_for_site_ready(page, timeout_ms)
				if await page.evaluate(_LOGIN_SHELL_READY_JS):
					return

	raise TimeoutError(f'Login page never rendered: {login_url}')


async def has_session_cookie(page: Page) -> bool:
	cookies = await page.context.cookies()
	return any(c.get('name') in SESSION_COOKIE_NAMES and c.get('value') for c in cookies)


def _extract_user_profile(payload: object) -> dict | None:
	if not isinstance(payload, dict) or payload.get('success') is False:
		return None
	data = payload.get('data')
	if payload.get('success') is True and isinstance(data, dict):
		if data.get('id'):
			return data
		nested_user = data.get('user')
		if isinstance(nested_user, dict) and nested_user.get('id'):
			return nested_user
	if payload.get('id'):
		return payload
	return None


def _extract_access_token(payload: object) -> str | None:
	if not isinstance(payload, dict) or payload.get('success') is not True:
		return None
	data = payload.get('data')
	if not isinstance(data, dict):
		return None
	token = data.get('access_token')
	if isinstance(token, str) and token.strip():
		return token.strip()
	return None


def _extract_bearer_token_from_response(response) -> str | None:
	request = getattr(response, 'request', None)
	headers = getattr(request, 'headers', None)
	if not isinstance(headers, dict):
		return None
	for key, value in headers.items():
		if key.lower() == 'authorization' and isinstance(value, str):
			parts = value.strip().split(None, 1)
			if len(parts) == 2 and parts[0].lower() == 'bearer' and parts[1].strip():
				return parts[1].strip()
	return None


def _origin(url: str) -> tuple[str, str | None, int | None]:
	parts = urlsplit(url)
	port = parts.port if parts.port is not None else {'https': 443, 'http': 80}.get(parts.scheme)
	return parts.scheme, parts.hostname, port


def _is_console_url(url: str, console_url: str | None = None) -> bool:
	path = urlsplit(url).path.rstrip('/')
	if console_url is None:
		return any(path == p or path.startswith(f'{p}/') for p in CONSOLE_PATHS)
	target = urlsplit(console_url).path.rstrip('/')
	return _origin(url) == _origin(console_url) and (path == target or bool(target and path.startswith(f'{target}/')))


class BrowserAuthCapture:
	"""监听浏览器中的登录/刷新/用户信息响应，提取用户资料与短期 Bearer access_token。"""

	def __init__(self, page: Page, console_url: str, user_info_path: str = USER_SELF_API_SUFFIX) -> None:
		self._page = page
		self.console_url = console_url
		self._origin = _origin(console_url)
		self._user_info_path = urlsplit(user_info_path).path.rstrip('/')
		self.login_rejected = False
		self.user_profile: dict | None = None
		self.access_token: str | None = None
		self.verified = asyncio.Event()
		self._page.on('response', self._on_response)

	async def _on_response(self, response) -> None:
		if self.login_rejected or _origin(response.url) != self._origin:
			return
		path = urlsplit(response.url).path.rstrip('/')
		if path not in (self._user_info_path, AUTH_LOGIN_API_SUFFIX, NEW_API_AUTH_REFRESH_PATH):
			return
		is_login = path == AUTH_LOGIN_API_SUFFIX
		if is_login and response.status >= 400:
			self._reject_login()
			return
		if response.status != 200:
			return
		# 登录表单仍在显示时，后台刷新可能属于上一个账号。
		if not is_login and not _is_console_url(self._page.url, self.console_url):
			return
		try:
			payload = await response.json()
		except Exception:  # nosec B110
			return
		if is_login and isinstance(payload, dict) and payload.get('success') is False:
			self._reject_login()
			return
		profile = _extract_user_profile(payload)
		if self.login_rejected or not profile:
			return
		if path == self._user_info_path:
			token = _extract_bearer_token_from_response(response)
		else:
			token = _extract_access_token(payload)
			if not token:  # 旧版登录仍需要控制台返回用户资料。
				return
		if self.user_profile and str(self.user_profile['id']) != str(profile['id']):
			self._reject_login()
			return
		self.user_profile = profile
		self.access_token = token or self.access_token
		self.verified.set()

	def _reject_login(self) -> None:
		self.login_rejected = True
		self.user_profile = None
		self.access_token = None
		self.verified.set()

	def detach(self) -> None:
		self._page.remove_listener('response', self._on_response)


async def is_logged_in(page: Page, console_url: str | None = None) -> bool:
	"""只匹配控制台路径，不使用登录页的重定向参数。"""
	return _is_console_url(page.url, console_url)


async def wait_for_session_cookie(page: Page, timeout_ms: int = SESSION_WAIT_TIMEOUT_MS) -> bool:
	deadline = time.monotonic() + timeout_ms / 1000
	while time.monotonic() < deadline:
		if await has_session_cookie(page):
			return True
		await asyncio.sleep(0.5)
	return False


async def wait_for_logged_in(
	page: Page, timeout_ms: int = SESSION_WAIT_TIMEOUT_MS, *, capture: BrowserAuthCapture | None = None
) -> bool:
	deadline = time.monotonic() + timeout_ms / 1000
	while time.monotonic() < deadline:
		if capture and capture.verified.is_set():
			return not capture.login_rejected
		if await is_logged_in(page, capture.console_url if capture else None):
			return True
		await asyncio.sleep(0.5)
	return False


async def verify_browser_login(
	page: Page,
	console_url: str,
	timeout_ms: int,
	*,
	capture: BrowserAuthCapture | None = None,
) -> dict | None:
	"""跳转控制台并拦截 /api/user/self 或 /api/user/auth/refresh，用浏览器会话确认登录用户。"""
	verify_timeout = min(timeout_ms, SESSION_WAIT_TIMEOUT_MS)
	owns_capture = capture is None
	active_capture = capture if capture is not None else BrowserAuthCapture(page, console_url)

	try:
		if active_capture.login_rejected:
			return None
		if active_capture.user_profile is not None and active_capture.access_token is not None:
			print('[INFO] Login already verified from browser auth response')
		else:
			print(f'[INFO] Verifying login via {console_url}')
			await page.goto(console_url, wait_until='load', timeout=min(timeout_ms, 60_000))
			try:
				await page.wait_for_load_state('networkidle', timeout=20_000)
			except Exception:  # nosec B110
				pass

			if active_capture.user_profile is None:
				try:
					await asyncio.wait_for(active_capture.verified.wait(), timeout=verify_timeout / 1000)
				except TimeoutError:
					pass
	finally:
		if owns_capture:
			active_capture.detach()

	captured_profile = active_capture.user_profile
	if captured_profile:
		if is_debug_enabled():
			user_id = captured_profile.get('id')
			username = captured_profile.get('username', '')
			print(f'[INFO] Login verified: id={user_id}, username={username}')
		else:
			print('[INFO] Login verified')
		return captured_profile

	if _is_console_url(page.url, console_url):
		print('[WARN] Reached console but auth verification returned no user profile')
	else:
		debug_print(f'[WARN] Login verification failed: current URL={page.url}')
		print('[WARN] Login verification failed')
	return None


async def wait_for_waf_ready(page: Page, timeout_ms: int = WAF_READY_TIMEOUT_MS) -> None:
	await wait_for_site_ready(page, timeout_ms)


async def _first_visible_locator(page: Page, selectors: tuple[str, ...]) -> Locator | None:
	for selector in selectors:
		locator = page.locator(selector).first
		try:
			if await locator.is_visible():
				return locator
		except Exception:  # nosec B112
			continue
	return None


async def _is_email_form_visible(page: Page) -> bool:
	return await _first_visible_locator(page, USERNAME_SELECTORS) is not None


async def _dismiss_blocking_overlays(page: Page) -> None:
	if await _is_email_form_visible(page):
		return
	for _ in range(3):
		closed = await dismiss_popups(page)
		if closed == 0:
			break
		await asyncio.sleep(0.3)


async def _click_locator(button: Locator) -> bool:
	try:
		await button.scroll_into_view_if_needed()
		await button.click(timeout=FORM_ACTION_TIMEOUT_MS)
		return True
	except Exception:
		try:
			await button.click(force=True, timeout=FORM_ACTION_TIMEOUT_MS)
			return True
		except Exception:  # nosec B112
			return False


async def _wait_for_login_page_ready(page: Page, timeout_ms: int) -> None:
	if await _is_email_form_visible(page):
		return

	remaining_ms = timeout_ms
	for selector in LOGIN_PAGE_READY_SELECTORS:
		if remaining_ms <= 0:
			break
		try:
			await page.locator(selector).first.wait_for(state='visible', timeout=remaining_ms)
			return
		except Exception:  # nosec B112
			continue

	for pattern in EMAIL_LOGIN_BUTTON_NAMES:
		if remaining_ms <= 0:
			break
		try:
			await page.get_by_role('button', name=pattern).first.wait_for(state='visible', timeout=remaining_ms)
			return
		except Exception:  # nosec B112
			continue


async def _click_email_login_entry(page: Page) -> bool:
	for selector in EMAIL_LOGIN_ENTRY_SELECTORS:
		buttons = page.locator(selector)
		button_count = await buttons.count()
		for index in range(button_count):
			button = buttons.nth(index)
			try:
				if await button.is_visible():
					if await _click_locator(button):
						return True
			except Exception:  # nosec B112
				continue

	for pattern in EMAIL_LOGIN_BUTTON_NAMES:
		for scope in (page.locator('.semi-card'), page):
			try:
				button = scope.get_by_role('button', name=pattern).first
				if await button.is_visible() and await _click_locator(button):
					return True
			except Exception:  # nosec B112
				continue

	return False


async def _wait_for_username_input(page: Page, timeout_ms: int) -> bool:
	if timeout_ms <= 0:
		return await _is_email_form_visible(page)

	for selector in USERNAME_SELECTORS:
		try:
			await page.locator(selector).first.wait_for(state='visible', timeout=timeout_ms)
			return True
		except Exception:  # nosec B112
			continue
	return False


async def _log_login_page_state(page: Page) -> None:
	state = await page.evaluate(
		"""() => {
			const isVisible = (el) => {
				if (!el || !el.isConnected) return false;
				const style = window.getComputedStyle(el);
				if (style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) return false;
				const rect = el.getBoundingClientRect();
				return rect.width > 0 && rect.height > 0;
			};
			const buttons = [...document.querySelectorAll('button')]
				.filter(isVisible)
				.map((b) => (b.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 60));
			return {
				title: document.title || '',
				readyState: document.readyState,
				bodySnippet: (document.body?.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 300),
				scriptCount: document.querySelectorAll('script').length,
				hasSemiCard: !!document.querySelector('.semi-card'),
				mailEntryCount: document.querySelectorAll('.semi-card button:has(.semi-icon-mail)').length,
				usernameVisible: isVisible(document.querySelector('#username')),
				modalVisible: [...document.querySelectorAll('div[role="dialog"][aria-modal="true"]')].some(isVisible),
				buttons: buttons.slice(0, 8),
			};
		}"""
	)
	debug_print(f'[INFO] Login page state: {state}')


async def _open_email_login_form(
	page: Page,
	timeout_ms: int,
	*,
	provider: str = '',
	account_name: str = '',
) -> None:
	deadline = time.monotonic() + timeout_ms / 1000

	await _dismiss_blocking_overlays(page)
	if await _is_email_form_visible(page):
		return

	ready_timeout = min(timeout_ms, WAF_READY_TIMEOUT_MS)
	try:
		await _wait_for_login_page_ready(page, ready_timeout)
	except Exception:  # nosec B110
		pass

	while time.monotonic() < deadline:
		remaining_ms = int((deadline - time.monotonic()) * 1000)
		if remaining_ms <= 0:
			break

		await _dismiss_blocking_overlays(page)
		if await _is_email_form_visible(page):
			return

		if await _click_email_login_entry(page):
			await asyncio.sleep(1)
			wait_ms = min(remaining_ms, FORM_ACTION_TIMEOUT_MS)
			if await _wait_for_username_input(page, wait_ms):
				return

		tabs = page.locator('.semi-card .semi-tabs-tab')
		tab_count = await tabs.count()
		for index in range(tab_count):
			tab = tabs.nth(index)
			if not await tab.is_visible():
				continue
			await tab.click(timeout=EMAIL_TAB_TIMEOUT_MS)
			wait_ms = min(int((deadline - time.monotonic()) * 1000), EMAIL_TAB_TIMEOUT_MS)
			if await _wait_for_username_input(page, wait_ms):
				return

		if await page.evaluate(_OPEN_EMAIL_FORM_JS):
			await asyncio.sleep(1)
			wait_ms = min(int((deadline - time.monotonic()) * 1000), FORM_ACTION_TIMEOUT_MS)
			if await _wait_for_username_input(page, wait_ms):
				return

		await asyncio.sleep(0.5)

	remaining_ms = int((deadline - time.monotonic()) * 1000)
	if remaining_ms > 0 and await _wait_for_username_input(page, remaining_ms):
		return

	debug_print(f'[INFO] Login page URL: {page.url}')
	await _log_login_page_state(page)
	if provider and account_name:
		await save_login_screenshot(page, provider, account_name, 'email-form-timeout')
	raise TimeoutError(f'Cannot open email login form, selectors: {USERNAME_SELECTORS}')


async def _set_input_value(locator: Locator, value: str, timeout_ms: int) -> None:
	click_timeout = min(timeout_ms, 5000)
	try:
		await locator.click(timeout=click_timeout)
	except Exception:
		try:
			await locator.click(force=True, timeout=click_timeout)
		except Exception:  # nosec B110
			pass

	try:
		await locator.fill(value, timeout=timeout_ms)
		if await locator.input_value(timeout=2000) == value:
			return
	except Exception:  # nosec B110
		pass

	await locator.evaluate(
		"""(el, v) => {
			const setter = Object.getOwnPropertyDescriptor(
				window.HTMLInputElement.prototype, 'value'
			)?.set;
			setter?.call(el, v);
			el.dispatchEvent(new Event('input', { bubbles: true }));
			el.dispatchEvent(new Event('change', { bubbles: true }));
		}""",
		value,
	)


async def fill_email_credentials(page: Page, email: str, password: str, timeout_ms: int) -> None:
	await _dismiss_blocking_overlays(page)
	action_timeout = min(timeout_ms, FORM_ACTION_TIMEOUT_MS)

	username_input = await _first_visible_locator(page, USERNAME_SELECTORS)
	if not username_input:
		for selector in USERNAME_SELECTORS:
			locator = page.locator(selector).first
			try:
				await locator.wait_for(state='visible', timeout=action_timeout)
				username_input = locator
				break
			except Exception:  # nosec B112
				continue
	if not username_input:
		raise TimeoutError(f'Cannot find username input: {USERNAME_SELECTORS}')

	password_input = await _first_visible_locator(page, PASSWORD_SELECTORS)
	if not password_input:
		for selector in PASSWORD_SELECTORS:
			locator = page.locator(selector).first
			try:
				await locator.wait_for(state='visible', timeout=action_timeout)
				password_input = locator
				break
			except Exception:  # nosec B112
				continue
	if not password_input:
		raise TimeoutError(f'Cannot find password input: {PASSWORD_SELECTORS}')

	await _set_input_value(username_input, email, action_timeout)
	await _set_input_value(password_input, password, action_timeout)


async def submit_login_form(page: Page, timeout_ms: int, *, capture: BrowserAuthCapture | None = None) -> None:
	action_timeout = min(timeout_ms, FORM_ACTION_TIMEOUT_MS)
	submit = await _first_visible_locator(page, SUBMIT_SELECTORS)
	if not submit:
		for selector in SUBMIT_SELECTORS:
			locator = page.locator(selector).first
			try:
				await locator.wait_for(state='visible', timeout=action_timeout)
				submit = locator
				break
			except Exception:  # nosec B112
				continue
	if not submit:
		raise TimeoutError(f'Cannot find submit button: {SUBMIT_SELECTORS}')
	try:
		await submit.click(timeout=action_timeout)
	except Exception:
		await submit.click(force=True, timeout=action_timeout)
	await _wait_for_optional_load_state(page, 'domcontentloaded', action_timeout)
	await _wait_for_optional_load_state(page, 'networkidle', min(timeout_ms, 30_000))
	if not await wait_for_logged_in(page, min(timeout_ms, SESSION_WAIT_TIMEOUT_MS), capture=capture):
		raise RuntimeError('Login rejected or not confirmed')


async def login_with_email_form(
	page: Page,
	email: str,
	password: str,
	timeout_ms: int,
	*,
	provider: str = '',
	account_name: str = '',
	capture: BrowserAuthCapture | None = None,
) -> None:
	await _open_email_login_form(
		page,
		timeout_ms,
		provider=provider,
		account_name=account_name,
	)
	if capture and _origin(page.url) != _origin(capture.console_url):
		raise RuntimeError('Unexpected login page origin')
	await fill_email_credentials(page, email, password, timeout_ms)
	await submit_login_form(page, timeout_ms, capture=capture)
