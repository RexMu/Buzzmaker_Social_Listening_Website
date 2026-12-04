from getpass import getpass
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from listening.models import User

class Command(BaseCommand):
    help = '互動建立平台管理員，不會產生預設密碼。'
    def handle(self, *args, **options):
        username = input('管理員登入帳號：').strip()
        email = input('電子郵件：').strip()
        password = getpass('密碼（至少 10 字元）：')
        if password != getpass('再次輸入密碼：'):
            raise CommandError('兩次輸入的密碼不同。')
        user = User(username=username, email=email, role=User.Role.ADMIN, is_active=True)
        try:
            validate_email(email)
            user.full_clean(exclude=['password'])
            validate_password(password, user)
        except ValidationError as exc:
            raise CommandError('；'.join(exc.messages)) from exc
        user.set_password(password)
        user.save()
        self.stdout.write(self.style.SUCCESS('平台管理員已建立。'))
