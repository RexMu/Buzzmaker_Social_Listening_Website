from django.contrib import admin
from django.contrib.auth.admin import UserAdmin
from .models import User

@admin.register(User)
class AccountAdmin(UserAdmin):
    fieldsets = UserAdmin.fieldsets + (('平台角色', {'fields': ('role',)}),)
    add_fieldsets = UserAdmin.add_fieldsets + (('平台角色', {'fields': ('role',)}),)
    list_display = ('username', 'email', 'role', 'is_active', 'is_superuser')
