from rest_framework import serializers
from .models import Store, Department, Stand, AdvertisementMaterial

class StoreSerializer(serializers.ModelSerializer):
    class Meta:
        model = Store
        fields = ['id', 'name', 'location']

class DepartmentSerializer(serializers.ModelSerializer):
    store = StoreSerializer(read_only=True)
    
    class Meta:
        model = Department
        fields = ['id', 'name', 'store']

class AdvertisementMaterialSerializer(serializers.ModelSerializer):
    file_url = serializers.SerializerMethodField()
    
    class Meta:
        model = AdvertisementMaterial
        # uhd_url / media_duration / updated_at — dla odtwarzacza Raspberry Pi (pobiera pliki do pamięci podręcznej)
        fields = ['id', 'material_type', 'file_url', 'uhd_url', 'order', 'duration', 'media_duration', 'updated_at']
    
    uhd_url = serializers.SerializerMethodField()

    def get_uhd_url(self, obj):
        return obj.uhd_url or None

    def get_file_url(self, obj):
        # Jedno źródło prawdy: wideo jako mp4, obrazy zoptymalizowane (f_auto, q_auto, limit 4K)
        if not obj.file:
            return None
        return obj.file_url or None
    
class StandSerializer(serializers.ModelSerializer):
    department = DepartmentSerializer(read_only=True)
    materials = serializers.SerializerMethodField()
    
    class Meta:
        model = Stand
        fields = ['id', 'name', 'department', 'display_time', 'transition_animation', 'materials']
    
    def get_materials(self, obj):
        # Only return active materials, ordered by the order field
        materials = obj.materials.filter(status='active').order_by('order')
        return AdvertisementMaterialSerializer(materials, many=True, context=self.context).data