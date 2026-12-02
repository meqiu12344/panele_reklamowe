from django import forms
from cloudinary.utils import verify_api_response_signature
from .models import Store, Department, Stand, AdvertisementMaterial, Schedule, ScheduleSlot, WEEKDAY_SHORT
import datetime
import json

# Formaty przyjmowane przy wysyłce bezpośredniej do Cloudinary (zgodne z walidatorem modelu)
ALLOWED_UPLOAD_FORMATS = {
    'image': ['jpg', 'jpeg', 'png'],
    'video': ['mp4', 'webm', 'mov', 'avi', 'mkv'],
}


class DirectUploadError(ValueError):
    """Błąd weryfikacji pliku wysłanego bezpośrednio do Cloudinary (komunikat dla użytkownika)."""


MAX_MEDIA_DURATION = 24 * 60 * 60  # sekundy; dłuższe wartości uznajemy za błędne


def _upload_meta(data, resource_type):
    """
    Dodatkowe informacje z odpowiedzi Cloudinary: długość filmu i nazwa pliku.
    Nie są objęte podpisem, ale to tylko wartości opisowe (użytkownik i tak może je zmienić),
    więc przyjmujemy je po sprawdzeniu zakresu.
    """
    duration = None
    if resource_type == 'video':
        try:
            duration = float(data.get('duration'))
        except (TypeError, ValueError):
            duration = None
        if duration is not None and not (0 < duration <= MAX_MEDIA_DURATION):
            duration = None
    name = str(data.get('name') or data.get('original_filename') or '').strip()[:255]
    return {'duration': duration, 'original_name': name}


def verify_direct_upload(data):
    """
    Weryfikuje podpisany wynik wysyłki z przeglądarki do Cloudinary.
    Zwraca (wartość pola CloudinaryField, resource_type, meta) lub rzuca DirectUploadError.
    Podpis Cloudinary gwarantuje, że plik faktycznie został wysłany na nasze konto.
    """
    try:
        public_id = str(data['public_id'])
        version = str(data['version'])
        signature = str(data['signature'])
        resource_type = str(data['resource_type'])
        file_format = str(data.get('format') or '').lower()
    except (KeyError, TypeError, AttributeError):
        raise DirectUploadError('Nieprawidłowe dane przesłanego pliku. Spróbuj ponownie.')

    if not verify_api_response_signature(public_id, version, signature):
        raise DirectUploadError('Nie udało się zweryfikować przesłanego pliku. Spróbuj ponownie.')
    if file_format not in ALLOWED_UPLOAD_FORMATS.get(resource_type, []):
        raise DirectUploadError('Nieobsługiwany format pliku.')

    # Format zapisu taki sam jak w CloudinaryField: <typ>/upload/v<wersja>/<public_id>.<format>
    return (f"{resource_type}/upload/v{version}/{public_id}.{file_format}", resource_type,
            _upload_meta(data, resource_type))


