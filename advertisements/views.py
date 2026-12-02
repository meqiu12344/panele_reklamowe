from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.utils.decorators import method_decorator
from django.views.generic import TemplateView, ListView, DetailView, CreateView, UpdateView, DeleteView
from django.urls import reverse_lazy, reverse
from django.http import JsonResponse
from django.contrib import messages
from django.views.decorators.http import require_POST
from django.db import transaction
from django.db.models import Max
from rest_framework.authtoken.models import Token
from django.contrib.auth.mixins import LoginRequiredMixin
from datetime import datetime, timedelta
import io
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle
from reportlab.lib.pagesizes import letter, landscape
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from django.http import FileResponse, HttpResponse
import csv
import xlsxwriter
import cloudinary
import cloudinary.uploader
import cloudinary.utils
import time

from .models import Store, Department, Stand, AdvertisementMaterial, Schedule, ActivityLog, EAGER_VIDEO_VERSIONS
from . import scheduling, activity
from accounts.permissions import (SuperadminRequiredMixin, StoreAdminRequiredMixin, EditorRequiredMixin, StoreAccessMixin,
                                  can_manage_stand, manageable_stands)
from .forms import AdvertisementMaterialForm, StandAnimationForm, ScheduleForm, ScheduleSlotFormSet, MaterialReportForm, MaterialBulkForm, ALLOWED_UPLOAD_FORMATS
from django.utils import timezone
from django.utils.timezone import now


class PlayerView(TemplateView):
    template_name = 'player/player.html'


class ActivityCreateMixin:
    """CreateView: po zapisie dopisuje do historii wpis „Dodano”."""

    def form_valid(self, form):
        response = super().form_valid(form)
        activity.record(self.request.user, ActivityLog.ACTION_CREATE, self.object)
        return response


class ActivityUpdateMixin:
    """UpdateView: zapamiętuje stan przed edycją i zapisuje w historii, co się zmieniło."""

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        self._activity_before = activity.snapshot(obj)
        return obj

    def log_update(self):
        before = getattr(self, '_activity_before', {})
        # Świeży odczyt z bazy (bez buforów prefetch), żeby porównać faktycznie zapisany stan
        fresh = type(self.object).objects.get(pk=self.object.pk)
        activity.record(self.request.user, ActivityLog.ACTION_UPDATE, self.object,
                        changes=activity.diff(before, activity.snapshot(fresh)))

    def form_valid(self, form):
        response = super().form_valid(form)
        self.log_update()
        return response


class ActivityDeleteMixin:
    """DeleteView: zapisuje wpis „Usunięto” i pokazuje komunikat (Django 4+ woła form_valid, nie delete)."""
    success_message = ''

    def form_valid(self, form):
        obj = self.object
        activity.record(self.request.user, ActivityLog.ACTION_DELETE, obj)
        message = self.get_success_message(obj)
        response = super().form_valid(form)
        if message:
            messages.success(self.request, message)
        return response

    def get_success_message(self, obj):
        return self.success_message


class StandMaterialsView(StoreAccessMixin, DetailView):
    """Panel stoiska — tylko dla osób, które mogą nim zarządzać (nie dla odtwarzaczy i obcych kont)."""
    model = Stand
    template_name = 'advertisements/stand_materials.html'
    context_object_name = 'stand'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['materials'] = self.object.materials.all().order_by('order').prefetch_related('schedules')
        context['form'] = AdvertisementMaterialForm(initial={'stand': self.object}, user=self.request.user)
        token, created = Token.objects.get_or_create(user=self.request.user)
        context['token'] = token.key
        return context


@require_POST
@login_required
def update_material_order(request, stand_id):
    stand = get_object_or_404(Stand, pk=stand_id)
    user = request.user

    if not (user.is_superadmin() or
            (user.is_store_admin() and user.managed_store == stand.department.store) or
            (user.is_editor() and user.managed_stand == stand)):
        return JsonResponse({'status': 'error', 'message': 'Brak uprawnień'}, status=403)

    try:
        materials_order = request.POST.getlist('materials[]')
        changed = False
        for idx, material_id in enumerate(materials_order):
            material = AdvertisementMaterial.objects.get(pk=material_id)
            if material.stand != stand:
                return JsonResponse({'status': 'error', 'message': 'Niedozwolona operacja'}, status=400)
            if material.order != idx:
                material.order = idx
                material.save(update_fields=['order', 'updated_at'])
                changed = True
        if changed:
            activity.record(user, ActivityLog.ACTION_REORDER, stand, note='Zmieniono kolejność materiałów')
        return JsonResponse({'status': 'success'})
    except Exception as e:
        return JsonResponse({'status': 'error', 'message': str(e)}, status=400)


