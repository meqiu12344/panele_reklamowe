from django.contrib import admin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin

from .models import User


@admin.register(User)
class UserAdmin(BaseUserAdmin):
    """
    Zakładanie i edycja kont (rejestracja w panelu jest wyłączona — konta zakłada superadmin).
    Formularz dodawania ustawia hasło poprawnie (zahashowane) i od razu pozwala nadać rolę.
    """
    list_display = ('username', 'get_full_name', 'email', 'role', 'managed_store', 'managed_stand', 'is_active')
    list_filter = ('role', 'is_active', 'managed_store')
    search_fields = ('username', 'first_name', 'last_name', 'email')
    autocomplete_fields = ()
    fieldsets = BaseUserAdmin.fieldsets + (
        ('Rola w panelu reklam', {
            'fields': ('role', 'managed_store', 'managed_stand'),
            'description': 'Administrator sklepu: wybierz sklep. Edytor stoiska i odtwarzacz: wybierz stoisko.',
        }),
    )
    add_fieldsets = (
        (None, {
            'classes': ('wide',),
            'fields': ('username', 'first_name', 'last_name', 'email', 'password1', 'password2'),
        }),
        ('Rola w panelu reklam', {
            'classes': ('wide',),
            'fields': ('role', 'managed_store', 'managed_stand'),
            'description': 'Administrator sklepu: wybierz sklep. Edytor stoiska i odtwarzacz: wybierz stoisko.',
        }),
    )
