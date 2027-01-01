import csv
from datetime import date
from decimal import Decimal
from io import StringIO

from django.contrib.messages import get_messages
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse

from inventory.models import Member, MemberLevel, MemberTransaction, OperationLog, RechargeRecord
from inventory.services.member_service import get_member_statistics

from .retail import RetailCase


class MemberProfileTests(RetailCase):
    permissions = ('add_member', 'change_member', 'view_member')

    def test_create_edit_deactivate_and_filter(self):
        create = reverse('member_create')
        form = self.client.get(create).context['form']
        self.assertEqual(form.fields['level'].initial, self.level.pk)
        data = {'name': '林二', 'phone': '13000000002', 'gender': 'F', 'birthday': '2000-02-29',
                'level': self.level.pk, 'is_active': 'on'}
        response = self.client.post(create, data)
        member = Member.objects.get(phone=data['phone'])
        detail = reverse('member_detail', args=[member.pk])
        self.assertRedirects(response, detail)
        self.assertEqual(member.birthday, date(2000, 2, 29))
        self.assertEqual(member.created_by, self.clerk)
        self.assertRegex(member.member_id, r'^M\d{14}$')
        edit = reverse('member_edit', args=[member.pk])
        self.assertEqual(self.client.get(edit).context['member'], member)
        data.update(name='林小二', member_id=member.member_id, email='lin@example.org')
        self.assertRedirects(self.client.post(edit, data), detail)
        member.refresh_from_db()
        self.assertEqual(member.name, '林小二')
        self.assertEqual(member.updated_by, self.clerk)
        self.assertRedirects(self.client.post(reverse('member_delete', args=[member.pk])), reverse('member_list'))
        member.refresh_from_db()
        self.assertFalse(member.is_active)
        for status, expected in [('active', [self.member]), ('inactive', [member])]:
            response = self.client.get(reverse('member_list'), {
                'status': status, 'level': self.level.pk, 'search': '林', 'sort': 'created',
            })
            self.assertEqual(list(response.context['page_obj']), expected)
        stats = get_member_statistics()
        self.assertEqual((stats['total_members'], stats['active_members'], stats['inactive_members']), (2, 1, 1))

    def test_create_rejects_duplicate_and_malformed_phones(self):
        for phone in (self.member.phone, '', '123', '1312345678a'):
            with self.subTest(phone=phone):
                response = self.client.post(reverse('member_create'), {
                    'name': '新会员', 'phone': phone, 'level': self.level.pk, 'gender': 'O',
                })
                self.assertIn('phone', response.context['form'].errors)
        self.assertEqual(Member.objects.count(), 1)

    def test_quick_registration_uses_default_and_avoids_duplicates(self):
        url = reverse('member_add_ajax')
        data = {'name': '江三', 'phone': '13000000003'}
        result = self.client.post(url, data).json()
        self.assertTrue(result['success'])
        member = Member.objects.get(pk=result['member_id'])
        self.assertEqual((member.level, member.created_by), (self.level, self.clerk))
        for invalid in (data, {'name': '缺少电话'}, {'name': '电话错误', 'phone': '123'}):
            self.assertFalse(self.client.post(url, invalid).json()['success'])
        self.assertEqual(Member.objects.count(), 2)

    def test_search_limits_orders_and_disambiguates_results(self):
        for i in range(7, 1, -1):
            Member.objects.create(name=f'林{i}', phone=f'1300000000{i}', level=self.level, points=i)
        def search(value):
            return self.client.get(reverse('member_search_by_phone', args=[value])).json()

        results = search('林')
        self.assertTrue(results['multiple_matches'])
        self.assertEqual([m['member_phone'] for m in results['members']],
                         [f'1300000000{i}' for i in range(1, 6)])
        self.assertEqual(search('林一')['member_id'], self.member.pk)
        self.assertFalse(search('无匹配')['success'])
        page = self.client.get(reverse('member_list'), {'search': '林', 'sort': 'points'})
        self.assertEqual([m.points for m in page.context['page_obj']], [7, 6, 5, 4, 3, 2, 0])

    def test_level_lifecycle_protects_members_and_default(self):
        listing = reverse('member_level_list')
        data = {'name': '金卡', 'discount': '0.80', 'points_threshold': 100, 'priority': 2,
                'color': 'blue', 'is_active': 'on'}
        create = reverse('member_level_create')
        self.assertEqual(self.client.get(create).status_code, 200)
        self.assertRedirects(self.client.post(create, data), listing)
        gold = MemberLevel.objects.get(name='金卡')
        edit = reverse('member_level_edit', args=[gold.pk])
        self.assertEqual(self.client.get(edit).context['level'], gold)
        self.assertRedirects(self.client.post(edit, {**data, 'discount': '0.75'}), listing)
        gold.refresh_from_db()
        self.assertEqual(gold.discount, Decimal('0.75'))
        self.member.level = gold
        self.member.save()
        for level in (gold, self.level):
            delete = reverse('member_level_delete', args=[level.pk])
            self.assertEqual(self.client.get(delete).context['level'], level)
            self.assertRedirects(self.client.post(delete), listing)
            self.assertTrue(MemberLevel.objects.filter(pk=level.pk).exists())
        self.assertRedirects(self.client.post(reverse('member_level_delete', args=[gold.pk]),
                                              {'force_delete': 'on'}), listing)
        self.member.refresh_from_db()
        self.assertEqual(self.member.level, self.level)
        self.assertFalse(MemberLevel.objects.filter(pk=gold.pk).exists())

    def test_discount_range_on_create_and_edit(self):
        data = {'name': '金卡', 'discount': '0.8', 'color': 'red', 'points_threshold': 30, 'priority': 1}
        create = reverse('member_level_create')
        for discount in ('-0.01', '0.00', '1.01'):
            with self.subTest(discount=discount):
                response = self.client.post(create, {**data, 'discount': discount})
                self.assertIn('discount', response.context['form'].errors)
        self.assertFalse(MemberLevel.objects.filter(name='金卡').exists())
        listing = reverse('member_level_list')
        self.assertRedirects(self.client.post(create, {**data, 'discount': '0.01'}), listing)
        gold = MemberLevel.objects.get(name='金卡')
        self.assertEqual(gold.discount, Decimal('0.01'))
        edit = reverse('member_level_edit', args=[gold.pk])
        response = self.client.post(edit, {**data, 'discount': '0.00'})
        self.assertIn('discount', response.context['form'].errors)
        gold.refresh_from_db()
        self.assertEqual(gold.discount, Decimal('0.01'))
        self.assertRedirects(self.client.post(edit, {**data, 'discount': '1.00'}), listing)
        gold.refresh_from_db()
        self.assertEqual(gold.discount, Decimal('1.00'))

    def test_single_default_on_create_and_edit(self):
        gold = MemberLevel.objects.create(name='金卡', discount=1, points_threshold=30)
        data = {'name': '贵宾', 'discount': '0.8', 'color': 'red', 'points_threshold': 30,
                'priority': 1, 'is_default': 'on'}
        for url in (reverse('member_level_create'), reverse('member_level_edit', args=[gold.pk])):
            with self.subTest(url=url):
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 200)
                self.assertIn('is_default', response.context['form'].errors)
        self.assertEqual(MemberLevel.objects.get(is_default=True), self.level)