@require_POST
@login_required
def material_upload_signature(request):
    """
    Zwraca podpisane parametry do wysyłki pliku prosto z przeglądarki do Cloudinary.
    Plik nie przechodzi przez serwer Django (brak podwójnego transferu), a sekret API
    nie opuszcza serwera. Po wysyłce formularz przesyła tylko podpisany wynik,
    który weryfikuje AdvertisementMaterialForm.
    """
    # Tylko konta, które faktycznie zarządzają jakimś stoiskiem (nie np. edytor bez przypisania)
    if not manageable_stands(request.user).exists():
        return JsonResponse({'status': 'error', 'message': 'Brak uprawnień'}, status=403)

    resource_type = request.POST.get('resource_type')
    if resource_type not in ALLOWED_UPLOAD_FORMATS:
        return JsonResponse({'status': 'error', 'message': 'Nieobsługiwany typ pliku'}, status=400)

    config = cloudinary.config()
    params = {
        'timestamp': int(time.time()),
        'folder': 'advertisements',
        'allowed_formats': ','.join(ALLOWED_UPLOAD_FORMATS[resource_type]),
    }
    if resource_type == 'video':
        # Wersja mp4 (używana przez odtwarzacz) generuje się w tle, nie blokując wysyłki
        # mp4 dla przeglądarki + HEVC 4K dla Raspberry Pi
        params['eager'] = cloudinary.utils.build_eager(EAGER_VIDEO_VERSIONS)
        params['eager_async'] = 'true'
    params['signature'] = cloudinary.utils.api_sign_request(params, config.api_secret)

    return JsonResponse({
        'upload_url': f'https://api.cloudinary.com/v1_1/{config.cloud_name}/{resource_type}/upload',
        'api_key': config.api_key,
        'params': params,
    })


_can_manage_stand = can_manage_stand


@require_POST
@login_required
def material_bulk_create(request):
    """
    Tworzy kilka materiałów naraz ze wspólnymi ustawieniami. Pliki są już w Cloudinary
    (wysłane bezpośrednio z przeglądarki); weryfikujemy podpis każdego z nich.
    Materiały trafiają na koniec listy stoiska w kolejności wyboru plików.
    """
    form = MaterialBulkForm(request.POST)
    if not form.is_valid():
        errors = [str(e) for errs in form.errors.values() for e in errs]
        return JsonResponse({'status': 'error', 'message': ' '.join(errors)}, status=400)

    stand = form.cleaned_data['stand']
    if not _can_manage_stand(request.user, stand):
        return JsonResponse({'status': 'error', 'message': 'Brak uprawnień do tego stoiska.'}, status=403)

    with transaction.atomic():
        # Blokada wierszy stoiska — równoległe wysyłki nie dostaną tych samych numerów kolejności
        Stand.objects.select_for_update().filter(pk=stand.pk).first()
        last = stand.materials.aggregate(Max('order'))['order__max']
        next_order = 0 if last is None else last + 1
        created = []
        for file_value, resource_type, meta in form.cleaned_data['uploads']:
            # Filmy o znanej długości grają w całości (duration liczy się w AdvertisementMaterial.save)
            created.append(AdvertisementMaterial.objects.create(
                stand=stand,
                material_type=resource_type,
                file=file_value,
                original_name=meta['original_name'],
                media_duration=meta['duration'],
                status=form.cleaned_data['status'],
                duration=form.cleaned_data['duration'],
                expires_at=form.cleaned_data['expires_at'],
                order=next_order,
            ))
            next_order += 1
        for material in created:
            activity.record(request.user, ActivityLog.ACTION_CREATE, material)

    count = len(created)
    messages.success(request, 'Dodano 1 materiał.' if count == 1 else f'Dodano materiały: {count}.')
    return JsonResponse({
        'status': 'success',
        'created': count,
        'redirect_url': reverse('stand-materials', kwargs={'pk': stand.pk}),
    })


class MaterialFormUserMixin:
    """Lista „Stoisko” w formularzu zawiera tylko stoiska, którymi użytkownik zarządza."""

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs


class MaterialCreateView(MaterialFormUserMixin, EditorRequiredMixin, CreateView):
    model = AdvertisementMaterial
    form_class = AdvertisementMaterialForm
    template_name = 'advertisements/material_form.html'

    def dispatch(self, request, *args, **kwargs):
        stand_id = kwargs.get('stand_id')
        if stand_id and request.user.is_authenticated:
            stand = get_object_or_404(Stand.objects.select_related('department'), pk=stand_id)
            if not can_manage_stand(request.user, stand):
                messages.error(request, "Brak uprawnień do tego stoiska.")
                return redirect('dashboard')
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        stand_id = self.kwargs.get('stand_id')
        if stand_id:
            initial['stand'] = get_object_or_404(Stand, pk=stand_id)
        return initial

    def form_valid(self, form):
        self.object = form.save(commit=False)
        file_obj = form.cleaned_data.get('file')

        if file_obj and getattr(file_obj, 'size', 0) > 20 * 1024 * 1024:
            # Duże pliki -> upload_large (chunked)
            result = cloudinary.uploader.upload_large(
                file_obj,
                resource_type='auto',
                folder='advertisements/',
                chunk_size=6 * 1024 * 1024,  # 6MB chunki
                use_filename=True,
                unique_filename=True
            )
            # Zapisz referencję do Cloudinary
            self.object.file = result.get('public_id')
        else:
            # Standardowy zapis przez CloudinaryField
            pass
        self.object.save()
        activity.record(self.request.user, ActivityLog.ACTION_CREATE, self.object)
        messages.success(self.request, "Materiał dodany.")
        return redirect(self.get_success_url())
    
    def get_success_url(self):
        return reverse('stand-materials', kwargs={'pk': self.object.stand.pk})


