from rest_framework import viewsets, permissions, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from rest_framework.authtoken.models import Token
from django.utils import timezone
from .models import PlayerStatus, Store, Department



from .models import Stand, AdvertisementMaterial
from .scheduling import resolve_playlist
from .serializers import StandSerializer, AdvertisementMaterialSerializer
from accounts.models import User
from accounts.permissions import can_manage_store, manageable_stands

class IsPlayerOrAdmin(permissions.BasePermission):
    """
    Permission to only allow players or admins to access the API
    """
    def has_permission(self, request, view):
        return request.user and (request.user.is_player() or 
                                request.user.is_editor() or
                                request.user.is_store_admin() or
                                request.user.is_superadmin())
    
    def has_object_permission(self, request, view, obj):
        # Admin has access to all
        if request.user.is_superadmin():
            return True
            
        # Store admin can access all stands in their store
        if request.user.is_store_admin():
            if hasattr(obj, 'department'):  # Is a Stand
                return obj.department.store == request.user.managed_store
                
        # Editor can only access their stand
        if request.user.is_editor():
            return obj == request.user.managed_stand
            
        # Player can only access their stand
        if request.user.is_player():
            return obj == request.user.managed_stand
            
        return False

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated, IsPlayerOrAdmin])
def stand_materials(request, stand_id):
    """
    Playlista stoiska dla odtwarzacza — uwzględnia harmonogramy emisji.

    Poza danymi stoiska i listą materiałów zwraca:
    - playlist_version: odcisk playlisty (zmienia się tylko, gdy zmieni się jej zawartość),
    - next_change_at: najbliższy moment, w którym playlista może się zmienić (start/koniec
      harmonogramu, wygaśnięcie materiału) — odtwarzacz ustawia na ten moment odświeżenie.
    """
    try:
        stand = Stand.objects.select_related('department__store').get(pk=stand_id)
    except Stand.DoesNotExist:
        return Response({"error": "Stoisko nie istnieje"}, status=status.HTTP_404_NOT_FOUND)

    if not IsPlayerOrAdmin().has_object_permission(request, None, stand):
        return Response({"error": "Nie masz uprawnień do tego stoiska"}, status=status.HTTP_403_FORBIDDEN)

    playlist = resolve_playlist(stand)
    data = StandSerializer(stand, context={'request': request}).data
    data['materials'] = AdvertisementMaterialSerializer(playlist.materials, many=True, context={'request': request}).data
    data['playlist_mode'] = playlist.mode
    data['playlist_version'] = playlist.version
    data['active_schedules'] = [{'id': s.id, 'name': s.name} for s in playlist.schedules]
    data['next_change_at'] = (timezone.localtime(playlist.next_change_at).isoformat()
                              if playlist.next_change_at else None)
    return Response(data)