class AdvertisementMaterialForm(forms.ModelForm):
    never_expires = forms.BooleanField(
        label="Bezterminowy",
        required=False,
        initial=True,
        help_text="Zaznacz, jeśli materiał nie powinien automatycznie wygasać"
    )
    # Podpisany wynik wysyłki z przeglądarki prosto do Cloudinary (JSON), zob. material_upload_signature
    cloudinary_upload = forms.CharField(required=False, widget=forms.HiddenInput)

    class Meta:
        model = AdvertisementMaterial
        fields = ['stand', 'material_type', 'file', 'status', 'duration', 'expires_at']
        widgets = {
            'stand': forms.Select(attrs={'class': 'form-select'}),
            'material_type': forms.Select(attrs={'class': 'form-select'}),
            'file': forms.FileInput(attrs={
                'class': 'form-control',
                'accept': '.jpg,.jpeg,.png,.mp4,.webm,.mov,.avi,.mkv,image/jpeg,image/png,video/*',
            }),
            'status': forms.Select(attrs={'class': 'form-select'}),
            'duration': forms.NumberInput(attrs={'class': 'form-control', 'min': 1}),
            'expires_at': forms.DateTimeInput(
                attrs={'class': 'form-control', 'type': 'datetime-local'},
                format='%Y-%m-%dT%H:%M'
            ),
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)

        if user is not None:
            # Nie da się wybrać (ani podstawić w żądaniu) cudzego stoiska
            from accounts.permissions import manageable_stands
            self.fields['stand'].queryset = manageable_stands(user)

        if self.instance.pk is None or self.instance.expires_at is None:
            self.fields['never_expires'].initial = True
        else:
            self.fields['never_expires'].initial = False

        tomorrow = datetime.datetime.now() + datetime.timedelta(days=1)
        self.fields['expires_at'].widget.attrs['min'] = tomorrow.strftime('%Y-%m-%dT%H:%M')

        # Plik może przyjść jako zwykły upload albo jako wynik wysyłki bezpośredniej — sprawdzamy w clean()
        self.fields['file'].required = False

        # Film o znanej długości gra w całości — czasu wyświetlania nie ustawia się ręcznie
        self.fields['duration'].required = False
        if self.instance.pk and self.instance.has_auto_duration:
            self.fields['duration'].disabled = True

    def clean(self):
        cleaned_data = super().clean()
        never_expires = cleaned_data.get('never_expires')
        expires_at = cleaned_data.get('expires_at')

        if not cleaned_data.get('duration') and 'duration' not in self.errors:
            cleaned_data['duration'] = self.instance.duration or 5

        if never_expires:
            cleaned_data['expires_at'] = None
        elif not expires_at:
            self.add_error('expires_at', 'Wybierz datę wygaśnięcia lub zaznacz „Bezterminowy”.')

        raw_upload = cleaned_data.get('cloudinary_upload')
        if raw_upload:
            try:
                file_value, resource_type, meta = verify_direct_upload(json.loads(raw_upload))
            except json.JSONDecodeError:
                self.add_error('file', 'Nieprawidłowe dane przesłanego pliku. Spróbuj ponownie.')
            except DirectUploadError as exc:
                self.add_error('file', str(exc))
            else:
                cleaned_data['file'] = file_value
                # Typ materiału zawsze zgodny z faktycznym plikiem (inaczej odtwarzacz nie wyświetli go poprawnie)
                cleaned_data['material_type'] = resource_type
                # Pola spoza formularza ustawiamy bezpośrednio na obiekcie
                self.instance.media_duration = meta['duration']
                if meta['original_name']:
                    self.instance.original_name = meta['original_name']
                if meta['duration']:
                    cleaned_data['duration'] = AdvertisementMaterial.seconds_for(meta['duration'])
        elif not cleaned_data.get('file') and 'file' not in self.errors:
            self.add_error('file', 'Wybierz plik do przesłania.')

        return cleaned_data


class MaterialBulkForm(forms.ModelForm):
    """
    Wspólne ustawienia dla kilku materiałów dodawanych naraz + lista podpisanych wysyłek
    (pliki są już w Cloudinary, wysłane bezpośrednio z przeglądarki).
    """
    MAX_FILES = 50

    never_expires = forms.BooleanField(required=False, initial=True)
    uploads = forms.CharField(widget=forms.HiddenInput)

    class Meta:
        model = AdvertisementMaterial
        fields = ['stand', 'status', 'duration', 'expires_at']

    def clean_uploads(self):
        try:
            items = json.loads(self.cleaned_data['uploads'])
        except json.JSONDecodeError:
            raise forms.ValidationError('Nieprawidłowa lista plików.')
        if not isinstance(items, list) or not items:
            raise forms.ValidationError('Wybierz co najmniej jeden plik.')
        if len(items) > self.MAX_FILES:
            raise forms.ValidationError(f'Jednorazowo można dodać maksymalnie {self.MAX_FILES} plików.')

        verified = []
        for index, item in enumerate(items, start=1):
            try:
                verified.append(verify_direct_upload(item))
            except DirectUploadError as exc:
                name = item.get('name') if isinstance(item, dict) else None
                raise forms.ValidationError(f'Plik {name or f"nr {index}"}: {exc}')
        return verified

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get('never_expires'):
            cleaned_data['expires_at'] = None
        elif not cleaned_data.get('expires_at'):
            self.add_error('expires_at', 'Wybierz datę wygaśnięcia lub zaznacz „Bezterminowy”.')
        return cleaned_data