class MaterialUpdateView(MaterialFormUserMixin, ActivityUpdateMixin, EditorRequiredMixin, StoreAccessMixin, UpdateView):
    model = AdvertisementMaterial
    form_class = AdvertisementMaterialForm
    template_name = 'advertisements/material_form.html'
    context_object_name = 'material'

    def get_success_url(self):
        return reverse('stand-materials', kwargs={'pk': self.object.stand.pk})

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, "Materiał został zaktualizowany.")
        return response


class MaterialDeleteView(ActivityDeleteMixin, EditorRequiredMixin, StoreAccessMixin, DeleteView):
    model = AdvertisementMaterial
    template_name = 'advertisements/material_confirm_delete.html'
    context_object_name = 'material'
    success_message = "Materiał został usunięty."

    def get_success_url(self):
        return reverse('stand-materials', kwargs={'pk': self.object.stand.pk})


class StoreListView(SuperadminRequiredMixin, ListView):
    model = Store
    template_name = 'advertisements/store_list.html'
    context_object_name = 'stores'
    ordering = ['name']


class StoreCreateView(ActivityCreateMixin, SuperadminRequiredMixin, CreateView):
    model = Store
    fields = ['name', 'location']
    template_name = 'advertisements/store_form.html'
    success_url = reverse_lazy('store-list')

    def form_valid(self, form):
        messages.success(self.request, f"Sklep '{form.instance.name}' został utworzony.")
        return super().form_valid(form)


