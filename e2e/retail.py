"""Live browser tests. Enable explicitly with manage.py test e2e.retail."""
from pathlib import Path
from tempfile import TemporaryDirectory

from django.contrib.auth.models import Group, User
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.urls import reverse
from playwright.sync_api import expect, sync_playwright

from inventory.models import Category, Inventory, Member, MemberLevel, Product, Sale
from inventory.permissions import ROLES, setup_permissions


class StoreBrowserTests(StaticLiveServerTestCase):
    host = '127.0.0.1'
    barcode = '6901000000001'

    def setUp(self):
        setup_permissions()
        manager = User.objects.create_user('store-manager', password='store-browser-tests')
        manager.groups.add(Group.objects.get(name=ROLES['manager']['name']))

        playwright = sync_playwright().start()
        self.addCleanup(playwright.stop)
        browser = playwright.chromium.launch(headless=True)
        self.addCleanup(browser.close)
        self.page = browser.new_page(locale='zh-CN', viewport={'width': 1440, 'height': 960})
        self.page.set_default_timeout(10000)
        self.errors = []
        self.page.on('pageerror', lambda error: self.errors.append(str(error)))
        self.page.goto(self.live_server_url + reverse('login'))
        self.page.get_by_label('用户名').fill(manager.username)
        self.page.get_by_label('密码').fill('store-browser-tests')
        self.page.get_by_role('button', name='登录工作台').click()
        expect(self.page).to_have_url(self.live_server_url + '/')

    def tearDown(self):
        self.assertEqual(self.errors, [], 'Uncaught JavaScript errors')

    def navigate(self, name):
        self.page.locator('.sidebar-nav').get_by_role('link', name=name).click()

    def combobox(self, name):
        # Before controls.js runs, the native select also has the combobox role.
        return self.page.locator('.ioe-select').get_by_role('combobox', name=name, exact=True)

    def test_register_return_and_stock_reconciliation(self):
        page = self.page
        self.navigate('商品分类')
        page.get_by_role('link', name='添加分类').click()
        page.get_by_label('分类名称').fill('饮品')
        page.get_by_role('button', name='保存', exact=True).click()
        expect(page.locator('tbody')).to_contain_text('饮品')

        self.navigate('商品管理')
        page.get_by_role('link', name='手动添加商品').click()
        page.get_by_label('商品条码').fill(self.barcode)
        page.get_by_label('商品名称').fill('山茶礼盒')
        self.combobox('商品分类').click()
        page.get_by_role('listbox').get_by_role('option', name='饮品').click()
        page.get_by_label('颜色').fill('雾青')
        page.get_by_label('尺码').fill('礼盒装')
        page.get_by_label('售价').fill('25.00')
        page.get_by_label('成本价').fill('10.00')
        page.get_by_role('button', name='保存商品').click()
        row = page.locator('tbody tr').filter(has_text=self.barcode)
        expect(row).to_contain_text('雾青')
        expect(row).to_contain_text('礼盒装')

        self.navigate('库存管理')
        quantity = row.locator('[data-stock-quantity]')
        expect(quantity).to_have_text('0')
        for action, amount, expected in [('入库', '12', '12'), ('出库', '1', '11'), ('调整', '10', '10')]:
            row.get_by_role('link', name=action).click()
            expect(self.combobox('商品')).to_contain_text('山茶礼盒')
            if action == '调整':
                self.combobox('调整方式').click()
                page.get_by_role('listbox').get_by_role('option', name='设置为指定库存数量').click()
            page.get_by_label('数量', exact=True).fill(amount)
            page.get_by_role('button', name='确认' + action).click()
            expect(quantity).to_have_text(expected)

        self.navigate('收银台')
        scanner = page.locator('#product-search-input')
        for total in ('25.00', '50.00'):
            scanner.fill(self.barcode)
            scanner.press('Enter')
            expect(page.locator('#final-amount')).to_have_text(total)
        page.get_by_role('button', name='完成结账').click()
        expect(page.get_by_text('已完成', exact=True)).to_be_visible()
        order_url = page.url
        self.navigate('库存管理')
        expect(quantity).to_have_text('8')

        self.navigate('销售订单')
        page.get_by_role('link', name='查看详情').click()
        expect(page).to_have_url(order_url)
        page.get_by_role('link', name='整单退货').click()
        expect(page.locator('main')).to_contain_text('请先通过原收款渠道退还 ¥50.00')
        expect(row).to_contain_text('+2')
        page.get_by_label('退货原因（选填）').fill('商品未拆封')
        page.get_by_role('checkbox', name='已收回全部商品').check()
        page.get_by_role('button', name='确认退货').click()
        expect(page).to_have_url(order_url)
        expect(page.get_by_text('已退货', exact=True)).to_be_visible()
        expect(page.get_by_role('link', name='整单退货')).to_have_count(0)
        page.reload()
        expect(page.locator('main')).to_contain_text('商品未拆封')

        self.navigate('库存管理')
        expect(quantity).to_have_text('10')
        page.get_by_role('link', name='库存流水').click()
        movements = page.locator('tbody tr')
        expect(movements).to_have_count(5)
        expect(movements.filter(has_text='整单退货')).to_contain_text('+2')
        expect(movements.filter(has_text='销售单号')).to_contain_text('-2')

    def test_checkout_treats_stored_values_as_text(self):
        payload = '<img src=x onerror="window.__xss=1">可乐330ml'
        category = Category.objects.create(name='饮品')
        level = MemberLevel.objects.create(name='银卡', discount=1, points_threshold=0)
        product = Product.objects.create(
            name=payload, specification=payload, barcode=self.barcode, category=category, price=8, cost=3,
        )
        Inventory.objects.create(product=product, quantity=5)
        # Exercise the renderer even with a legacy value outside today's phone form constraints.
        member = Member.objects.create(name=payload, phone=payload, level=level)
        Member.objects.create(name='可乐对照', phone='13800000001', level=level)
        self.navigate('收银台')
        check = Path(__file__).with_name('checkout_security.js').read_text(encoding='utf-8')
        self.assertTrue(self.page.evaluate(check, payload))
        self.page.locator('.checkout-btn').click()
        expect(self.page.get_by_text('已完成', exact=True)).to_be_visible()
        self.assertEqual(Sale.objects.get().member_id, member.pk)
        self.assertIsNone(self.page.evaluate('window.__xss'))

    def test_import_and_export_catalog(self):
        page = self.page
        self.navigate('商品管理')
        page.get_by_role('link', name='导入 CSV').click()
        with page.expect_download() as template:
            page.get_by_role('link', name='下载 CSV 模板').click()
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'catalog.csv'
            template.value.save_as(path)
            with path.open('a', encoding='utf-8') as stream:
                stream.write('00123,绿茶,茶叶,12.30,4.50,竹青,大盒,,,,1\n')
            page.locator('#id_csv_file').set_input_files(path)
            page.get_by_role('button', name='导入商品').click()
            expect(page.locator('tbody')).to_contain_text('绿茶')
            with page.expect_download() as export:
                page.get_by_role('link', name='导出 CSV').click()
            export.value.save_as(path)
            self.assertIn('00123,绿茶,茶叶,12.30,4.50,竹青,大盒', path.read_text(encoding='utf-8-sig'))