class StandAnimationForm(forms.ModelForm):
    class Meta:
        model = Stand
        fields = ['transition_animation']
        labels = {
            'transition_animation': 'Animacja przejścia między materiałami',
        }
        widgets = {
            'transition_animation': forms.Select(attrs={'class': 'form-select'}),
        }

    def __init__(self, *args, **kwargs):
        user = kwargs.pop('user', None)
        super().__init__(*args, **kwargs)

        if user and user.is_editor() and user.managed_stand:
            if self.instance != user.managed_stand:
                self.fields['transition_animation'].disabled = True


class ScheduleForm(forms.ModelForm):
    materials = forms.ModelMultipleChoiceField(
        queryset=AdvertisementMaterial.objects.none(),
        widget=forms.CheckboxSelectMultiple,
        label="Materiały",
        error_messages={'required': 'Wybierz co najmniej jeden materiał.'},
    )

    class Meta:
        model = Schedule
        fields = ['name', 'mode', 'priority', 'valid_from', 'valid_to', 'is_enabled']
        widgets = {
            'name': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'np. Promocja weekendowa'}),
            'mode': forms.RadioSelect,
            'priority': forms.NumberInput(attrs={'class': 'form-control', 'min': 1, 'max': 10}),
            'valid_from': forms.DateInput(attrs={'class': 'form-control', 'type': 'date'}, format='%Y-%m-%d'),
            'valid_to': forms.DateInput(attrs={'class': 'form-control', 'type': 'date'}, format='%Y-%m-%d'),
            'is_enabled': forms.CheckboxInput(attrs={'class': 'form-check-input'}),
        }

    def __init__(self, *args, stand, **kwargs):
        super().__init__(*args, **kwargs)
        self.stand = stand
        self.fields['materials'].queryset = stand.materials.all().order_by('order', 'id')
        if self.instance.pk:
            self.fields['materials'].initial = [m.pk for m in self.instance.ordered_materials()]

    def clean(self):
        cleaned = super().clean()
        valid_from, valid_to = cleaned.get('valid_from'), cleaned.get('valid_to')
        if valid_from and valid_to and valid_to < valid_from:
            self.add_error('valid_to', 'Data końcowa nie może być wcześniejsza niż początkowa.')
        return cleaned

    def ordered_material_ids(self):
        """Kolejność materiałów = kolejność zaznaczonych pól w formularzu (lista jest przeciągalna)."""
        chosen = {m.pk for m in self.cleaned_data['materials']}
        ordered = []
        for raw in self.data.getlist(self.add_prefix('materials')):
            try:
                pk = int(raw)
            except (TypeError, ValueError):
                continue
            if pk in chosen and pk not in ordered:
                ordered.append(pk)
        return ordered

    def save(self, commit=True):
        schedule = super().save(commit=False)
        schedule.stand = self.stand
        if commit:
            schedule.save()
            self.save_materials()
        return schedule

    def save_materials(self):
        ids = self.ordered_material_ids()
        self.instance.material_links.exclude(material_id__in=ids).delete()
        existing = {link.material_id: link for link in self.instance.material_links.all()}
        for order, pk in enumerate(ids):
            link = existing.get(pk)
            if link is None:
                self.instance.material_links.create(material_id=pk, order=order)
            elif link.order != order:
                link.order = order
                link.save(update_fields=['order'])