class StoreUpdateView(ActivityUpdateMixin, SuperadminRequiredMixin, UpdateView):
    model = Store
    fields = ['name', 'location']
    template_name = 'advertisements/store_form.html'

    def get_success_url(self):
        return reverse('store-detail', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        messages.success(self.request, f"Sklep '{form.instance.name}' został zaktualizowany.")
        return super().form_valid(form)


class StoreDetailView(StoreAdminRequiredMixin, StoreAccessMixin, DetailView):
    model = Store
    template_name = 'advertisements/store_detail.html'
    context_object_name = 'store'


class StoreDeleteView(ActivityDeleteMixin, SuperadminRequiredMixin, DeleteView):
    model = Store
    template_name = 'advertisements/store_confirm_delete.html'
    success_url = reverse_lazy('store-list')
    context_object_name = 'store'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['department_count'] = self.object.departments.count()
        return context

    def get_success_message(self, obj):
        return f"Sklep '{obj.name}' został usunięty."


class DepartmentCreateView(ActivityCreateMixin, StoreAdminRequiredMixin, CreateView):
    model = Department
    fields = ['name', 'store']
    template_name = 'advertisements/department_form.html'

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        user = self.request.user
        if user.is_store_admin() and not user.is_superadmin():
            form.fields['store'].queryset = Store.objects.filter(id=user.managed_store.id)
            form.fields['store'].initial = user.managed_store
            form.fields['store'].widget.attrs['disabled'] = True
        return form

    def form_valid(self, form):
        user = self.request.user
        if user.is_store_admin() and not user.is_superadmin():
            form.instance.store = user.managed_store
        messages.success(self.request, f"Dział '{form.instance.name}' został utworzony.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('store-detail', kwargs={'pk': self.object.store.pk})


class DepartmentUpdateView(ActivityUpdateMixin, StoreAdminRequiredMixin, StoreAccessMixin, UpdateView):
    model = Department
    fields = ['name']
    template_name = 'advertisements/department_form.html'

    def get_success_url(self):
        return reverse('store-detail', kwargs={'pk': self.object.store.pk})

    def form_valid(self, form):
        messages.success(self.request, f"Dział '{form.instance.name}' został zaktualizowany.")
        return super().form_valid(form)


class DepartmentDeleteView(ActivityDeleteMixin, StoreAdminRequiredMixin, StoreAccessMixin, DeleteView):
    model = Department
    template_name = 'advertisements/department_confirm_delete.html'
    context_object_name = 'department'

    def get_success_url(self):
        return reverse('store-detail', kwargs={'pk': self.object.store.pk})

    def get_success_message(self, obj):
        return f"Dział '{obj.name}' został usunięty."


class StandCreateView(ActivityCreateMixin, StoreAdminRequiredMixin, CreateView):
    model = Stand
    fields = ['name', 'department', 'display_time', 'transition_animation']
    template_name = 'advertisements/stand_form.html'

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        user = self.request.user
        if user.is_superadmin():
            pass
        elif user.is_store_admin() and user.managed_store:
            form.fields['department'].queryset = Department.objects.filter(store=user.managed_store)

        department_id = self.kwargs.get('department_id')
        if department_id:
            form.fields['department'].initial = Department.objects.get(id=department_id)

        return form

    def get_success_url(self):
        return reverse('stand-materials', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        user = self.request.user
        department = form.cleaned_data['department']

        if user.is_store_admin() and department.store != user.managed_store and not user.is_superadmin():
            form.add_error('department', 'Nie masz uprawnień do tego działu.')
            return self.form_invalid(form)

        messages.success(self.request, f"Stoisko '{form.instance.name}' zostało utworzone.")
        return super().form_valid(form)


class StandUpdateView(ActivityUpdateMixin, EditorRequiredMixin, StoreAccessMixin, UpdateView):
    model = Stand
    fields = ['name', 'display_time', 'transition_animation']
    template_name = 'advertisements/stand_form.html'

    def get_success_url(self):
        return reverse('stand-materials', kwargs={'pk': self.object.pk})

    def form_valid(self, form):
        messages.success(self.request, f"Stoisko '{form.instance.name}' zostało zaktualizowane.")
        return super().form_valid(form)


class StandDeleteView(ActivityDeleteMixin, StoreAdminRequiredMixin, StoreAccessMixin, DeleteView):
    model = Stand
    template_name = 'advertisements/stand_confirm_delete.html'
    context_object_name = 'stand'

    def get_success_url(self):
        return reverse('store-detail', kwargs={'pk': self.object.department.store.pk})

    def get_success_message(self, obj):
        return f"Stoisko '{obj.name}' zostało usunięte."


class StandAnimationUpdateView(ActivityUpdateMixin, EditorRequiredMixin, StoreAccessMixin, UpdateView):
    model = Stand
    form_class = StandAnimationForm
    template_name = 'advertisements/stand_animation_form.html'

    def _is_ajax(self):
        return self.request.headers.get('x-requested-with') == 'XMLHttpRequest'

    def form_valid(self, form):
        self.object = form.save()
        self.log_update()
        if self._is_ajax():
            return JsonResponse({
                'status': 'success',
                'value': self.object.transition_animation,
                'label': self.object.get_transition_animation_display(),
            })
        messages.success(self.request, "Animacja została zaktualizowana.")
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        if self._is_ajax():
            errors = [str(e) for errs in form.errors.values() for e in errs]
            return JsonResponse({'status': 'error', 'message': ' '.join(errors) or 'Nieprawidłowe dane.'}, status=400)
        return super().form_invalid(form)

    def get_success_url(self):
        return reverse('stand-materials', kwargs={'pk': self.object.pk})


# --------------------------------------------------------------------------
# Harmonogramy emisji
# --------------------------------------------------------------------------

class StandScheduleAccessMixin(LoginRequiredMixin):
    """Ustala self.stand (z URL albo z harmonogramu) i sprawdza dostęp do stoiska."""

    def get_stand(self):
        if 'stand_id' in self.kwargs:
            return get_object_or_404(Stand.objects.select_related('department__store'), pk=self.kwargs['stand_id'])
        return self.get_object().stand

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        self.stand = self.get_stand()
        if not _can_manage_stand(request.user, self.stand):
            messages.error(request, "Nie masz dostępu do harmonogramów tego stoiska.")
            return redirect('dashboard')
        return super().dispatch(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['stand'] = self.stand
        return context


class ScheduleCalendarView(StandScheduleAccessMixin, TemplateView):
    template_name = 'advertisements/schedule_calendar.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        now = timezone.localtime()
        schedules = scheduling.load_schedules(self.stand, enabled_only=False)
        for schedule in schedules:
            schedule.status_code, schedule.status_label = scheduling.schedule_status(schedule, now)
        status_order = {'live': 0, 'upcoming': 1, 'idle': 2, 'empty': 3, 'disabled': 4, 'ended': 5}
        schedules.sort(key=lambda s: (status_order.get(s.status_code, 9), -s.priority, s.name.lower()))
        context['schedules'] = schedules
        context['has_materials'] = self.stand.materials.exists()
        context['now'] = now
        return context


class ScheduleFormMixin(StandScheduleAccessMixin):
    activity_action = ActivityLog.ACTION_CREATE

    model = Schedule
    form_class = ScheduleForm
    template_name = 'advertisements/schedule_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['stand'] = self.stand
        return kwargs

    def get_slot_formset(self):
        instance = self.object if self.object else Schedule(stand=self.stand)
        if self.request.method == 'POST':
            return ScheduleSlotFormSet(self.request.POST, instance=instance, prefix='slots')
        return ScheduleSlotFormSet(instance=instance, prefix='slots', initial=self.get_slot_initial())

    def get_slot_initial(self):
        return [{'weekdays': list(range(7)), 'start_time': '08:00', 'end_time': '20:00'}]

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context.setdefault('slot_formset', self.get_slot_formset())
        form = context['form']
        # Materiały w kolejności: najpierw wybrane (w kolejności harmonogramu), potem pozostałe
        materials = list(form.fields['materials'].queryset)
        if form.is_bound:
            selected = [int(v) for v in form.data.getlist('materials') if str(v).isdigit()]
        else:
            selected = [int(v) for v in (form.initial.get('materials') or form.fields['materials'].initial or [])]
        by_id = {m.pk: m for m in materials}
        context['material_choices'] = (
            [(by_id[pk], True) for pk in selected if pk in by_id]
            + [(m, False) for m in materials if m.pk not in selected]
        )
        return context

    def form_valid(self, form):
        slot_formset = self.get_slot_formset()
        if not slot_formset.is_valid():
            return self.render_to_response(self.get_context_data(form=form, slot_formset=slot_formset))
        before = getattr(self, '_activity_before', {})
        with transaction.atomic():
            self.object = form.save()
            slot_formset.instance = self.object
            slot_formset.save()
        if self.activity_action == ActivityLog.ACTION_UPDATE:
            fresh = Schedule.objects.get(pk=self.object.pk)
            activity.record(self.request.user, ActivityLog.ACTION_UPDATE, self.object,
                            changes=activity.diff(before, activity.snapshot(fresh)))
        else:
            activity.record(self.request.user, ActivityLog.ACTION_CREATE, self.object)
        messages.success(self.request, self.success_message)
        return redirect(self.get_success_url())

    def form_invalid(self, form):
        # Pokaż też błędy przedziałów, żeby użytkownik poprawił wszystko za jednym razem
        slot_formset = self.get_slot_formset()
        slot_formset.is_valid()
        return self.render_to_response(self.get_context_data(form=form, slot_formset=slot_formset))

    def get_success_url(self):
        return reverse('schedule-calendar', kwargs={'stand_id': self.stand.pk})


class ScheduleCreateView(ScheduleFormMixin, CreateView):
    success_message = "Harmonogram został dodany."

    def get_initial(self):
        initial = super().get_initial()
        initial['valid_from'] = timezone.localdate()
        preselected = self.request.GET.getlist('material_ids')
        if preselected:
            initial['materials'] = [int(v) for v in preselected if v.isdigit()]
        return initial


class ScheduleUpdateView(ScheduleFormMixin, UpdateView):
    success_message = "Zmiany w harmonogramie zostały zapisane."
    activity_action = ActivityLog.ACTION_UPDATE

    def get_object(self, queryset=None):
        obj = super().get_object(queryset)
        if not hasattr(self, '_activity_before'):
            self._activity_before = activity.snapshot(obj)
        return obj

    def get_queryset(self):
        return Schedule.objects.select_related('stand__department__store')


class ScheduleDeleteView(StandScheduleAccessMixin, DeleteView):
    model = Schedule
    template_name = 'advertisements/schedule_confirm_delete.html'

    def get_queryset(self):
        return Schedule.objects.select_related('stand__department__store').prefetch_related('slots', 'material_links__material')

    def form_valid(self, form):
        activity.record(self.request.user, ActivityLog.ACTION_DELETE, self.object)
        messages.success(self.request, f"Harmonogram „{self.object.name}” został usunięty.")
        return super().form_valid(form)

    def get_success_url(self):
        return reverse('schedule-calendar', kwargs={'stand_id': self.stand.pk})


# --------------------------------------------------------------------------
# Historia zmian
# --------------------------------------------------------------------------

class ActivityLogView(LoginRequiredMixin, ListView):
    template_name = 'advertisements/activity_log.html'
    context_object_name = 'entries'
    paginate_by = 40

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and request.user.is_player():
            return redirect('dashboard')
        return super().dispatch(request, *args, **kwargs)

    def base_queryset(self):
        return activity.visible_to(self.request.user)

    def get_queryset(self):
        qs = self.base_queryset().select_related('user')
        params = self.request.GET
        if params.get('stand', '').isdigit():
            qs = qs.filter(stand_id=int(params['stand']))
        if params.get('type') in dict(ActivityLog.OBJECT_CHOICES):
            qs = qs.filter(object_type=params['type'])
        if params.get('user', '').isdigit():
            qs = qs.filter(user_id=int(params['user']))
        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        visible = self.base_queryset()
        stand_ids = visible.exclude(stand=None).values_list('stand_id', flat=True).distinct()
        user_ids = visible.exclude(user=None).values_list('user_id', flat=True).distinct()
        from accounts.models import User
        context['filter_stands'] = Stand.objects.filter(id__in=stand_ids).select_related('department__store').order_by('name')
        context['filter_users'] = User.objects.filter(id__in=user_ids).order_by('username')
        context['filter_types'] = ActivityLog.OBJECT_CHOICES
        context['current'] = {k: self.request.GET.get(k, '') for k in ('stand', 'type', 'user')}
        context['has_filters'] = any(context['current'].values())
        query = self.request.GET.copy()
        query.pop('page', None)
        context['query_string'] = query.urlencode()
        if context['current']['stand'].isdigit():
            context['filtered_stand'] = context['filter_stands'].filter(pk=int(context['current']['stand'])).first()
        return context


def _material_preview(material):
    return {
        'id': material.id,
        'type': material.material_type,
        'type_display': material.get_material_type_display(),
        'url': material.thumbnail_url or None,
        'label': material.label,
        'duration': material.duration,
    }


def _parse_day(value, default):
    try:
        return datetime.strptime(value, '%Y-%m-%d').date()
    except (TypeError, ValueError):
        return default


@login_required
def schedule_occurrences(request, stand_id):
    """Wystąpienia harmonogramów w zakresie dat — dla kalendarza."""
    stand = get_object_or_404(Stand.objects.select_related('department__store'), pk=stand_id)
    if not _can_manage_stand(request.user, stand):
        return JsonResponse({'error': 'Brak uprawnień'}, status=403)

    today = timezone.localdate()
    first = _parse_day(request.GET.get('start'), today)
    last = _parse_day(request.GET.get('end'), first + timedelta(days=6))
    if last < first or (last - first).days > 62:
        return JsonResponse({'error': 'Nieprawidłowy zakres dat (maks. 62 dni).'}, status=400)

    schedules = scheduling.load_schedules(stand)
    occs = scheduling.occurrences(schedules, first, last)

    def iso(dt):
        return timezone.localtime(dt).isoformat()

    return JsonResponse({
        'schedules': {
            s.id: {
                'id': s.id,
                'name': s.name,
                'color': s.color,
                'mode': s.mode,
                'mode_display': s.get_mode_display(),
                'priority': s.priority,
                'materials': len(s.material_links.all()),
            } for s in schedules
        },
        'occurrences': [{'schedule_id': o.schedule.id, 'start': iso(o.start), 'end': iso(o.end)} for o in occs],
        'conflicts': [{**c, 'start': iso(c['start']), 'end': iso(c['end'])} for c in scheduling.find_conflicts(occs)],
    })


@login_required
def playlist_preview(request, stand_id):
    """Co będzie grało na stoisku w podanym momencie (domyślnie teraz)."""
    stand = get_object_or_404(Stand.objects.select_related('department__store'), pk=stand_id)
    if not _can_manage_stand(request.user, stand):
        return JsonResponse({'error': 'Brak uprawnień'}, status=403)

    at = None
    if request.GET.get('at'):
        try:
            at = timezone.make_aware(datetime.fromisoformat(request.GET['at']))
        except ValueError:
            return JsonResponse({'error': 'Nieprawidłowa data.'}, status=400)

    playlist = scheduling.resolve_playlist(stand, at)
    return JsonResponse({
        'mode': playlist.mode,
        'schedules': [{'id': s.id, 'name': s.name, 'color': s.color} for s in playlist.schedules],
        'materials': [_material_preview(m) for m in playlist.materials],
        'next_change_at': timezone.localtime(playlist.next_change_at).isoformat() if playlist.next_change_at else None,
    })


def _schedule_validity(schedule):
    start = schedule.valid_from.strftime("%d.%m.%Y") if schedule.valid_from else "od zawsze"
    end = schedule.valid_to.strftime("%d.%m.%Y") if schedule.valid_to else "bezterminowo"
    return f"{start} – {end}"


def _schedule_slots_text(schedule):
    return "; ".join(f"{slot.weekdays_display} {slot.time_display}" for slot in schedule.slots.all()) or "—"


@login_required
def generate_materials_report(request):
    """
    Widok do generowania zaawansowanych raportów materiałów reklamowych.
    """
    if request.method == 'POST':
        form = MaterialReportForm(request.POST, user=request.user)
        if form.is_valid():
            # Pobierz dane z formularza
            store = form.cleaned_data.get('store')
            department = form.cleaned_data.get('department')
            stand = form.cleaned_data.get('stand')
            material_type = form.cleaned_data.get('material_type')
            status = form.cleaned_data.get('status')
            start_date = form.cleaned_data.get('start_date')
            end_date = form.cleaned_data.get('end_date')
            report_format = form.cleaned_data.get('report_format')
            include_schedules = form.cleaned_data.get('include_schedules')
            include_analytics = form.cleaned_data.get('include_analytics')
            include_thumbnails = form.cleaned_data.get('include_thumbnails')

            # Buduj zapytanie
            materials_query = AdvertisementMaterial.objects.all()

            # Ogranicz dostęp w zależności od roli użytkownika. Konto bez przypisanego sklepu/stoiska
            # (albo odtwarzacz) nie widzi niczego — wcześniej dostawało materiały wszystkich sklepów.
            if not request.user.is_superadmin():
                materials_query = materials_query.filter(stand__in=manageable_stands(request.user))

            # Zastosuj filtry
            if store:
                materials_query = materials_query.filter(stand__department__store=store)
            if department:
                materials_query = materials_query.filter(stand__department=department)
            if stand:
                materials_query = materials_query.filter(stand=stand)
            if material_type:
                materials_query = materials_query.filter(material_type=material_type)
            if status:
                materials_query = materials_query.filter(status=status)
            if start_date:
                materials_query = materials_query.filter(created_at__gte=start_date)
            if end_date:
                materials_query = materials_query.filter(created_at__lte=end_date)

            materials = materials_query.select_related('stand__department__store').order_by('-created_at')

            if report_format == 'pdf':
                return generate_pdf_report(
                    materials,
                    include_schedules=include_schedules,
                    include_analytics=include_analytics,
                    include_thumbnails=include_thumbnails
                )
            elif report_format == 'excel':
                return generate_excel_report(
                    materials,
                    include_schedules=include_schedules,
                    include_analytics=include_analytics
                )
            elif report_format == 'csv':
                return generate_csv_report(materials)
    else:
        form = MaterialReportForm(user=request.user)

    return render(request, 'advertisements/materials_report_form.html', {'form': form})


def generate_pdf_report(materials, include_schedules=False, include_analytics=False, include_thumbnails=False):
    """Generuje raport PDF z materiałów reklamowych"""

    # Utwórz bufor do przechowywania PDF
    buffer = io.BytesIO()

    # Utwórz dokument PDF
    doc = SimpleDocTemplate(
        buffer,
        pagesize=landscape(letter),
        rightMargin=72,
        leftMargin=72,
        topMargin=72,
        bottomMargin=72
    )

    # Styl dokumentu
    styles = getSampleStyleSheet()

    # Tworzenie elementów raportu
    elements = []

    # Tytuł
    title_style = styles['Heading1']
    title = Paragraph("Raport Materiałów Reklamowych", title_style)
    elements.append(title)
    elements.append(Spacer(1, 20))

    # Data wygenerowania
    date_style = styles['Normal']
    import datetime
    today = datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
    date_text = Paragraph(f"Data wygenerowania: {today}", date_style)
    elements.append(date_text)
    elements.append(Spacer(1, 20))

    # Przygotowanie danych do tabeli
    data = [['ID', 'Nazwa', 'Typ', 'Stoisko', 'Dział', 'Sklep', 'Status', 'Czas trwania', 'Data utworzenia']]

    for material in materials:
        row = [
            material.id,
            f"Materiał {material.id}",
            material.get_material_type_display(),
            material.stand.name,
            material.stand.department.name,
            material.stand.department.store.name,
            material.get_status_display(),
            f"{material.duration}s",
            material.created_at.strftime("%d.%m.%Y")
        ]
        data.append(row)

    # Tworzenie tabeli
    table = Table(data, repeatRows=1)

    # Style tabeli
    table.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
        ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
        ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, 0), 10),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
        ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
        ('GRID', (0, 0), (-1, -1), 1, colors.black),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
        ('FONTSIZE', (0, 1), (-1, -1), 8),
        ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
    ]))

    elements.append(table)

    # Dodanie harmonogramów emisji, jeśli wybrano
    if include_schedules:
        elements.append(Spacer(1, 30))
        elements.append(Paragraph("Harmonogramy Emisji", styles['Heading2']))
        elements.append(Spacer(1, 10))

        schedule_data = [
            ['ID Materiału', 'Nazwa harmonogramu', 'Obowiązuje', 'Przedziały czasu', 'Tryb', 'Priorytet']]

        for material in materials:
            schedules = material.schedules.all()
            for schedule in schedules:
                row = [
                    material.id,
                    schedule.name,
                    _schedule_validity(schedule),
                    _schedule_slots_text(schedule),
                    schedule.get_mode_display(),
                    schedule.priority
                ]
                schedule_data.append(row)

        if len(schedule_data) > 1:
            schedule_table = Table(schedule_data, repeatRows=1)
            schedule_table.setStyle(TableStyle([
                ('BACKGROUND', (0, 0), (-1, 0), colors.grey),
                ('TEXTCOLOR', (0, 0), (-1, 0), colors.whitesmoke),
                ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
                ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
                ('FONTSIZE', (0, 0), (-1, 0), 10),
                ('BOTTOMPADDING', (0, 0), (-1, 0), 12),
                ('BACKGROUND', (0, 1), (-1, -1), colors.beige),
                ('GRID', (0, 0), (-1, -1), 1, colors.black),
                ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
                ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
                ('FONTSIZE', (0, 1), (-1, -1), 8),
                ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ]))
            elements.append(schedule_table)
        else:
            elements.append(Paragraph("Brak harmonogramów dla wybranych materiałów.", styles['Normal']))

    # Dodanie analityki, jeśli wybrano
    if include_analytics:
        elements.append(Spacer(1, 30))
        elements.append(Paragraph("Statystyki Wyświetleń", styles['Heading2']))
        elements.append(Spacer(1, 10))

        # Tutaj można dodać kod do generowania statystyk wyświetleń
        # Na potrzeby przykładu dodajemy informację placeholder
        elements.append(Paragraph("Statystyki będą dostępne w przyszłej wersji systemu.", styles['Normal']))

    # Generowanie dokumentu PDF
    doc.build(elements)

    # Przygotowanie odpowiedzi
    buffer.seek(0)
    response = FileResponse(buffer, as_attachment=True, filename='raport_materialow.pdf')
    return response


