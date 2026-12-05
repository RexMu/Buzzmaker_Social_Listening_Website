"""僅供 CI 執行的瀏覽器冒煙測試，使用合成資料與隨機密碼。"""
import os
import sys
import tempfile
import secrets
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
import django
django.setup()
from django.conf import settings
from listening.models import Project, User
from listening.tests.factories import workbook_bytes
from playwright.sync_api import sync_playwright

if os.getenv('E2E') != '1' or not settings.DEBUG:
    raise RuntimeError('This synthetic test requires E2E=1 and DEBUG=1; never run against production.')
suffix = secrets.token_hex(4)
password = secrets.token_urlsafe(24)
manager = User.objects.create_user('e2e-admin-' + suffix, password=password, role='admin', email='admin@example.test')
employee = User.objects.create_user('e2e-staff-' + suffix, password=password, role='employee', email='staff@example.test')
customer = User.objects.create_user('e2e-client-' + suffix, password=password, role='customer', email='client@example.test')
project = Project.objects.create(name='E2E 測試專案 ' + suffix, client='測試品牌')
project.members.add(employee, customer)
other = Project.objects.create(name='不應出現的其他客戶專案', client='其他客戶')
output = Path('test-results')
output.mkdir(exist_ok=True)
with tempfile.TemporaryDirectory() as temp, sync_playwright() as p:
    path = Path(temp) / 'synthetic.xlsx'
    path.write_bytes(workbook_bytes())
    browser = p.chromium.launch()
    page = browser.new_page(viewport={'width': 1280, 'height': 900})
    errors = []
    page.on('pageerror', lambda error: errors.append(str(error)))
    def sign_in(user, expected_url='http://127.0.0.1:2004/'):
        page.goto('http://127.0.0.1:2004/accounts/login/')
        page.locator('#id_username').fill(user.username)
        page.locator('#id_password').fill(password)
        page.get_by_role('button', name='登入', exact=True).click()
        page.wait_for_url(expected_url)
    def sign_out():
        page.locator('.account-menu summary').click()
        page.get_by_role('button', name='登出', exact=True).click()
        page.wait_for_url('**/accounts/login/')
    page.goto('http://127.0.0.1:2004/accounts/login/')
    assert page.locator('.bm-official-logo').first.evaluate('(img) => img.complete && img.naturalWidth === 834')
    page.screenshot(path=str(output / 'login.png'), full_page=True)
    # 驗證手機版登入頁隱藏純裝飾區塊與折線圖、聚焦帳密輸入且無水平溢出
    page.set_viewport_size({'width': 390, 'height': 844})
    page.wait_for_timeout(120)
    assert not page.locator('.bm-login-art').is_visible()
    assert page.locator('#id_username').is_visible()
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    page.set_viewport_size({'width': 1280, 'height': 900})
    sign_in(employee)
    assert page.get_by_text(other.name, exact=True).count() == 0
    page.get_by_role('link', name='上傳更新', exact=True).click()
    page.locator('input[type=file]').set_input_files(path)
    page.get_by_role('button', name='檢查並預覽差異', exact=True).click()
    page.get_by_role('heading', name='確認這次的更新。').wait_for()
    page.locator('select[name=rating_0]').select_option('負評')
    page.locator('input[name=confirm_scope]').check()
    page.get_by_role('button', name='確認發布', exact=True).click()
    page.get_by_text('新版本已發布，客戶現在可以查看更新後的資料。').wait_for()
    assert page.locator('.bm-stat-value').first.inner_text().startswith('1')
    sign_out()
    sign_in(customer, f'http://127.0.0.1:2004/projects/{project.pk}/')
    assert page.get_by_role('link', name='上傳更新', exact=True).count() == 0
    assert page.locator('#trend-chart svg').count() == 1
    page.screenshot(path=str(output / 'dashboard.png'), full_page=True)
    page.get_by_role('link', name='文章明細', exact=True).click()
    page.locator('#id_search').fill('推薦')
    page.get_by_role('button', name='套用篩選', exact=True).click()
    page.get_by_role('link', name='洗衣機推薦', exact=True).click()
    page.get_by_text('洗衣機使用心得', exact=True).wait_for()
    page.goto(f'http://127.0.0.1:2004/projects/{project.pk}/')
    for width in (1024, 736, 390, 320):
        page.set_viewport_size({'width': width, 'height': 900})
        page.wait_for_timeout(150)
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), f'Overflow at {width}px'
    # 驗證手機版點擊說明氣泡會以頂層浮動層完整顯示，不被其他卡片遮擋
    page.set_viewport_size({'width': 390, 'height': 844})
    page.locator('.bm-tip-btn').first.click()
    assert page.locator('#bm-floating-tip').is_visible()
    assert page.locator('#bm-floating-tip').evaluate('(el) => parseInt(getComputedStyle(el).zIndex, 10) >= 9999')
    page.screenshot(path=str(output / 'mobile.png'), full_page=True)
    page.set_viewport_size({'width': 1280, 'height': 900})
    sign_out()
    sign_in(manager)
    page.get_by_role('link', name='帳號與授權', exact=True).click()
    page.get_by_role('heading', name='讓對的人，看見對的數據。').wait_for()
    page.screenshot(path=str(output / 'accounts.png'), full_page=True)
    assert not errors, errors
    browser.close()
print('Browser smoke passed: original logo, login, employee XLSX review/publish, customer read-only/search, admin screen, responsive layouts.')