class MemberAccountTests(RetailCase):
    permissions = ('change_member', 'view_member')

    def test_threshold_changes_record_level_direction_and_actor(self):
        gold = MemberLevel.objects.create(name='金卡', discount=Decimal('0.8'), points_threshold=10)
        MemberLevel.objects.create(name='旧级别', discount=Decimal('0.7'), points_threshold=11, is_active=False)
        for change, expected in [(9, self.level), (1, gold), (1, gold), (-2, self.level)]:
            response = self.client.post(reverse('member_points_adjust', args=[self.member.pk]), {
                'points_change': change, 'description': '更正积分',
            })
            self.assertRedirects(response, reverse('member_detail', args=[self.member.pk]))
            self.member.refresh_from_db()
            self.assertEqual(self.member.level, expected)
        self.assertAccount(points=9)
        self.assertEqual(list(self.member.transactions.order_by('pk').values_list(
            'transaction_type', 'points_change',
        )), [('POINTS_ADJUST', 9), ('POINTS_ADJUST', 1), ('LEVEL_UPGRADE', 0),
             ('POINTS_ADJUST', 1), ('POINTS_ADJUST', -2), ('LEVEL_DOWNGRADE', 0)])
        self.assertFalse(self.member.transactions.exclude(created_by=self.clerk).exists())

    def test_bad_points_or_balance_leave_no_ledger(self):
        for route, key, values in (
            ('member_points_adjust', 'points_change', ('1.2', 'invalid', None)),
            ('member_balance_adjust', 'balance_change', ('NaN', 'Infinity', '1.001', 'bad', None)),
        ):
            for value in values:
                with self.subTest(route=route, value=value):
                    response = self.client.post(reverse(route, args=[self.member.pk]),
                                                {} if value is None else {key: value})
                    self.assertEqual(response.status_code, 200)
                    self.assertAccount()
                    self.assertFalse(MemberTransaction.objects.exists())

    def test_promotional_recharge_then_adjustment_and_member_specific_history(self):
        recharge = reverse('member_recharge', args=[self.member.pk])
        self.assertEqual(self.client.get(recharge).status_code, 200)
        self.assertRedirects(self.client.post(recharge, {
            'amount': '15.25', 'actual_amount': '0', 'payment_method': 'other', 'remark': '赠送',
        }), reverse('member_detail', args=[self.member.pk]))
        record = RechargeRecord.objects.get()
        self.assertEqual((record.amount, record.actual_amount, record.operator), (Decimal('15.25'), 0, self.clerk))
        self.assertEqual(OperationLog.objects.get().related_object_id, record.pk)
        other = Member.objects.create(name='其他', phone='13100000009', level=self.level)
        RechargeRecord.objects.create(member=other, amount=40, actual_amount=40, payment_method='cash')
        response = self.client.get(reverse('member_recharge_records', args=[self.member.pk]))
        self.assertEqual(list(response.context['recharge_records']), [record])
        self.assertRedirects(self.client.post(reverse('member_balance_adjust', args=[self.member.pk]), {
            'balance_change': '-5.25', 'description': '金额更正',
        }), reverse('member_detail', args=[self.member.pk]))
        self.assertAccount(balance=60)
        self.assertTrue(self.member.is_recharged)
        self.assertEqual(list(self.member.transactions.order_by('pk').values_list(
            'transaction_type', 'balance_change',
        )), [('RECHARGE', Decimal('15.25')), ('BALANCE_ADJUST', Decimal('-5.25'))])

    def test_invalid_recharge_does_not_mark_member_or_write_records(self):
        url = reverse('member_recharge', args=[self.member.pk])
        for amount in ('', 'abc', '0', '-1', '100000000'):
            self.assertRedirects(self.client.post(url, {'amount': amount}), url)
        self.assertAccount()
        self.assertFalse(self.member.is_recharged)
        for model in (OperationLog, MemberTransaction, RechargeRecord):
            self.assertFalse(model.objects.exists())