def generate_excel_report(materials, include_schedules=False, include_analytics=False):
    """Generuje raport Excel z materiałów reklamowych"""

    # Utwórz bufor do przechowywania pliku Excel
    buffer = io.BytesIO()

    # Utwórz plik Excel
    workbook = xlsxwriter.Workbook(buffer)

    # Formaty
    header_format = workbook.add_format({
        'bold': True,
        'bg_color': '#4472C4',
        'color': 'white',
        'border': 1
    })

    cell_format = workbook.add_format({
        'border': 1
    })

    # Arkusz materiałów
    materials_sheet = workbook.add_worksheet('Materiały')

    # Nagłówki
    headers = ['ID', 'Nazwa', 'Typ', 'Stoisko', 'Dział', 'Sklep', 'Status', 'Czas trwania (s)', 'Data utworzenia']
    for col, header in enumerate(headers):
        materials_sheet.write(0, col, header, header_format)

    # Dane materiałów
    for row, material in enumerate(materials, start=1):
        materials_sheet.write(row, 0, material.id, cell_format)
        materials_sheet.write(row, 1, f"Materiał {material.id}", cell_format)
        materials_sheet.write(row, 2, material.get_material_type_display(), cell_format)
        materials_sheet.write(row, 3, material.stand.name, cell_format)
        materials_sheet.write(row, 4, material.stand.department.name, cell_format)
        materials_sheet.write(row, 5, material.stand.department.store.name, cell_format)
        materials_sheet.write(row, 6, material.get_status_display(), cell_format)
        materials_sheet.write(row, 7, material.duration, cell_format)
        materials_sheet.write(row, 8, material.created_at.strftime("%d.%m.%Y"), cell_format)

    # Auto szerokość kolumn
    materials_sheet.autofit()

    # Arkusz harmonogramów, jeśli wybrano
    if include_schedules:
        schedules_sheet = workbook.add_worksheet('Harmonogramy')

        # Nagłówki harmonogramów
        schedule_headers = ['ID Materiału', 'Nazwa harmonogramu', 'Obowiązuje', 'Przedziały czasu',
                            'Tryb', 'Priorytet', 'Status']
        for col, header in enumerate(schedule_headers):
            schedules_sheet.write(0, col, header, header_format)

        # Dane harmonogramów
        row = 1
        for material in materials:
            schedules = material.schedules.all()
            for schedule in schedules:
                schedules_sheet.write(row, 0, material.id, cell_format)
                schedules_sheet.write(row, 1, schedule.name, cell_format)
                schedules_sheet.write(row, 2, _schedule_validity(schedule), cell_format)
                schedules_sheet.write(row, 3, _schedule_slots_text(schedule), cell_format)
                schedules_sheet.write(row, 4, schedule.get_mode_display(), cell_format)
                schedules_sheet.write(row, 5, schedule.priority, cell_format)
                schedules_sheet.write(row, 6, "Włączony" if schedule.is_enabled else "Wyłączony", cell_format)
                row += 1

        # Auto szerokość kolumn
        schedules_sheet.autofit()

    # Arkusz analityki, jeśli wybrano
    if include_analytics:
        analytics_sheet = workbook.add_worksheet('Analityka')

        # Placeholder dla przyszłych funkcji analitycznych
        analytics_sheet.write(0, 0, "Analityka wyświetleń będzie dostępna w przyszłej wersji systemu.",
                              workbook.add_format({'bold': True}))

    # Zamknij plik i zwróć go
    workbook.close()
    buffer.seek(0)

    # Przygotowanie odpowiedzi
    response = HttpResponse(buffer.getvalue(),
                            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename=raport_materialow.xlsx'
    return response


def generate_csv_report(materials):
    """Generuje raport CSV z materiałów reklamowych"""

    # Utwórz odpowiedź HTTP z typem pliku CSV
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="raport_materialow.csv"'

    # Tworzenie pliku CSV
    writer = csv.writer(response, delimiter=';')

    # Nagłówki
    writer.writerow(
        ['ID', 'Nazwa', 'Typ', 'Stoisko', 'Dział', 'Sklep', 'Status', 'Czas trwania (s)', 'Data utworzenia'])

    # Dane materiałów
    for material in materials:
        writer.writerow([
            material.id,
            f"Materiał {material.id}",
            material.get_material_type_display(),
            material.stand.name,
            material.stand.department.name,
            material.stand.department.store.name,
            material.get_status_display(),
            material.duration,
            material.created_at.strftime("%d.%m.%Y")
        ])

    return response