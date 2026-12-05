import io
import tempfile
from datetime import date, timedelta
from pathlib import Path
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from listening.forms import AccountForm
from listening.models import AuditEvent, ImportVersion, Project, RecordRevision, SentimentAlias, User
from listening.services import publish_import, restore_version, stage_import
from listening.views import csv_safe, trend
from .factories import workbook_bytes

@override_settings(STORAGES={'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'}, 'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class AppTests(TestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.media_override = override_settings(MEDIA_ROOT=self.media.name)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.addCleanup(self.media.cleanup)
        self.customer = User.objects.create_user('client', password='Test-only-Password-482!', role='customer')
        self.employee = User.objects.create_user('employee', password='Test-only-Password-482!', role='employee')
        self.manager = User.objects.create_user('manager', password='Test-only-Password-482!', role='admin')
        self.project = Project.objects.create(name='LG 測試專案', client='測試客戶')
        self.project.members.add(self.customer, self.employee)
        self.other = Project.objects.create(name='其他客戶機密', client='其他客戶')

    def stage(self, **kwargs):
        self.project.refresh_from_db()
        return stage_import(self.project, self.employee, SimpleUploadedFile('daily.xlsx', workbook_bytes(**kwargs)))

    def publish(self, **kwargs):
        version = self.stage(**kwargs)
        publish_import(version, self.employee, {'負面': '負評'})
        self.project.refresh_from_db()
        version.refresh_from_db()
        return version

    def test_staging_never_changes_customer_data(self):
        self.stage()
        self.project.refresh_from_db()
        self.assertIsNone(self.project.current_version)
        self.assertEqual(RecordRevision.objects.count(), 0)

    def test_publication_requires_explicit_sentiment_confirmation(self):
        version = self.stage()
        with self.assertRaises(ValidationError):
            publish_import(version, self.employee, {})
        self.project.refresh_from_db()
        self.assertIsNone(self.project.current_version)

    def test_repeated_full_upload_reuses_revisions(self):
        self.publish()
        second = self.publish()
        self.assertEqual(RecordRevision.objects.count(), 3)
        self.assertEqual(second.summary, {'added': 0, 'changed': 0, 'removed': 0, 'unchanged': 3})
        self.assertEqual(SentimentAlias.objects.get(project=self.project, source='負面').target, '負評')

    def test_changed_replies_create_only_one_revision_and_restore(self):
        old = self.publish(replies=5)
        new = self.publish(replies=15)
        self.assertEqual(new.summary['changed'], 1)
        self.assertEqual(RecordRevision.objects.count(), 4)
        restore_version(old, self.employee)
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_version_id, old.pk)
        self.assertEqual(self.project.current_version.records.get(kind='voice').payload['replies'], 5)
        self.assertTrue(AuditEvent.objects.filter(action='version_restored').exists())

    def test_missing_records_require_removal_confirmation(self):
        self.publish()
        draft = self.stage(voice=False)
        self.assertEqual(draft.summary['removed'], 1)
        with self.assertRaises(ValidationError):
            publish_import(draft, self.employee, {})
        publish_import(draft, self.employee, {}, confirm_removed=True)
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_version.records.filter(kind='voice').count(), 0)

    def test_stale_draft_cannot_replace_concurrent_publication(self):
        a = self.stage(replies=1)
        b = self.stage(replies=2)
        publish_import(a, self.employee, {'負面': '負評'})
        with self.assertRaisesRegex(ValidationError, '其他人已更新'):
            publish_import(b, self.employee, {'負面': '負評'})

    def test_published_version_cannot_be_published_twice(self):
        version = self.publish()
        with self.assertRaises(ValidationError):
            publish_import(version, self.employee, {})

    def test_customer_cannot_call_write_services(self):
        version = self.publish()
        with self.assertRaises(PermissionDenied):
            restore_version(version, self.customer)
        with self.assertRaises(PermissionDenied):
            stage_import(self.project, self.customer, SimpleUploadedFile('x.xlsx', workbook_bytes()))

    def test_customer_scope_applies_to_every_read_endpoint(self):
        version = self.publish()
        self.client.force_login(self.customer)
        for url in [reverse('project_data', args=[self.other.pk]), reverse('history', args=[self.other.pk]), reverse('export_csv', args=[self.other.pk]), reverse('download_original', args=[self.other.pk, version.pk]), reverse('record_detail', args=[self.other.pk, version.records.first().pk])]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.get(reverse('projects'), follow=True)
        self.assertRedirects(response, reverse('project_data', args=[self.project.pk]))
        self.assertNotContains(response, self.other.name)

    def test_customer_is_read_only_even_with_forged_post(self):
        draft = self.stage()
        self.client.force_login(self.customer)
        for name, args in [('upload', [self.project.pk]), ('download_template', [self.project.pk]), ('import_review', [self.project.pk, draft.pk]), ('restore', [self.project.pk, draft.pk])]:
            with self.subTest(name=name):
                response = self.client.post(reverse(name, args=args), {'confirm_scope': 'on'})
                self.assertEqual(response.status_code, 403)

    def test_customer_cannot_view_or_download_draft(self):
        draft = self.stage()
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('download_original', args=[self.project.pk, draft.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('project_data', args=[self.project.pk]), {'version': str(draft.pk)}).status_code, 404)
        self.assertNotContains(self.client.get(reverse('history', args=[self.project.pk])), draft.short_id)

    def test_private_file_has_no_public_media_route(self):
        version = self.publish()
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get('/media/' + version.original_file.name).status_code, 404)
        result = self.client.get(reverse('download_original', args=[self.project.pk, version.pk]))
        self.assertEqual(result.status_code, 200)
        self.assertIn('no-store', result['Cache-Control'])
        self.assertEqual(b''.join(result.streaming_content)[:2], b'PK')

    def test_employee_cannot_access_unassigned_projects_or_admin(self):
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse('upload', args=[self.other.pk])).status_code, 404)
        for name in ('accounts', 'account_create', 'project_create', 'audit'):
            self.assertEqual(self.client.get(reverse(name)).status_code, 403)

    def test_authentication_and_csrf_enforced(self):
        self.assertEqual(self.client.get(reverse('project_data', args=[self.project.pk])).status_code, 302)
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.employee)
        self.assertEqual(browser.post(reverse('upload', args=[self.project.pk])).status_code, 403)
        self.assertEqual(browser.get(reverse('logout')).status_code, 405)

    def test_disabled_account_loses_access(self):
        self.client.force_login(self.customer)
        self.customer.is_active = False
        self.customer.save()
        self.assertEqual(self.client.get(reverse('projects')).status_code, 302)

    def test_dashboard_counts_and_brand_presence_not_original_count(self):
        self.publish()
        self.client.force_login(self.customer)
        response = self.client.get(reverse('project_data', args=[self.project.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context['stats']['voice'], 1)
        self.assertEqual(response.context['stats']['negative'], 1)
        self.assertEqual(response.context['stats']['replies'], 5)
        self.assertEqual(dict(response.context['brands']), {'LG': 1, '國際牌': 1})

    def test_date_filter_search_and_invalid_range(self):
        version = self.publish()
        self.client.force_login(self.customer)
        url = reverse('project_section', args=[self.project.pk, 'articles'])
        voice_day = version.records.get(kind='voice').date
        after_start = (voice_day + timedelta(days=1)).isoformat()
        after_end = (voice_day + timedelta(days=2)).isoformat()
        self.assertEqual(self.client.get(url, {'start': after_start, 'end': after_end}).context['stats']['voice'], 0)
        self.assertEqual(self.client.get(url, {'search': '不存在'}).context['page'].paginator.count, 0)
        self.assertEqual(self.client.get(url, {'start': after_end, 'end': voice_day.isoformat()}).status_code, 400)

    def test_html_escaped_and_csv_formula_protected(self):
        version = self.publish(body='<script>alert(1)</script>')
        self.client.force_login(self.customer)
        record = version.records.get(kind='voice')
        response = self.client.get(reverse('record_detail', args=[self.project.pk, record.pk]))
        self.assertContains(response, '&lt;script&gt;')
        self.assertNotContains(response, '<script>alert(1)</script>')
        for value in ('=1+1', '+1', '-2', '@SUM(A1)', '\t=3'):
            self.assertTrue(csv_safe(value).startswith("'"))

    def test_all_form_pages_render_for_manager(self):
        self.client.force_login(self.manager)
        for name, args in [('accounts', []), ('account_create', []), ('account_edit', [self.customer.pk]), ('project_create', []), ('project_edit', [self.project.pk]), ('audit', []), ('password_change', []), ('upload', [self.project.pk]), ('history', [self.project.pk])]:
            with self.subTest(name=name):
                self.assertEqual(self.client.get(reverse(name, args=args)).status_code, 200)

    def test_manager_creates_hashed_account_and_project_grant(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse('account_create'), {'username': 'newclient', 'first_name': '新客戶', 'email': 'new@example.com', 'role': 'customer', 'is_active': 'on', 'password': 'Unique-Client-Test-958!', 'password_confirm': 'Unique-Client-Test-958!', 'projects': [self.project.pk]})
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username='newclient')
        self.assertTrue(user.check_password('Unique-Client-Test-958!'))
        self.assertNotEqual(user.password, 'Unique-Client-Test-958!')
        self.assertTrue(self.project.members.filter(pk=user.pk).exists())

    def test_last_admin_cannot_be_demoted(self):
        form = AccountForm({'username': 'manager', 'first_name': '', 'email': 'admin@example.com', 'role': 'customer', 'is_active': 'on'}, instance=self.manager, actor=self.manager)
        self.assertFalse(form.is_valid())
        self.assertIn('role', form.errors)

    def test_login_lockout_and_open_redirect_protection(self):
        url = reverse('login')
        response = self.client.post(url, {'username': 'client', 'password': 'Test-only-Password-482!', 'next': 'https://evil.example/'})
        self.assertRedirects(response, reverse('projects'), fetch_redirect_response=False)
        self.client.logout()
        for _ in range(5):
            self.client.post(url, {'username': 'client', 'password': 'wrong'})
        response = self.client.post(url, {'username': 'client', 'password': 'Test-only-Password-482!'})
        self.assertContains(response, '登入嘗試過多')
        self.assertNotIn('_auth_user_id', self.client.session)

    @override_settings(EMAIL_HOST='')
    def test_password_reset_reports_unconfigured_delivery(self):
        response = self.client.post(reverse('password_reset'), {'email': 'a@example.com'})
        self.assertContains(response, '尚未啟用寄信服務')

    def test_retention_dry_run_and_shared_revision_preservation(self):
        versions = [self.publish() for _ in range(3)]
        old = timezone.now() - timedelta(days=45)
        ImportVersion.objects.filter(pk__in=[v.pk for v in versions]).update(created_at=old)
        call_command('prune_imports', stdout=io.StringIO())
        self.assertEqual(ImportVersion.objects.count(), 3)
        call_command('prune_imports', apply=True, stdout=io.StringIO())
        self.project.refresh_from_db()
        self.assertTrue(ImportVersion.objects.filter(pk=self.project.current_version_id).exists())
        self.assertEqual(RecordRevision.objects.count(), 3)

    def test_week_and_month_boundaries(self):
        rows = [{'date': '2026-12-06'}, {'date': '2026-12-07'}]
        weekly = trend(rows, date(2026, 12, 1), date(2026, 12, 8), 'week')
        self.assertEqual([r['value'] for r in weekly], [1, 1])
        self.assertEqual(trend(rows, date(2026, 12, 1), date(2026, 12, 8), 'month')[0]['value'], 2)

    def test_download_sample_and_template_with_special_brand_chars(self):
        from listening.excel import parse_workbook
        self.project.primary_brand = 'LG/冷氣:2026*?'
        self.project.save(update_fields=['primary_brand'])
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('download_sample', args=[self.project.pk])).status_code, 403)
        self.client.force_login(self.employee)
        upload_page = self.client.get(reverse('upload', args=[self.project.pk]))
        self.assertContains(upload_page, reverse('download_sample', args=[self.project.pk]))
        template_resp = self.client.get(reverse('download_template', args=[self.project.pk]))
        self.assertEqual(template_resp.status_code, 200)
        self.assertEqual(b''.join(template_resp.streaming_content)[:2], b'PK')
        sample_resp = self.client.get(reverse('download_sample', args=[self.project.pk]))
        self.assertEqual(sample_resp.status_code, 200)
        sample_bytes = b''.join(sample_resp.streaming_content)
        records, review = parse_workbook(io.BytesIO(sample_bytes))
        self.assertEqual(review['counts'], {'voice': 2, 'competitor': 1, 'execution': 1})
        self.assertEqual(review['ratings'], [])
        self.assertEqual(len(records), 4)

    def test_project_edit_preserves_disabled_member_assignment(self):
        self.customer.is_active = False
        self.customer.save(update_fields=['is_active'])
        self.client.force_login(self.manager)
        response = self.client.get(reverse('project_edit', args=[self.project.pk]))
        self.assertContains(response, '已停用')
        post = self.client.post(reverse('project_edit', args=[self.project.pk]), {
            'name': 'LG 測試專案更新',
            'client': '測試客戶',
            'primary_brand': 'LG',
            'description': '更新說明',
            'active': 'on',
            'members': [self.customer.pk, self.employee.pk],
        })
        self.assertEqual(post.status_code, 302)
        self.assertTrue(self.project.members.filter(pk=self.customer.pk).exists())

    def test_rating_filter_does_not_zero_competitor_or_execution(self):
        self.publish()
        self.client.force_login(self.customer)
        overview = self.client.get(reverse('project_data', args=[self.project.pk]), {'rating': '負評'})
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.context['stats']['voice'], 1)
        self.assertEqual(overview.context['stats']['execution'], 1)
        comp = self.client.get(reverse('project_section', args=[self.project.pk, 'competition']), {'rating': '負評'})
        self.assertEqual(comp.status_code, 200)
        self.assertEqual(dict(comp.context['brands']), {'LG': 1, '國際牌': 1})

    @override_settings(TRUST_CF_CONNECTING_IP=True)
    def test_login_lockout_uses_cf_connecting_ip_when_trusted(self):
        url = reverse('login')
        for _ in range(5):
            self.client.post(url, {'username': 'client', 'password': 'wrong'}, HTTP_CF_CONNECTING_IP='203.0.113.10')
        blocked = self.client.post(url, {'username': 'client', 'password': 'Test-only-Password-482!'}, HTTP_CF_CONNECTING_IP='203.0.113.10')
        self.assertContains(blocked, '登入嘗試過多')
        other_ip = self.client.post(url, {'username': 'client', 'password': 'Test-only-Password-482!'}, HTTP_CF_CONNECTING_IP='203.0.113.20')
        self.assertEqual(other_ip.status_code, 302)

    def test_security_headers_streaming_csv_and_historical_record_detail(self):
        first = self.publish(replies=5)
        self.publish(replies=12)
        self.client.force_login(self.customer)
        record = first.records.get(kind='voice')
        detail = self.client.get(reverse('record_detail', args=[self.project.pk, record.pk]), {'version': str(first.pk)})
        self.assertEqual(detail.status_code, 200)
        self.assertIn('Content-Security-Policy', detail)
        self.assertEqual(detail.context['version_arg'], f'version={first.pk}')
        csv_resp = self.client.get(reverse('export_csv', args=[self.project.pk]))
        self.assertEqual(csv_resp.status_code, 200)
        body = b''.join(csv_resp.streaming_content).decode('utf-8-sig')
        self.assertIn('洗衣機推薦', body)

    def test_password_rule_allows_8_chars_and_email_username(self):
        self.client.force_login(self.manager)
        response = self.client.post(reverse('account_create'), {
            'username': 'rex@buzzmaker.com.tw',
            'first_name': 'Rex',
            'email': 'rex@buzzmaker.com.tw',
            'role': 'employee',
            'is_active': 'on',
            'password': 'Rex2026!',
            'password_confirm': 'Rex2026!',
            'projects': [self.project.pk],
        })
        self.assertEqual(response.status_code, 302)
        user = User.objects.get(username='rex@buzzmaker.com.tw')
        self.assertTrue(user.check_password('Rex2026!'))
        # 少於 8 字元仍必須被拒絕
        short_form = AccountForm({
            'username': 'short@example.com',
            'first_name': 'Short',
            'email': 'short@example.com',
            'role': 'customer',
            'is_active': 'on',
            'password': 'Ab1234!',
            'password_confirm': 'Ab1234!',
        }, actor=self.manager)
        self.assertFalse(short_form.is_valid())

    def test_manager_can_create_demo_project_and_non_managers_forbidden(self):
        self.client.force_login(self.customer)
        self.assertEqual(self.client.post(reverse('project_create_demo')).status_code, 403)
        self.client.force_login(self.employee)
        self.assertEqual(self.client.post(reverse('project_create_demo')).status_code, 403)
        self.client.force_login(self.manager)
        first_resp = self.client.post(reverse('project_create_demo'))
        self.assertEqual(first_resp.status_code, 302)
        demo = Project.objects.get(name='NovaHome 智慧家電（Demo）')
        self.assertIsNotNone(demo.current_version)
        self.assertEqual(demo.current_version.records.filter(kind='voice').count(), 52)
        self.assertEqual(demo.current_version.records.filter(kind='competitor').count(), 30)
        self.assertEqual(demo.current_version.records.filter(kind='execution').count(), 15)
        self.assertTrue(AuditEvent.objects.filter(project=demo, action='demo_project_created').exists())
        # 重複建立時應自動加上編號
        second_resp = self.client.post(reverse('project_create_demo'))
        self.assertEqual(second_resp.status_code, 302)
        self.assertTrue(Project.objects.filter(name='NovaHome 智慧家電（Demo #2）').exists())
        # Demo 專案預設不會自動授權給一般客戶
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('project_data', args=[demo.pk])).status_code, 404)

    def test_brand_badge_single_customer_redirect_and_today_filter(self):
        self.assertEqual(Project(name='A', client='A', primary_brand='NovaHome').brand_badge, 'NH')
        self.assertEqual(Project(name='B', client='B', primary_brand='LG').brand_badge, 'LG')
        self.assertEqual(Project(name='C', client='C', primary_brand='Buzz Maker').brand_badge, 'BM')
        self.assertEqual(Project(name='D', client='D', primary_brand='博創行銷').brand_badge, '博創')
        # 單一專案客戶直導總覽並含「今日」快篩按鈕
        self.client.force_login(self.customer)
        single = self.client.get(reverse('projects'), follow=True)
        self.assertRedirects(single, reverse('project_data', args=[self.project.pk]))
        self.assertContains(single, 'data-quick-range="today"')
        # 多專案客戶維持顯示專案列表頁
        second = Project.objects.create(name='第二專案', client='測試客戶', primary_brand='NovaHome')
        second.members.add(self.customer)
        multi = self.client.get(reverse('projects'))
        self.assertEqual(multi.status_code, 200)
        self.assertContains(multi, 'NH')

    def test_keep_existing_with_fuzzy_update_and_hide_when_no_removed(self):
        from .factories import mutate_workbook
        # 首次上傳：沒有缺少舊紀錄，表單不應出現 keep_existing 警示框
        first_draft = self.stage()
        self.client.force_login(self.employee)
        review_page = self.client.get(reverse('import_review', args=[self.project.pk, first_draft.pk]))
        self.assertNotContains(review_page, 'bm-danger-box')
        self.assertContains(review_page, self.project.name)
        publish_import(first_draft, self.employee, {'負面': '負評'})

        # 第二次上傳：拿掉原本 voice 紀錄（缺少 1 筆），並把平衡置入內文改 1 個錯字（小幅修改應視為更新而非重複）
        def tweak_exec(w):
            w['LG聲量'].delete_rows(2, 1)
            w['平衡置入']['F2'].value = '範例執行內容！'
        raw2 = mutate_workbook(workbook_bytes(rating='負評'), tweak_exec)
        self.project.refresh_from_db()
        second_draft = stage_import(self.project, self.employee, SimpleUploadedFile('partial.xlsx', raw2))
        review_page2 = self.client.get(reverse('import_review', args=[self.project.pk, second_draft.pk]))
        self.assertContains(review_page2, 'bm-danger-box')
        self.assertContains(review_page2, '是否保留舊資料僅追加上傳筆數')
        # 保持預設勾選 keep_existing 送出
        post = self.client.post(reverse('import_review', args=[self.project.pk, second_draft.pk]), {
            'confirm_scope': 'on',
            'keep_existing': 'on',
        })
        self.assertEqual(post.status_code, 302)
        self.project.refresh_from_db()
        # 原本那筆 voice 舊紀錄有被保留，且平衡置入沒有變成 2 筆重複（小幅改錯字被覆蓋更新）
        self.assertEqual(self.project.current_version.records.filter(kind='voice').count(), 1)
        self.assertEqual(self.project.current_version.records.filter(kind='execution').count(), 1)
        self.assertEqual(self.project.current_version.records.get(kind='execution').payload['body'], '範例執行內容！')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_HOST='smtp.example.test')
    def test_publish_sends_individual_notification_emails_to_customers(self):
        from django.core import mail
        self.customer.email = 'client1@example.com'
        self.customer.save(update_fields=['email'])
        c2 = User.objects.create_user('client2', password='Test-only-Password-482!', role='customer', email='client2@example.com', company='測試公司')
        self.project.members.add(c2)
        draft = self.stage(rating='負評')
        self.client.force_login(self.employee)
        resp = self.client.post(reverse('import_review', args=[self.project.pk, draft.pk]), {
            'confirm_scope': 'on',
            'notify_customers': 'on',
        })
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual([m.to for m in mail.outbox], [['client1@example.com'], ['client2@example.com']])
        self.assertIn(self.project.name, mail.outbox[0].subject)
        self.assertTrue(AuditEvent.objects.filter(project=self.project, action='update_email_sent').exists())

    def test_pn_ratio_tooltips_clickable_cards_and_audit_chinese_summary(self):
        self.client.force_login(self.manager)
        # 建立 Demo 專案（含 52 篇聲量與已發布 AI 摘要）
        self.client.post(reverse('project_create_demo'))
        demo = Project.objects.get(name='NovaHome 智慧家電（Demo）')
        dash = self.client.get(reverse('project_data', args=[demo.pk]))
        self.assertEqual(dash.status_code, 200)
        self.assertContains(dash, '目前資料更新至')
        self.assertContains(dash, 'PN 比')
        self.assertContains(dash, '本數字為所有指定關鍵字的輿情總數')
        self.assertContains(dash, 'PN 值代表正負面比例')
        self.assertContains(dash, 'AI 輿情摘要與可能提醒')
        self.assertContains(dash, reverse('project_ai', args=[demo.pk]))
        # 驗證操作紀錄已轉為繁體中文摘要
        audit_page = self.client.get(reverse('audit'))
        self.assertContains(audit_page, '建立 Demo 示範專案')
        self.assertContains(audit_page, '發布數據版本')
        self.assertNotContains(audit_page, 'demo_project_created')

    def test_two_tier_customer_management_and_ai_draft_publish_workflow(self):
        from unittest.mock import patch
        from listening.models import AISettings, ProjectAIAnalysis
        # 客戶帳號兩層管理（公司 -> 帳號）
        self.client.force_login(self.manager)
        create_c = self.client.post(reverse('customer_create'), {
            'company': '台灣博創客戶A',
            'username': 'vip@clienta.com',
            'first_name': '王小明',
            'email': 'vip@clienta.com',
            'is_active': 'on',
            'password': 'VipPass2026!',
            'password_confirm': 'VipPass2026!',
            'projects': [self.project.pk],
        })
        self.assertEqual(create_c.status_code, 302)
        cust_page = self.client.get(reverse('customers'), {'company': '台灣博創客戶A'})
        self.assertContains(cust_page, '台灣博創客戶A')
        self.assertContains(cust_page, '王小明')
        # 非管理員不可存取 API 設定與 AI 分析設定
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse('api_settings')).status_code, 403)
        self.assertEqual(self.client.get(reverse('project_ai', args=[self.project.pk])).status_code, 403)
        # 管理員設定加密 API Key 與價格
        self.client.force_login(self.manager)
        save_api = self.client.post(reverse('api_settings'), {
            'enabled': 'on',
            'provider': 'gemini',
            'api_key': 'AIzaSyTestSecretKey9876543210',
            'model_name': 'gemini-2.5-flash',
            'base_url': '',
            'thinking_level': 'off',
            'input_price_per_million': '0.3000',
            'output_price_per_million': '2.5000',
        })
        self.assertEqual(save_api.status_code, 302)
        cfg = AISettings.get_solo()
        self.assertNotIn('AIzaSyTestSecretKey9876543210', cfg.api_key_encrypted)
        self.assertIn('••••', cfg.api_key_hint)
        self.assertEqual(cfg.model_prices['gemini:gemini-2.5-flash']['in'], 0.3)
        # 切換到 Anthropic 儲存時不可覆蓋原本 Gemini 金鑰
        self.client.post(reverse('api_settings'), {
            'enabled': 'on',
            'provider': 'anthropic',
            'api_key': 'sk-ant-test-9999999999',
            'model_name': 'claude-sonnet-4-5',
            'base_url': '',
            'thinking_level': 'low',
            'input_price_per_million': '3.0',
            'output_price_per_million': '15.0',
        })
        cfg.refresh_from_db()
        self.assertTrue(cfg.provider_configs['gemini']['api_key_encrypted'])
        self.assertTrue(cfg.provider_configs['anthropic']['api_key_encrypted'])
        # 測試即時讀取模型清單 API
        with patch('listening.views.list_provider_models', return_value=['gemini-2.5-flash', 'gemini-2.5-pro']):
            models_resp = self.client.get(reverse('api_settings_models'), {'provider': 'gemini'})
            self.assertEqual(models_resp.status_code, 200)
            self.assertEqual(models_resp.json()['models'], ['gemini-2.5-flash', 'gemini-2.5-pro'])
        # 驗證 Gemini 回傳含 thought 思考片段時會過濾思考文字且不回空字串
        from listening.ai_service import _call_once
        fake_gemini = {
            'candidates': [{'content': {'parts': [{'text': '內部思考...', 'thought': True}, {'text': '連線成功'}]}}],
            'usageMetadata': {'promptTokenCount': 12, 'candidatesTokenCount': 4, 'thoughtsTokenCount': 20},
        }
        with patch('listening.ai_service._http_request', return_value=fake_gemini):
            txt, in_t, out_t = _call_once('gemini', '', 'k', 'gemini-2.5-flash', 'test', 1024, {'thinkingBudget': 0})
            self.assertEqual(txt, '連線成功')
            self.assertEqual((in_t, out_t), (12, 24))
        # 發布專案資料並執行兩段式 AI 分析（草稿不直接上前台，確認發布才上前台）
        self.publish()
        with patch('listening.ai_service.call_ai_model', return_value=('{"summary":"• AI 摘要初稿","alerts":"• AI 風險提醒初稿"}', 1200, 300)):
            gen = self.client.post(reverse('project_ai', args=[self.project.pk]), {'mode': 'analyze', 'period': 'month'})
            self.assertEqual(gen.status_code, 302)
        analysis = ProjectAIAnalysis.objects.get(project=self.project)
        self.assertFalse(analysis.published)
        self.assertIn('AI 摘要初稿', analysis.draft_summary)
        # 前台尚未顯示草稿
        self.assertNotContains(self.client.get(reverse('project_data', args=[self.project.pk])), 'AI 摘要初稿')
        # 管理員微調後確認發布至前台
        pub = self.client.post(reverse('project_ai', args=[self.project.pk]), {
            'mode': 'publish',
            'summary': '• 管理員審閱後的正式摘要',
            'alerts': '• 管理員審閱後的提醒事項',
        })
        self.assertEqual(pub.status_code, 302)
        self.assertContains(self.client.get(reverse('project_data', args=[self.project.pk])), '管理員審閱後的正式摘要')

    @override_settings(EMAIL_HOST='smtp.example.test', EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
    def test_email_templates_management_and_delivery(self):
        """管理員可在後台編輯信件範本（位於 API 設定左側）、寄送測試信，並實際套用於更新通知與密碼重設信。"""
        from django.core import mail

        self.customer.email = 'client@example.test'
        self.customer.save(update_fields=['email'])

        # 非管理員不可存取
        self.client.force_login(self.employee)
        self.assertEqual(self.client.get(reverse('email_templates')).status_code, 403)

        self.client.force_login(self.manager)
        page = self.client.get(reverse('email_templates'))
        self.assertEqual(page.status_code, 200)
        html = page.content.decode('utf-8')
        # 驗證導覽列「信件範本」排在「API 設定」左側
        self.assertLess(html.index('>信件範本<'), html.index('>API 設定<'))

        # 儲存自訂範本（含自訂大括號文字以確保不拋錯）
        save_resp = self.client.post(reverse('email_templates'), {
            'update_subject': '【自訂通知】{專案名稱} 截至 {結束日期}',
            'update_body': '親愛的 {客戶名稱}，品牌聲量 {品牌篇數} 篇，連結：{專案連結}（保留字元 {未定義}）',
            'reset_subject': '【自訂重設】請重設密碼',
            'reset_body': '嗨 {姓名}（{帳號}），重設網址：{重設連結}',
        })
        self.assertEqual(save_resp.status_code, 302)

        # 1) 寄送測試信
        mail.outbox.clear()
        test_resp = self.client.post(reverse('email_templates_test'), {
            'template_kind': 'update',
            'recipient': 'tester@example.test',
        })
        self.assertEqual(test_resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(mail.outbox[0].subject.startswith('【測試】【自訂通知】'))
        self.assertEqual(mail.outbox[0].to, ['tester@example.test'])

        # 2) 實際發布專案時套用自訂更新通知信範本
        mail.outbox.clear()
        version = self.publish()
        from listening.services import send_project_update_notifications
        res = send_project_update_notifications(self.project, version, self.manager)
        self.assertEqual(res['status'], 'sent')
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn('【自訂通知】LG 測試專案', mail.outbox[0].subject)
        self.assertIn('親愛的', mail.outbox[0].body)
        self.assertIn('（保留字元 {未定義}）', mail.outbox[0].body)

        # 3) 忘記密碼時套用自訂密碼重設信範本
        mail.outbox.clear()
        self.client.logout()
        reset_resp = self.client.post(reverse('password_reset'), {'email': self.customer.email})
        self.assertEqual(reset_resp.status_code, 302)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].subject, '【自訂重設】請重設密碼')
        self.assertIn(self.customer.username, mail.outbox[0].body)
        self.assertIn('/accounts/reset/', mail.outbox[0].body)

        # 4) 還原預設範本
        self.client.force_login(self.manager)
        restore_resp = self.client.post(reverse('email_templates'), {'mode': 'reset_defaults'})
        self.assertEqual(restore_resp.status_code, 302)
        from listening.models import EmailTemplateSettings
        tpl = EmailTemplateSettings.get_solo()
        self.assertIn('【BuzzMaker 輿情更新】', tpl.update_subject)
        self.assertEqual(tpl.reset_subject, 'Social Listening 密碼重設')

    def test_login_page_has_mobile_brand_block_for_compact_mobile_view(self):
        """登入頁保留桌機品牌圖並提供手機版精簡頂部標頭。"""
        resp = self.client.get(reverse('login'))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'bm-login-mobile-brand')
        self.assertContains(resp, 'bm-official-logo')

    def test_omitting_execution_sheet_preserves_existing_execution_records(self):
        """上傳不含「平衡置入」分頁的 Excel 時，不誤判為缺少舊紀錄，且發布後自動保留既有平衡置入資料。"""
        from listening.tests.factories import mutate_workbook

        # 第一次發布完整 4 張工作表（含 1 筆平衡置入）
        first = self.publish(replies=1)
        self.assertEqual(first.records.filter(kind='execution').count(), 1)

        # 第二次上傳僅含「聲量 / 內文一覽 / 競品聲量」且更新回應數
        def drop_exec(w):
            w['LG聲量'].title = '聲量'
            w['LG內文一覽'].title = '內文一覽'
            del w['平衡置入']

        raw_no_exec = mutate_workbook(workbook_bytes(replies=9), drop_exec)
        draft = stage_import(self.project, self.employee, SimpleUploadedFile('no_exec.xlsx', raw_no_exec))
        self.assertEqual(draft.summary['removed'], 0)
        self.assertEqual(draft.review['skipped_optional'], ['execution'])

        published = publish_import(draft, self.employee, {'負面': '負評'})
        self.assertEqual(published.records.filter(kind='execution').count(), 1)
        self.assertEqual(published.review['counts'].get('execution'), 1)
        self.assertEqual(published.records.get(kind='voice').payload['replies'], 9)

    def test_ai_analysis_three_period_tabs_hide_unpublished_periods(self):
        """AI 輿情摘要支援本週／本月／本季獨立發布與切換，未新增或隱藏的區間不會出現在前台分頁中。"""
        self.publish()
        self.client.force_login(self.manager)
        # 尚未發布任何區間時，前台不顯示 AI 卡片
        resp0 = self.client.get(reverse('project_data', args=[self.project.pk]))
        self.assertNotContains(resp0, 'data-ai-tabs-root')

        # 僅發布「本月」→ 前台只顯示「本月」分頁，不顯示「本週」「本季」
        self.client.post(reverse('project_ai', args=[self.project.pk]), {
            'mode': 'publish',
            'period': 'month',
            'summary': '• 本月專屬摘要內容',
            'alerts': '• 本月專屬提醒內容',
        })
        resp1 = self.client.get(reverse('project_data', args=[self.project.pk]))
        self.assertContains(resp1, 'data-ai-tab="month"')
        self.assertNotContains(resp1, 'data-ai-tab="week"')
        self.assertNotContains(resp1, 'data-ai-tab="quarter"')

        # 再發布「本週」與「本季」→ 三個分頁同時存在且順序為 本週 → 本月 → 本季
        self.client.post(reverse('project_ai', args=[self.project.pk]), {
            'mode': 'publish',
            'period': 'week',
            'summary': '• 本週專屬摘要內容',
            'alerts': '• 本週專屬提醒內容',
        })
        self.client.post(reverse('project_ai', args=[self.project.pk]), {
            'mode': 'publish',
            'period': 'quarter',
            'summary': '• 本季專屬摘要內容',
            'alerts': '',
        })
        resp3 = self.client.get(reverse('project_data', args=[self.project.pk]))
        html3 = resp3.content.decode('utf-8')
        self.assertIn('data-ai-tab="week"', html3)
        self.assertIn('data-ai-tab="month"', html3)
        self.assertIn('data-ai-tab="quarter"', html3)
        self.assertLess(html3.index('data-ai-tab="week"'), html3.index('data-ai-tab="month"'))
        self.assertLess(html3.index('data-ai-tab="month"'), html3.index('data-ai-tab="quarter"'))

        # 隱藏「本週」後，僅剩「本月」「本季」
        self.client.post(reverse('project_ai', args=[self.project.pk]), {
            'mode': 'unpublish',
            'period': 'week',
        })
        resp2 = self.client.get(reverse('project_data', args=[self.project.pk]))
        self.assertNotContains(resp2, 'data-ai-tab="week"')
        self.assertContains(resp2, 'data-ai-tab="month"')
        self.assertContains(resp2, 'data-ai-tab="quarter"')

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', EMAIL_HOST='smtp.example.test')
    def test_stale_date_warning_box_and_notify_checkbox_defaults_unchecked(self):
        """預覽頁應展開偏舊日期警示框，且即使設定 SMTP，客戶通知信核取方塊仍預設不勾選。"""
        from listening.tests.factories import mutate_workbook
        stale_day = (timezone.localdate() - timedelta(days=800)).isoformat()
        raw = mutate_workbook(workbook_bytes(), lambda w: setattr(w['LG聲量']['A2'], 'value', stale_day))
        self.client.force_login(self.employee)
        upload_resp = self.client.post(reverse('upload', args=[self.project.pk]), {'file': SimpleUploadedFile('stale.xlsx', raw)})
        self.assertEqual(upload_resp.status_code, 302)
        review_resp = self.client.get(upload_resp['Location'])
        self.assertEqual(review_resp.status_code, 200)
        self.assertContains(review_resp, 'bm-warn-box')
        self.assertContains(review_resp, stale_day)
        self.assertFalse(review_resp.context['form'].fields['notify_customers'].initial)

    def test_future_date_rejected_on_upload(self):
        """超過今日 + 1 天的未來日期於上傳即直接阻擋。"""
        from listening.tests.factories import mutate_workbook
        future_day = (timezone.localdate() + timedelta(days=365)).isoformat()
        raw = mutate_workbook(workbook_bytes(), lambda w: setattr(w['LG聲量']['A2'], 'value', future_day))
        self.client.force_login(self.employee)
        resp = self.client.post(reverse('upload', args=[self.project.pk]), {'file': SimpleUploadedFile('future.xlsx', raw)})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, '異常日期')
        self.assertContains(resp, future_day)

    def test_no_new_data_button_works_for_blank_and_existing_projects(self):
        """「本日無新增資料」支援空白專案與既有專案，推進更新日期、顯示副標註記且無原檔下載。"""
        today_iso = timezone.localdate().isoformat()
        # 1. 全新空白專案可直接確認本日無新增資料
        self.client.force_login(self.employee)
        resp_blank = self.client.post(reverse('upload_no_new_data', args=[self.project.pk]))
        self.assertEqual(resp_blank.status_code, 302)
        dash_blank = self.client.get(reverse('project_data', args=[self.project.pk]))
        self.assertContains(dash_blank, f'目前資料更新至 {today_iso}（本日無新增資料）')
        self.assertEqual(dash_blank.context['stats']['voice'], 0)
        v_blank = self.project.versions.first()
        self.assertEqual(self.client.get(reverse('download_original', args=[self.project.pk, v_blank.pk])).status_code, 404)

        # 2. 先發布舊資料後，再點本日無新增資料：保留所有既有紀錄並推進日期至今日
        self.publish()
        resp_keep = self.client.post(reverse('upload_no_new_data', args=[self.project.pk]))
        self.assertEqual(resp_keep.status_code, 302)
        dash_keep = self.client.get(reverse('project_data', args=[self.project.pk]))
        self.assertContains(dash_keep, f'目前資料更新至 {today_iso}（本日無新增資料）')
        self.assertEqual(dash_keep.context['stats']['voice'], 1)
        self.assertEqual(dash_keep.context['filter'].cleaned_data['end'].isoformat(), today_iso)
        self.assertTrue(AuditEvent.objects.filter(project=self.project, action='import_no_new_data').exists())

    def test_archived_projects_visibility_and_readonly_for_staff_and_managers(self):
        """封存專案移至專屬頁：客戶不可見，授權員工與管理員可見但連管理員一併鎖定唯讀。"""
        version = self.publish()
        record = version.records.get(kind='voice')
        self.project.active = False
        self.project.save(update_fields=['active'])

        # 客戶：看不到封存專案頁（403）也看不到停用專案（404）
        self.client.force_login(self.customer)
        self.assertEqual(self.client.get(reverse('archived_projects')).status_code, 403)
        self.assertEqual(self.client.get(reverse('project_data', args=[self.project.pk])).status_code, 404)

        # 未授權員工：封存專案頁 200 但看不到此專案
        other_emp = User.objects.create_user('emp-other', password='Test-only-Password-482!', role='employee', email='other@example.com')
        self.client.force_login(other_emp)
        resp_other = self.client.get(reverse('archived_projects'))
        self.assertEqual(resp_other.status_code, 200)
        self.assertNotContains(resp_other, self.project.name)

        # 授權員工：專案列表不出現，封存專案頁可見且可檢視數據，但寫入操作一律 403
        self.client.force_login(self.employee)
        self.assertNotContains(self.client.get(reverse('projects')), self.project.name)
        self.assertContains(self.client.get(reverse('archived_projects')), self.project.name)
        self.assertEqual(self.client.get(reverse('project_data', args=[self.project.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse('upload', args=[self.project.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('upload_no_new_data', args=[self.project.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('record_edit', args=[self.project.pk, record.pk]), {'url': 'https://example.com/x'}).status_code, 403)

        # 管理員：封存專案亦鎖定唯讀（上傳與編輯皆 403），但仍可進入設定與授權重新啟用
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get(reverse('projects')), self.project.name)
        self.assertContains(self.client.get(reverse('archived_projects')), self.project.name)
        self.assertEqual(self.client.get(reverse('upload', args=[self.project.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse('record_edit', args=[self.project.pk, record.pk]), {'url': 'https://example.com/x'}).status_code, 403)
        self.assertEqual(self.client.get(reverse('project_edit', args=[self.project.pk])).status_code, 200)

    def test_single_record_manual_edit_screenshots_field_lock_and_unlock(self):
        """單篇手動編輯連結／評價／內文＋上傳截圖（最多 5 張），欄位鎖定不被後續 Excel 蓋掉，但回應數持續更新。"""
        from listening.models import RecordOverride, RecordScreenshot
        from listening.tests.factories import mutate_workbook
        png_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 32
        version = self.publish(replies=5, rating='負評', body='原始內文')
        record = version.records.get(kind='voice')

        self.client.force_login(self.employee)
        # 拒絕偽造圖片（SVG）
        bad_shot = SimpleUploadedFile('xss.svg', b'<svg><script>alert(1)</script></svg>', content_type='image/svg+xml')
        resp_bad = self.client.post(reverse('record_edit', args=[self.project.pk, record.pk]), {
            'url': 'https://www.ptt.cc/bbs/E-appliance/M.9999.A.001.html',
            'rating': '正評',
            'body': '手動補貼完整內文',
            'screenshots': [bad_shot],
        })
        self.assertEqual(resp_bad.status_code, 400)
        self.assertContains(resp_bad, 'PNG、JPG 或 WebP', status_code=400)

        # 正常編輯連結／評價／內文並上傳 2 張 PNG 截圖
        shot1 = SimpleUploadedFile('shot1.png', png_bytes, content_type='image/png')
        shot2 = SimpleUploadedFile('shot2.png', png_bytes, content_type='image/png')
        resp_ok = self.client.post(reverse('record_edit', args=[self.project.pk, record.pk]), {
            'url': 'https://www.ptt.cc/bbs/E-appliance/M.9999.A.001.html',
            'rating': '正評',
            'body': '手動補貼完整內文',
            'screenshots': [shot1, shot2],
        })
        self.assertEqual(resp_ok.status_code, 302)
        self.project.refresh_from_db()
        updated_rec = self.project.current_version.records.get(kind='voice')
        self.assertEqual(updated_rec.payload['rating'], '正評')
        self.assertEqual(updated_rec.payload['body'], '手動補貼完整內文')
        self.assertEqual(updated_rec.payload['url'], 'https://www.ptt.cc/bbs/E-appliance/M.9999.A.001.html')
        self.assertEqual(RecordScreenshot.objects.filter(override__project=self.project).count(), 2)

        # 客戶檢視：可看到修正後的內容與截圖，且不顯示「已手動鎖定」內部標記
        self.client.force_login(self.customer)
        cust_detail = self.client.get(reverse('record_detail', args=[self.project.pk, updated_rec.pk]))
        self.assertContains(cust_detail, '手動補貼完整內文')
        self.assertContains(cust_detail, '文章截圖（2 張）')
        self.assertNotContains(cust_detail, '已手動鎖定')
        shot_obj = RecordScreenshot.objects.filter(override__project=self.project).first()
        self.assertEqual(self.client.get(reverse('record_screenshot', args=[self.project.pk, shot_obj.pk])).status_code, 200)

        # 上傳超過 5 張截圖（已有 2 張再加 4 張）應被阻擋
        self.client.force_login(self.employee)
        extra_shots = [SimpleUploadedFile(f'e{i}.png', png_bytes, content_type='image/png') for i in range(4)]
        resp_over = self.client.post(reverse('record_edit', args=[self.project.pk, updated_rec.pk]), {
            'url': updated_rec.payload['url'],
            'rating': '正評',
            'body': '手動補貼完整內文',
            'screenshots': extra_shots,
        })
        self.assertEqual(resp_over.status_code, 400)
        self.assertContains(resp_over, '最多僅可上傳 5 張', status_code=400)

        # 再次上傳新版 Excel（回應數從 5 增為 88，連結／評價／內文為舊資料）→ 鎖定欄位不被蓋掉，但回應數更新為 88！
        self.publish(replies=88, rating='負評', body='新檔舊內文')
        self.project.refresh_from_db()
        after_reupload = self.project.current_version.records.get(kind='voice')
        self.assertEqual(after_reupload.payload['replies'], 88)
        self.assertEqual(after_reupload.payload['rating'], '正評')
        self.assertEqual(after_reupload.payload['body'], '手動補貼完整內文')
        self.assertEqual(after_reupload.payload['url'], 'https://www.ptt.cc/bbs/E-appliance/M.9999.A.001.html')

        # 即使新 Excel 也改成使用「修改後的新連結」，透過 alt_record_key 依然對齊為同一篇（總數維持 1 篇）
        def switch_to_new_url(w):
            w['LG聲量']['D2'].hyperlink = 'https://www.ptt.cc/bbs/E-appliance/M.9999.A.001.html'
            w['LG內文一覽']['C2'].hyperlink = 'https://www.ptt.cc/bbs/E-appliance/M.9999.A.001.html'
            w['LG聲量']['E2'].value = 120
        raw_alt = mutate_workbook(workbook_bytes(rating='負評', body='換連結後的舊內文'), switch_to_new_url)
        draft_alt = stage_import(self.project, self.employee, SimpleUploadedFile('alt.xlsx', raw_alt))
        publish_import(draft_alt, self.employee, {}, confirm_removed=True)
        self.project.refresh_from_db()
        self.assertEqual(self.project.current_version.records.filter(kind='voice').count(), 1)
        alt_rec = self.project.current_version.records.get(kind='voice')
        self.assertEqual(alt_rec.payload['replies'], 120)
        self.assertEqual(alt_rec.payload['body'], '手動補貼完整內文')

        # 解除鎖定後，日後上傳新 Excel 可重新更新評價與內文，並保留既有截圖
        unlock_resp = self.client.post(reverse('record_unlock', args=[self.project.pk, alt_rec.pk]))
        self.assertEqual(unlock_resp.status_code, 302)
        self.publish(replies=150, rating='負評', body='解除鎖定後的新內文')
        self.project.refresh_from_db()
        unlocked_rec = self.project.current_version.records.get(kind='voice')
        self.assertEqual(unlocked_rec.payload['rating'], '負評')
        self.assertEqual(unlocked_rec.payload['body'], '解除鎖定後的新內文')
        self.assertEqual(RecordScreenshot.objects.filter(override__project=self.project).count(), 2)
        self.assertTrue(RecordOverride.objects.filter(project=self.project).exists())

    def test_online_backup_create_download_restore_and_five_day_retention(self):
        """管理員可線上建立／下載／還原完整備份（含資料庫與截圖），並自動清理超過 5 天的自動備份。"""
        import tempfile
        from pathlib import Path
        from listening.backup_service import create_backup, prune_old_backups
        from listening.models import RecordScreenshot

        with tempfile.TemporaryDirectory() as backup_dir:
            with override_settings(BACKUP_ROOT=Path(backup_dir), BACKUP_RETENTION_DAYS=5):
                # 1. 非管理員無法存取備份頁
                self.client.force_login(self.employee)
                self.assertEqual(self.client.get(reverse('backups')).status_code, 403)

                # 2. 先建立資料與一張截圖，接著一鍵建立手動備份並下載
                version = self.publish(body='備份前的重要內文')
                rec = version.records.get(kind='voice')
                png_bytes = b'\x89PNG\r\n\x1a\n' + b'\x00' * 40
                self.client.force_login(self.manager)
                self.client.post(reverse('record_edit', args=[self.project.pk, rec.pk]), {
                    'url': 'https://example.com/saved-url',
                    'rating': '正評',
                    'body': '備份前的鎖定內文',
                    'screenshots': [SimpleUploadedFile('backup-shot.png', png_bytes, content_type='image/png')],
                })
                create_resp = self.client.post(reverse('backup_create'))
                self.assertEqual(create_resp.status_code, 302)
                page = self.client.get(reverse('backups'))
                self.assertEqual(page.status_code, 200)
                backup_items = page.context['backups']
                self.assertEqual(len(backup_items), 1)
                fname = backup_items[0]['filename']
                dl = self.client.get(reverse('backup_download', args=[fname]))
                self.assertEqual(dl.status_code, 200)
                zip_bytes = b''.join(dl.streaming_content)

                # 3. 故意破壞資料（新增其他專案＋把既有專案改名）
                Project.objects.create(name='還原後應消失的臨時專案', client='臨時')
                self.project.name = '被誤改的專案名'
                self.project.save(update_fields=['name'])

                # 4. 密碼錯誤或確認字錯誤應拒絕還原（400）
                bad_restore = self.client.post(reverse('backup_restore_server'), {
                    'filename': fname,
                    'password': 'WrongPassword!',
                    'confirm_text': 'RESTORE',
                })
                self.assertEqual(bad_restore.status_code, 400)
                self.assertEqual(Project.objects.get(pk=self.project.pk).name, '被誤改的專案名')

                # 5. 正確密碼＋RESTORE 透過「上傳 .zip」還原（同時驗證還原前安全快照與截圖完整復原）
                ok_restore = self.client.post(reverse('backup_restore_upload'), {
                    'backup_file': SimpleUploadedFile(fname, zip_bytes, content_type='application/zip'),
                    'password': 'Test-only-Password-482!',
                    'confirm_text': 'RESTORE',
                })
                self.assertEqual(ok_restore.status_code, 302)
                self.assertEqual(Project.objects.get(pk=self.project.pk).name, 'LG 測試專案')
                self.assertFalse(Project.objects.filter(name='還原後應消失的臨時專案').exists())
                restored_shot = RecordScreenshot.objects.get()
                self.assertTrue(Path(restored_shot.image.path).exists())
                # 驗證 sequence 重置後仍可正常新增專案不報主鍵衝突
                extra = Project.objects.create(name='還原後新建專案', client='正常')
                self.assertIsNotNone(extra.pk)

                # 6. 驗證保留 5 天自動清理邏輯（建立 10 天前與 1 天前的自動備份檔）
                old_auto = Path(backup_dir) / 'buzzmaker-backup-20200101-030000-auto.zip'
                old_auto.write_bytes(zip_bytes)
                recent = create_backup(kind='auto', keep_days=5)
                self.assertFalse(old_auto.exists())
                self.assertTrue(Path(recent['path']).exists())
                # 即使只剩一份很久以前的自動備份，也會至少保留最新 1 份不清空
                prune_old_backups(keep_days=5)
                self.assertTrue(Path(recent['path']).exists())