@api_view(['POST'])
@permission_classes([permissions.AllowAny])
def get_token(request):
    """
    Get or create a token for player authentication.
    Requires username and password.
    """
    username = request.data.get('username')
    password = request.data.get('password')
    
    if not username or not password:
        return Response({"error": "Podaj nazwę użytkownika i hasło"}, 
                      status=status.HTTP_400_BAD_REQUEST)
    
    user = None
    try:
        user = User.objects.get(username=username)
    except User.DoesNotExist:
        return Response({"error": "Nieprawidłowa nazwa użytkownika lub hasło"}, 
                      status=status.HTTP_401_UNAUTHORIZED)
    
    if not user.check_password(password):
        return Response({"error": "Nieprawidłowa nazwa użytkownika lub hasło"}, 
                      status=status.HTTP_401_UNAUTHORIZED)
    
    if not user.is_player():
        return Response({"error": "Tylko konta typu Odtwarzacz mogą uzyskać token"}, 
                      status=status.HTTP_403_FORBIDDEN)
    
    # Get or create token
    token, created = Token.objects.get_or_create(user=user)
    
    # Get stand info if available
    stand_info = None
    if user.managed_stand:
        stand_info = {
            "id": user.managed_stand.id,
            "name": user.managed_stand.name,
        }
    
    return Response({
        "token": token.key,
        "stand": stand_info
    })
    
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated, IsPlayerOrAdmin])
def report_player_status(request):
    """
    Report player status (heartbeat)
    """
    try:
        user = request.user
        if not (user.is_player() or user.is_superadmin() or user.is_editor()):
            return Response({"error": "Brak uprawnień"}, status=status.HTTP_403_FORBIDDEN)
        
        stand = getattr(user, 'managed_stand', None)
        if not stand:
            return Response({"error": "Brak przypisanego stoiska"}, status=status.HTTP_400_BAD_REQUEST)
        
        # Pobierz lub utwórz obiekt PlayerStatus
        player_status, created = PlayerStatus.objects.get_or_create(stand=stand)
        
        # Aktualizuj informacje o statusie
        player_status.last_seen = timezone.now()
        player_status.is_online = True
        player_status.ip_address = request.META.get('REMOTE_ADDR')
        player_status.user_agent = request.META.get('HTTP_USER_AGENT', '')
        
        # Aktualizacja opcjonalnych danych
        if 'screen_resolution' in request.data:
            player_status.screen_resolution = request.data['screen_resolution']
        if 'version' in request.data:
            player_status.version = request.data['version']
        if 'errors' in request.data:
            player_status.errors = request.data['errors']
            
        player_status.save()
        
        return Response({"status": "ok"})
        
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_player_status(request, stand_id):
    """
    Get player status
    """
    try:
        stand = Stand.objects.get(pk=stand_id)
        
        # Sprawdź uprawnienia
        user = request.user
        if not (user.is_superadmin() or 
                (user.is_store_admin() and stand.department.store == user.managed_store) or
                (user.is_editor() and stand == user.managed_stand)):
            return Response({"error": "Brak uprawnień"}, status=status.HTTP_403_FORBIDDEN)
            
        # Pobierz lub utwórz status odtwarzacza
        player_status, created = PlayerStatus.objects.get_or_create(stand=stand)
        
        # Sprawdź, czy status jest aktualny (ostatnia aktywność < 90 sekund)
        from datetime import timedelta
        is_online = False
        if player_status.last_seen:
            is_online = timezone.now() - player_status.last_seen <= timedelta(seconds=90)
            if player_status.is_online != is_online:
                player_status.is_online = is_online
                player_status.save(update_fields=['is_online'])
        
        return Response({
            "is_online": is_online,
            "last_seen": player_status.last_seen.isoformat() if player_status.last_seen else None,
            "ip_address": player_status.ip_address,
            "screen_resolution": player_status.screen_resolution,
            "version": player_status.version,
        })
    
    except Stand.DoesNotExist:
        return Response({"error": "Stoisko nie istnieje"}, status=status.HTTP_404_NOT_FOUND)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
    
    
@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_departments_for_store(request, store_id):
    """API do pobierania działów dla sklepu"""
    try:
        user = request.user
        store = Store.objects.get(pk=store_id)
        
        # Tylko działy, w których użytkownik ma jakieś stoisko do zarządzania
        stands = manageable_stands(user).filter(department__store=store)
        if not can_manage_store(user, store) and not stands.exists():
            return Response({"error": "Brak uprawnień"}, status=status.HTTP_403_FORBIDDEN)

        departments = Department.objects.filter(store=store)
        if not can_manage_store(user, store):
            departments = departments.filter(stands__in=stands).distinct()
        data = [{"id": dept.id, "name": dept.name} for dept in departments]
        return Response(data)
    except Store.DoesNotExist:
        return Response({"error": "Sklep nie istnieje"}, status=status.HTTP_404_NOT_FOUND)

@api_view(['GET'])
@permission_classes([permissions.IsAuthenticated])
def get_stands_for_department(request, department_id):
    """API do pobierania stoisk dla działu"""
    try:
        user = request.user
        department = Department.objects.get(pk=department_id)
        
        stands = manageable_stands(user).filter(department=department)
        if not stands.exists():
            return Response({"error": "Brak uprawnień"}, status=status.HTTP_403_FORBIDDEN)
        data = [{"id": stand.id, "name": stand.name} for stand in stands]
        return Response(data)
    except Department.DoesNotExist:
        return Response({"error": "Dział nie istnieje"}, status=status.HTTP_404_NOT_FOUND)
    
    
@api_view(['POST'])
@permission_classes([permissions.IsAuthenticated, IsPlayerOrAdmin])
def reset_player_token(request):
    import logging
    logger = logging.getLogger(__name__)
    user = request.user

    # Edytor resetuje swój własny token
    if user.is_editor():
        Token.objects.filter(user=user).delete()
        new_token = Token.objects.create(user=user)
        logger.info("Zresetowano token edytora %s", user.username)  # bez wartości tokenu w logach
        return Response({'token': new_token.key})

    # Odtwarzacz może zresetować swój token
    if user.is_player():
        Token.objects.filter(user=user).delete()
        new_token = Token.objects.create(user=user)
        logger.info("Zresetowano token odtwarzacza %s", user.username)  # bez wartości tokenu w logach
        return Response({'token': new_token.key})

    logger.warning("Odmowa resetu tokenu dla %s", user.username)
    return Response({'error': 'Brak uprawnień'}, status=status.HTTP_403_FORBIDDEN)
