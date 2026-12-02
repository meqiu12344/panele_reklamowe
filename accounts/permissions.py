"""
Uprawnienia w panelu.

Dwa poziomy sprawdzania:
1. Rola (mixiny *RequiredMixin): czy użytkownik w ogóle może wykonywać daną operację.
2. Obiekt (StoreAccessMixin): czy ma dostęp do tego konkretnego sklepu, działu, stoiska lub materiału.

Uwaga: wcześniej oba poziomy dziedziczyły po UserPassesTestMixin. Django wywołuje wtedy tylko
pierwszą metodę test_func z łańcucha dziedziczenia, więc sprawdzenie obiektu było po cichu pomijane
(edytor mógł zmieniać cudze stoiska). Dlatego StoreAccessMixin ma własny dispatch.
"""
from django.contrib import messages
from django.contrib.auth.mixins import AccessMixin, UserPassesTestMixin
from django.shortcuts import redirect


def _is_authenticated(user):
    return bool(user and user.is_authenticated)


def can_manage_store(user, store):
    """Pełny dostęp do sklepu (działy, stoiska): superadmin albo administrator tego sklepu."""
    if not _is_authenticated(user) or store is None:
        return False
    return user.is_superadmin() or (user.is_store_admin() and user.managed_store_id == store.pk)


def can_manage_stand(user, stand):
    """Zarządzanie stoiskiem i jego materiałami/harmonogramami."""
    if not _is_authenticated(user) or stand is None:
        return False
    return (user.is_superadmin()
            or (user.is_store_admin() and user.managed_store_id == stand.department.store_id)
            or (user.is_editor() and user.managed_stand_id == stand.pk))


def manageable_stands(user):
    """Stoiska, którymi użytkownik może zarządzać (np. do list wyboru w formularzach)."""
    from advertisements.models import Stand
    qs = Stand.objects.select_related('department__store')
    if not _is_authenticated(user):
        return qs.none()
    if user.is_superadmin():
        return qs
    if user.is_store_admin() and user.managed_store_id:
        return qs.filter(department__store_id=user.managed_store_id)
    if user.is_editor() and user.managed_stand_id:
        return qs.filter(pk=user.managed_stand_id)
    return qs.none()


def can_access_object(user, obj):
    """Dostęp do obiektu panelu: sklepu, działu, stoiska albo materiału."""
    from advertisements.models import AdvertisementMaterial, Department, Stand, Store
    if isinstance(obj, Store):
        return can_manage_store(user, obj)
    if isinstance(obj, Department):
        return can_manage_store(user, obj.store)
    if isinstance(obj, Stand):
        return can_manage_stand(user, obj)
    if isinstance(obj, AdvertisementMaterial):
        return can_manage_stand(user, obj.stand)
    return False


class RoleRequiredMixin(UserPassesTestMixin):
    """Wspólna baza mixinów ról: niezalogowanych odsyła do logowania (zamiast błędu 500)."""
    permission_message = "Brak uprawnień."

    def has_role(self, user):
        raise NotImplementedError

    def test_func(self):
        user = self.request.user
        return _is_authenticated(user) and self.has_role(user)

    def handle_no_permission(self):
        if not _is_authenticated(self.request.user):
            return super().handle_no_permission()  # przekierowanie na stronę logowania
        messages.error(self.request, self.permission_message)
        return redirect('dashboard')


class SuperadminRequiredMixin(RoleRequiredMixin):
    permission_message = "Wymagane uprawnienia administratora głównego."

    def has_role(self, user):
        return user.is_superadmin()


class StoreAdminRequiredMixin(RoleRequiredMixin):
    permission_message = "Wymagane uprawnienia administratora sklepu."

    def has_role(self, user):
        return user.is_store_admin() or user.is_superadmin()


class EditorRequiredMixin(RoleRequiredMixin):
    permission_message = "Wymagane uprawnienia edytora."

    def has_role(self, user):
        return user.is_editor() or user.is_store_admin() or user.is_superadmin()


class StoreAccessMixin(AccessMixin):
    """
    Sprawdza dostęp do obiektu z self.get_object() (sklep, dział, stoisko, materiał).
    Umieszczaj po mixinie roli, np. (EditorRequiredMixin, StoreAccessMixin, UpdateView).
    """

    def dispatch(self, request, *args, **kwargs):
        if not _is_authenticated(request.user):
            return self.handle_no_permission()
        if not can_access_object(request.user, self.get_object()):
            messages.error(request, "Brak uprawnień do dostępu do tego zasobu.")
            return redirect('dashboard')
        return super().dispatch(request, *args, **kwargs)