class MemberFileTests(RetailCase):
    permissions = ('add_member', 'view_member')

    def upload(self, content, filename='members.csv'):
        return self.client.post(reverse('member_import'), {
            'csv_file': SimpleUploadedFile(filename, content, content_type='text/csv'),
        })

    def test_import_accepts_utf8_bom_and_generates_distinct_missing_numbers(self):
        for encoding, suffix in [('utf-8', '2'), ('utf-8-sig', '3')]:
            with self.subTest(encoding=encoding):
                content = f'name,phone\n林甲,131000000{suffix}1\n林乙,131000000{suffix}2\n'
                self.assertRedirects(self.upload(content.encode(encoding)), reverse('member_list'))
                imported = Member.objects.filter(created_by=self.clerk, phone__startswith=f'131000000{suffix}')
                self.assertEqual(imported.count(), 2)
                for member in imported:
                    self.assertRegex(member.member_id, r'^M\d{14}$')
                    self.assertEqual(member.level, self.level)

    def test_partial_import_skips_duplicates_and_preserves_valid_rows_after_error(self):
        gold = MemberLevel.objects.create(name='金卡', discount=1, points_threshold=10)
        response = self.upload((
            'name,phone,member_id,level,points,birthday\n'
            '已存在,13000000001,OLD,金卡,20,2001-01-01\n'
            '甲,13000000002,A,金卡,30,2000-02-29\n'
            '乙,13000000003,A,金卡,5,2001-01-01\n'
            '缺少电话,,C,,,\n'
            '号码不完整,123,D,,,\n'
            '积分错误,13000000005,E,,三,\n'
            '丙,13000000004,B,旧级别,,\n'
        ).encode())
        self.assertRedirects(response, reverse('member_list'))
        notices = [str(m) for m in get_messages(response.wsgi_request)]
        self.assertIn('成功导入 2 个会员. 1 个被跳过, 4 个失败.', notices)
        self.assertAccount()
        self.assertEqual(Member.objects.count(), 3)
        first = Member.objects.get(member_id='A')
        self.assertEqual((first.level, first.points, first.birthday), (gold, 30, date(2000, 2, 29)))
        self.assertEqual(Member.objects.get(member_id='B').level, self.level)

    def test_file_and_header_validation(self):
        self.assertContains(self.client.get(reverse('member_import')), 'phone')
        for name, content in [('bad.txt', b'name,phone'), ('large.csv', b'x' * (2 * 1024 * 1024 + 1)),
                              ('bad.csv', b'name,email\nAlice,a@example.org')]:
            with self.subTest(name=name):
                self.assertEqual(self.upload(content, name).status_code, 200)
                self.assertEqual(Member.objects.count(), 1)

    def test_filtered_export_preserves_quotes_commas_and_unicode(self):
        other = MemberLevel.objects.create(name='金卡', discount=1, points_threshold=10)
        Member.objects.create(name='其他等级', phone='13000000002', level=other)
        inactive = Member.objects.create(name='停用', phone='13000000003', level=self.level, is_active=False)
        self.member.notes = '红茶,"礼盒"\n自提'
        self.member.save()
        for status, member in [('active', self.member), ('inactive', inactive)]:
            response = self.client.get(reverse('member_export'), {'level': self.level.pk, 'status': status})
            self.assertIn('members_export.csv', response['Content-Disposition'])
            rows = list(csv.DictReader(StringIO(response.content.decode())))
            self.assertEqual([(row['手机'], row['备注']) for row in rows], [(member.phone, member.notes or '')])