class ScheduleSlotForm(forms.ModelForm):
    weekdays = forms.TypedMultipleChoiceField(
        choices=list(enumerate(WEEKDAY_SHORT)),
        coerce=int,
        widget=forms.CheckboxSelectMultiple(attrs={'class': 'btn-check'}),
        label="Dni tygodnia",
        error_messages={'required': 'Wybierz co najmniej jeden dzień.'},
    )

    class Meta:
        model = ScheduleSlot
        fields = ['weekdays', 'start_time', 'end_time']
        widgets = {
            'start_time': forms.TimeInput(attrs={'class': 'form-control', 'type': 'time'}, format='%H:%M'),
            'end_time': forms.TimeInput(attrs={'class': 'form-control', 'type': 'time'}, format='%H:%M'),
        }

    def clean_weekdays(self):
        return sorted(set(self.cleaned_data['weekdays']))


class BaseScheduleSlotFormSet(forms.BaseInlineFormSet):
    def clean(self):
        super().clean()
        if any(self.errors):
            return
        alive = [f for f in self.forms if f.cleaned_data and not f.cleaned_data.get('DELETE')]
        if not alive:
            raise forms.ValidationError('Dodaj co najmniej jeden przedział czasu.')


ScheduleSlotFormSet = forms.inlineformset_factory(
    Schedule, ScheduleSlot,
    form=ScheduleSlotForm,
    formset=BaseScheduleSlotFormSet,
    extra=0,
    min_num=1,
    validate_min=True,
    can_delete=True,
)

class MaterialReportForm(forms.Form):
    REPORT_FORMAT_CHOICES = (
        ('pdf', 'PDF'),
        ('excel', 'Excel'),
        ('csv', 'CSV'),
    )
    
    store = forms.ModelChoiceField(
        queryset=Store.objects.all(),
        required=False,
        empty_label="Wszystkie sklepy",
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    department = forms.ModelChoiceField(
        queryset=Department.objects.none(),
        required=False,
        empty_label="Wszystkie działy",
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    stand = forms.ModelChoiceField(
        queryset=Stand.objects.none(),
        required=False,
        empty_label="Wszystkie stoiska",
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    material_type = forms.ChoiceField(
        choices=(('', 'Wszystkie typy'),) + AdvertisementMaterial.TYPE_CHOICES,
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    status = forms.ChoiceField(
        choices=(('', 'Wszystkie statusy'),) + AdvertisementMaterial.STATUS_CHOICES,
        required=False,
        widget=forms.Select(attrs={'class': 'form-select'})
    )
    start_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'class': 'form-control', 'type': 'date'})
    )
    end_date = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={'class': 'form-control', 'type': 'date'})
    )
    report_format = forms.ChoiceField(
        choices=REPORT_FORMAT_CHOICES,
        initial='pdf',
        widget=forms.RadioSelect(attrs={'class': 'form-check-input'})
    )
    include_schedules = forms.BooleanField(
        required=False, 
        initial=True,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'})
    )
    include_analytics = forms.BooleanField(
        required=False, 
        initial=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'})
    )
    include_thumbnails = forms.BooleanField(
        required=False, 
        initial=False,
        widget=forms.CheckboxInput(attrs={'class': 'form-check-input'})
    )
    
    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        
        # Filter queryset based on user permissions
        if user:
            if user.is_superadmin():
                self.fields['department'].queryset = Department.objects.all()
                self.fields['stand'].queryset = Stand.objects.all()
            elif user.is_store_admin() and user.managed_store:
                self.fields['store'].queryset = Store.objects.filter(id=user.managed_store.id)
                self.fields['department'].queryset = Department.objects.filter(store=user.managed_store)
                self.fields['stand'].queryset = Stand.objects.filter(department__store=user.managed_store)
            elif user.is_editor() and user.managed_stand:
                self.fields['store'].queryset = Store.objects.filter(departments__stands=user.managed_stand)
                self.fields['department'].queryset = Department.objects.filter(stands=user.managed_stand)
                self.fields['stand'].queryset = Stand.objects.filter(id=user.managed_stand.id)
            else:
                self.fields['store'].queryset = Store.objects.none()
