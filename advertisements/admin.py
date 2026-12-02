from django.contrib import admin
from .models import Store, Department, Stand, AdvertisementMaterial, Schedule, ScheduleSlot, ScheduleMaterial, PlayerStatus, ActivityLog

@admin.register(Store)
class StoreAdmin(admin.ModelAdmin):
    list_display = ('name', 'location', 'created_at', 'updated_at')

@admin.register(Department)
class DepartmentAdmin(admin.ModelAdmin):
    list_display = ('name', 'store', 'created_at', 'updated_at')

@admin.register(Stand)
class StandAdmin(admin.ModelAdmin):
    list_display = ('name', 'department', 'display_time', 'transition_animation')

@admin.register(AdvertisementMaterial)
class AdvertisementMaterialAdmin(admin.ModelAdmin):
    list_display = ('id', 'stand', 'material_type', 'status', 'expires_at', 'order')
    list_filter = ('material_type', 'status')
    search_fields = ('stand__name',)

class ScheduleSlotInline(admin.TabularInline):
    model = ScheduleSlot
    extra = 0


class ScheduleMaterialInline(admin.TabularInline):
    model = ScheduleMaterial
    extra = 0
    raw_id_fields = ('material',)


@admin.register(Schedule)
class ScheduleAdmin(admin.ModelAdmin):
    list_display = ('name', 'stand', 'mode', 'priority', 'valid_from', 'valid_to', 'is_enabled')
    list_filter = ('mode', 'is_enabled')
    search_fields = ('name', 'stand__name')
    inlines = [ScheduleSlotInline, ScheduleMaterialInline]

@admin.register(PlayerStatus)
class PlayerStatusAdmin(admin.ModelAdmin):
    list_display = ('stand', 'is_online', 'last_seen', 'ip_address')



@admin.register(ActivityLog)
class ActivityLogAdmin(admin.ModelAdmin):
    list_display = ('created_at', 'user_name', 'action', 'object_type', 'object_label', 'context_label')
    list_filter = ('action', 'object_type')
    search_fields = ('object_label', 'user_name', 'context_label')
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
