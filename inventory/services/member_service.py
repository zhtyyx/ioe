"""
会员服务模块 - 处理会员相关的业务逻辑
"""
import csv
import io
import secrets
from datetime import datetime
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from ..models import Member, MemberLevel, MemberTransaction
from ..models.member import valid_member_phone


def generate_member_id():
    prefix = f'M{timezone.localdate():%Y%m%d}'
    while True:
        number = f'{prefix}{secrets.randbelow(1_000_000):06d}'
        if not Member.objects.filter(member_id=number).exists():
            return number


def apply_member_balance_change(member, amount, *, mark_recharged=False):
    """
    Apply a balance delta without saving a stale in-memory Member instance.
    This prevents concurrent balance changes from overwriting each other.
    """
    update_fields = {
        'balance': F('balance') + amount,
        'updated_at': timezone.now(),
    }
    if mark_recharged:
        update_fields['is_recharged'] = True

    Member.objects.filter(pk=member.pk).update(**update_fields)
    member.refresh_from_db(fields=['balance', 'is_recharged', 'updated_at'])
    return member


def check_and_update_member_level(member, operator):
    """Record a change of level in the same transaction as the points adjustment."""
    current = member.level
    eligible = MemberLevel.objects.filter(
        points_threshold__lte=member.points, is_active=True,
    ).order_by('-points_threshold', 'priority', 'pk').first()
    if not eligible or eligible == current:
        return False, None, None

    upgrade = eligible.points_threshold > current.points_threshold
    direction = '升级' if upgrade else '降级'
    MemberTransaction.objects.create(
        member=member, transaction_type='LEVEL_UPGRADE' if upgrade else 'LEVEL_DOWNGRADE',
        description=f'会员等级{direction}: {current.name} → {eligible.name}', created_by=operator,
    )
    member.level = eligible
    member.save(update_fields=['level', 'updated_at'])
    return True, current.name, eligible.name


def import_members_from_csv(csv_file, operator):
    """
    从CSV文件导入会员数据
    
    Parameters:
    - csv_file: 上传的CSV文件
    - operator: 执行导入操作的用户
    
    Returns:
    - dict: 包含导入结果的字典
    """
    # 重置文件指针
    csv_file.seek(0)
    
    # 读取CSV文件
    csv_data = csv_file.read().decode('utf-8-sig')
    csv_reader = csv.DictReader(io.StringIO(csv_data))
    
    success_count = 0
    skipped_count = 0
    failed_count = 0
    failed_rows = []
    
    # 获取默认会员等级
    default_level = MemberLevel.objects.filter(is_default=True, is_active=True).first()
    if not default_level:
        default_level = MemberLevel.objects.filter(is_active=True).first()
    
    # 开始导入
    for row_num, row in enumerate(csv_reader, start=2):  # start=2 because row 1 is header
        try:
            with transaction.atomic():
                # 检查必填字段
                if not row.get('name') or not row.get('phone'):
                    failed_rows.append((row_num, "姓名和手机号为必填字段"))
                    failed_count += 1
                    continue
                
                if not valid_member_phone(row['phone']):
                    failed_rows.append((row_num, '请输入11位手机号码'))
                    failed_count += 1
                    continue

                # 检查手机号是否已存在
                if Member.objects.filter(phone=row.get('phone')).exists():
                    skipped_count += 1
                    continue
                
                # 处理会员等级
                level = default_level
                if row.get('level'):
                    try:
                        level_obj = MemberLevel.objects.get(name=row.get('level'))
                        level = level_obj
                    except MemberLevel.DoesNotExist:
                        pass  # 使用默认等级
                
                # 处理生日
                birthday = None
                if row.get('birthday'):
                    try:
                        birthday = datetime.strptime(row.get('birthday'), '%Y-%m-%d').date()
                    except ValueError:
                        pass
                
                # 处理积分
                points = 0
                if row.get('points'):
                    try:
                        points = int(row.get('points'))
                    except ValueError:
                        failed_rows.append((row_num, '积分必须是整数'))
                        failed_count += 1
                        continue
                
                # 创建会员
                member = Member.objects.create(
                    name=row.get('name'),
                    phone=row.get('phone'),
                    email=row.get('email', ''),
                    member_id=row.get('member_id') or generate_member_id(),
                    level=level,
                    points=points,
                    birthday=birthday,
                    address=row.get('address', ''),
                    created_by=operator
                )
                
                success_count += 1
                
        except Exception as e:
            failed_count += 1
            failed_rows.append((row_num, str(e)))
    
    return {
        'success': success_count,
        'skipped': skipped_count,
        'failed': failed_count,
        'failed_rows': failed_rows
    }


def get_member_statistics():
    """
    获取会员统计信息
    
    Returns:
    - dict: 包含会员统计信息的字典
    """
    total_members = Member.objects.count()
    active_members = Member.objects.filter(is_active=True).count()
    
    # 按等级统计会员数量
    level_stats = []
    for level in MemberLevel.objects.filter(is_active=True):
        level_count = Member.objects.filter(level=level).count()
        if level_count > 0:
            level_stats.append({
                'level_name': level.name,
                'level_color': level.color,
                'count': level_count,
                'percentage': round(level_count / total_members * 100 if total_members > 0 else 0, 2)
            })
    
    # 本月新增会员
    current_month_start = timezone.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    new_members_this_month = Member.objects.filter(created_at__gte=current_month_start).count()
    
    return {
        'total_members': total_members,
        'active_members': active_members,
        'inactive_members': total_members - active_members,
        'level_stats': level_stats,
        'new_members_this_month': new_members_this_month,
    } 