from django.utils import timezone
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, Exists, OuterRef, Prefetch, Q
from django.shortcuts import get_object_or_404

from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.decorators import api_view, permission_classes, parser_classes
from rest_framework.parsers import JSONParser, MultiPartParser, FormParser
from rest_framework import status

from django.contrib.auth import get_user_model
User = get_user_model()

import logging

from api import blocks
from api.upload_validation import validate_chat_uploads
from .translation_views import save_sender_translation

from .models import (
    Message,
    MessageLike,
    MessageAttachment,
    Group,
    GroupMembership,
    GroupMessage,
    GroupMessageAttachment,
)
from .serializers import (
    UserSerializer,
    MessageSerializer,
    GroupCreateSerializer,
    GroupSerializer,
    GroupMembershipSerializer,
    GroupMessageSerializer,
)


CANNOT_MESSAGE = "No puedes escribirle a esta persona."


def _sender_name(user):
    return user.public_name


def _message_preview(message):
    content = (message.content or "").strip()
    if content:
        return content, "text"
    if message.image:
        return "Imagen", "image"
    if message.video:
        return "Video", "video"
    if getattr(message, "has_attachment", False):
        return "Archivo adjunto", "attachment"
    return "", "empty"


CHAT_DEFAULT_PAGE_SIZE = 10
CHAT_MAX_PAGE_SIZE = 100


def _page_params(request, default_size=CHAT_DEFAULT_PAGE_SIZE):
    """Lee `page` y `page_size` de la query. Lanza ValueError/TypeError si no son enteros."""
    page = max(int(request.query_params.get('page', 1)), 1)
    page_size = int(request.query_params.get('page_size', default_size))
    page_size = min(max(page_size, 1), CHAT_MAX_PAGE_SIZE)
    return page, page_size


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_message(request, message_id):
    message = get_object_or_404(Message, id=message_id)

    # solo el que lo envió puede borrarlo
    if message.sender != request.user:
        return Response(
            {'error': 'Solo puedes borrar tus propios mensajes.'},
            status=status.HTTP_403_FORBIDDEN
        )

    message.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['PATCH'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
@permission_classes([IsAuthenticated])
def update_message(request, message_id):
    message = get_object_or_404(Message, id=message_id)
    if message.sender != request.user:
        return Response({'error': 'Solo puedes editar tus propios mensajes.'}, status=status.HTTP_403_FORBIDDEN)
    if 'content' in request.data:
        message.content = request.data.get('content', '').strip()
        message.translations.all().delete()
    message.save(update_fields=['content'])
    return Response(MessageSerializer(message, context={'request': request}).data)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated])
def delete_group_message(request, message_id):
    message = get_object_or_404(GroupMessage, id=message_id)

    if message.sender != request.user:
        return Response(
            {'error': 'Solo puedes borrar tus propios mensajes.'},
            status=status.HTTP_403_FORBIDDEN
        )

    message.delete()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(['PATCH'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
@permission_classes([IsAuthenticated])
def update_group_message(request, message_id):
    message = get_object_or_404(GroupMessage, id=message_id)
    if message.sender != request.user:
        return Response(
            {'error': 'Solo puedes editar tus propios mensajes.'},
            status=status.HTTP_403_FORBIDDEN,
        )
    if 'content' in request.data:
        message.content = request.data.get('content', '').strip()
        message.translations.all().delete()
    message.save(update_fields=['content'])
    return Response(GroupMessageSerializer(message, context={'request': request}).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def delete_group(request, group_id):
    group = get_object_or_404(Group, id=group_id)

    # Solo el creador puede borrar el grupo
    if group.created_by != request.user:
        return Response(
            {'error': 'Solo el creador del grupo puede eliminarlo.'},
            status=status.HTTP_403_FORBIDDEN
        )

    group.delete()
    return Response({'status': 'group deleted'}, status=status.HTTP_200_OK)


class UnifiedConversationsView(APIView):
    """
    Devuelve una lista combinada de conversaciones:
    - type = 'direct'  → chats directos con otros usuarios
    - type = 'group'   → grupos donde el usuario es miembro (vía GroupMembership)
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, format=None):
        user = request.user
        hidden = blocks.hidden_ids(user)
        direct_qs = (
            Message.objects.annotate(
                has_attachment=Exists(
                    MessageAttachment.objects.filter(message_id=OuterRef("pk"))
                )
            )
            .filter(Q(sender=user) | Q(receiver=user))
            # Los chats con personas bloqueadas vuelven a salir al desbloquearlas.
            .exclude(Q(sender__in=hidden) | Q(receiver__in=hidden))
            .select_related(
                "sender",
                "receiver",
                "sender__profile",
                "receiver__profile",
            )
            .order_by("-timestamp", "-id")
        )

        direct_conversations = {}
        for msg in direct_qs:
            other = msg.receiver if msg.sender_id == user.id else msg.sender
            conversation = direct_conversations.get(other.id)
            if conversation is None:
                preview, message_type = _message_preview(msg)
                other_image = UserSerializer(other, context={'request': request}).data.get('image')
                conversation = {
                    "id": other.id,
                    "type": "direct",
                    "title": _sender_name(other),
                    "image": other_image,
                    "last_message": preview,
                    "last_timestamp": msg.timestamp,
                    "last_sender_name": _sender_name(msg.sender),
                    "last_message_type": message_type,
                    "unread_count": 0,
                }
                direct_conversations[other.id] = conversation
            if msg.receiver_id == user.id and not msg.is_read:
                conversation["unread_count"] += 1

        memberships = list(
            GroupMembership.objects.filter(user=user).select_related(
                "group",
                "group__created_by",
            )
        )
        membership_by_group = {
            membership.group_id: membership for membership in memberships
        }
        group_ids = list(membership_by_group)
        member_counts = {
            row["group_id"]: row["member_count"]
            for row in (
                GroupMembership.objects.filter(group_id__in=group_ids)
                .values("group_id")
                .annotate(member_count=Count("id"))
            )
        }

        group_conversations = {}
        group_messages_qs = (
            GroupMessage.objects.annotate(
                has_attachment=Exists(
                    GroupMessageAttachment.objects.filter(message_id=OuterRef("pk"))
                )
            )
            .filter(group_id__in=group_ids)
            .exclude(sender__in=hidden)
            .select_related("sender")
            .order_by("-timestamp", "-id")
        )
        for msg in group_messages_qs:
            membership = membership_by_group[msg.group_id]
            conversation = group_conversations.get(msg.group_id)
            if conversation is None:
                preview, message_type = _message_preview(msg)
                conversation = {
                    "last_message": preview,
                    "last_timestamp": msg.timestamp,
                    "last_sender_name": _sender_name(msg.sender),
                    "last_message_type": message_type,
                    "unread_count": 0,
                }
                group_conversations[msg.group_id] = conversation
            if (
                msg.sender_id != user.id
                and (
                    membership.last_read_at is None
                    or msg.timestamp > membership.last_read_at
                )
            ):
                conversation["unread_count"] += 1

        convs = list(direct_conversations.values())
        for membership in memberships:
            group = membership.group
            activity = group_conversations.get(
                group.id,
                {
                    "last_message": "",
                    "last_timestamp": None,
                    "last_sender_name": None,
                    "last_message_type": "empty",
                    "unread_count": 0,
                },
            )
            convs.append(
                {
                    "id": group.id,
                    "type": "group",
                    "title": group.name,
                    "image": None,
                    **activity,
                    "member_count": member_counts.get(group.id, 0),
                    "created_by": group.created_by_id,
                    "current_user_is_admin": membership.is_admin,
                }
            )

        for c in convs:
            ts = c["last_timestamp"]
            if ts is None:
                c["_sort_ts"] = 0.0
            else:
                c["_sort_ts"] = ts.timestamp()

        convs.sort(key=lambda c: c["_sort_ts"], reverse=True)

        for c in convs:
            ts = c["last_timestamp"]
            c["last_timestamp"] = ts.isoformat() if ts else None
            c.pop("_sort_ts", None)

        return Response(convs)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def like_unlike_message(request, message_id):
    message = get_object_or_404(Message, id=message_id)
    blocks.require_not_blocked(request.user, message.sender_id)
    like, created = MessageLike.objects.get_or_create(user=request.user, message=message)
    if not created:
        like.delete()
        return Response({'status': 'like removed'})
    return Response({'status': 'like added'})


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def users_who_liked_message(request, message_id):
    message = get_object_or_404(Message, id=message_id)
    users = [like.user for like in blocks.exclude_blocked(message.likes, request.user, "user")]
    serializer = UserSerializer(users, many=True)
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def user_list(request):
    try:
        users = blocks.exclude_blocked(User.objects.all(), request.user, "pk")
        serializer = UserSerializer(users, many=True, context={"request": request})
        return Response(serializer.data)
    except Exception as e:
        return Response({"error": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET', 'POST'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
@permission_classes([IsAuthenticated])
def message_list(request):
    """
    GET  -> lista paginada de mensajes directos con otro usuario (user_id)
    POST -> crea un mensaje directo, soporta:
            - content
            - image / video
            - attachments[]
            - reply_to  (id del mensaje al que responde)
    """
    if request.method == 'GET':
        user_id = request.query_params.get('user_id')
        if not user_id:
            return Response(
                {"error": "user_id is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            other_user = User.objects.get(id=user_id)
        except (User.DoesNotExist, ValidationError, ValueError):
            return Response(
                {"error": "User not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        try:
            page, page_size = _page_params(request)
        except (TypeError, ValueError):
            return Response(
                {"error": "Invalid page"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            messages = Message.objects.filter(
                Q(sender=request.user, receiver=other_user)
                | Q(sender=other_user, receiver=request.user)
            ).prefetch_related('translations').order_by('-timestamp', '-id')

            Message.objects.filter(
                sender=other_user,
                receiver=request.user,
                is_read=False,
            ).update(is_read=True, read_at=timezone.now())

            start = (page - 1) * page_size
            end = start + page_size
            paginated_messages = messages[start:end]

            serializer = MessageSerializer(
                paginated_messages,
                many=True,
                context={'request': request}
            )
            return Response(serializer.data)
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    # ================== POST ==================
    # Crear mensaje directo
    try:
        # 1) Validar receiver
        receiver_id = request.data.get('receiver')
        if not receiver_id:
            return Response(
                {"error": "Receiver ID is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        receiver = get_object_or_404(User, id=receiver_id)
        if blocks.are_blocked(request.user, receiver):
            return Response({"error": CANNOT_MESSAGE, "code": "blocked"}, status=status.HTTP_403_FORBIDDEN)

        # 2) Datos simples
        content = request.data.get('content', '')

        # 3) Archivos individuales (validados: tipo y tamano)
        upload_error = validate_chat_uploads(request)
        if upload_error:
            return Response({"error": upload_error}, status=status.HTTP_400_BAD_REQUEST)
        image = request.FILES.get('image')
        video = request.FILES.get('video')

        # 4) Mensaje al que responde (opcional)
        reply_to_id = request.data.get('reply_to')
        replied_to = None
        if reply_to_id:
            try:
                replied_to = Message.objects.get(id=reply_to_id)
            except Message.DoesNotExist:
                replied_to = None

        # 5) Crear el mensaje
        message = Message.objects.create(
            sender=request.user,
            receiver=receiver,
            content=content,
            image=image,
            video=video,
            replied_to=replied_to,
        )

        # 6) Adjuntos extra
        files = request.FILES.getlist('attachments')
        for f in files:
            ct = getattr(f, 'content_type', '') or ''
            MessageAttachment.objects.create(
                message=message,
                file=f,
                file_type=ct,
                is_image=ct.startswith('image/'),
                is_video=ct.startswith('video/'),
            )

        # 6b) Traducción en vivo enviada junto con el mensaje (opcional)
        save_sender_translation(request, message, "message")

        # 7) Serializar para salida
        out_serializer = MessageSerializer(
            message,
            context={'request': request}
        )
        return Response(out_serializer.data, status=status.HTTP_201_CREATED)

    except Exception:
        # El detalle (traceback) queda solo en el log del servidor.
        logging.getLogger(__name__).exception("Error creando mensaje directo")
        return Response(
            {"error": "No se pudo enviar el mensaje."},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR
        )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def create_group(request):
    serializer = GroupCreateSerializer(data=request.data)
    if not serializer.is_valid():
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    member_users = {
        member.id: member for member in serializer.validated_data.get("members", [])
        if not blocks.are_blocked(request.user, member)
    }
    member_users[request.user.id] = request.user

    with transaction.atomic():
        group = Group.objects.create(
            name=serializer.validated_data["name"],
            created_by=request.user,
        )
        GroupMembership.objects.bulk_create(
            [
                GroupMembership(
                    user=member,
                    group=group,
                    is_admin=member.id == request.user.id,
                )
                for member in member_users.values()
            ]
        )

    return Response(
        GroupSerializer(group, context={"request": request}).data,
        status=status.HTTP_201_CREATED,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def add_member(request, group_id):
    group = get_object_or_404(Group, id=group_id)

    # 👉 creador o admin puede agregar
    is_creator = group.created_by_id == request.user.id
    is_admin = GroupMembership.objects.filter(
        group=group, user=request.user, is_admin=True
    ).exists()

    if not (is_creator or is_admin):
        return Response({'error': 'Only admins can add members'}, status=status.HTTP_403_FORBIDDEN)

    user_id = request.data.get('user_id')
    if not user_id:
        return Response({'error': 'user_id requerido'}, status=status.HTTP_400_BAD_REQUEST)

    user = get_object_or_404(User, id=user_id)
    blocks.require_not_blocked(request.user, user)
    GroupMembership.objects.get_or_create(user=user, group=group)
    return Response({'status': 'member added'}, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def remove_member(request, group_id):
    group = get_object_or_404(Group, id=group_id)

    # 👉 creador o admin puede eliminar
    is_creator = group.created_by_id == request.user.id
    is_admin = GroupMembership.objects.filter(
        group=group, user=request.user, is_admin=True
    ).exists()

    if not (is_creator or is_admin):
        return Response({'error': 'Only admins can remove members'}, status=status.HTTP_403_FORBIDDEN)

    user_id = request.data.get('user_id')
    if not user_id:
        return Response({'error': 'user_id requerido'}, status=status.HTTP_400_BAD_REQUEST)

    user = get_object_or_404(User, id=user_id)
    GroupMembership.objects.filter(user=user, group=group).delete()
    return Response({'status': 'member removed'}, status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def make_admin(request, group_id):
    group = get_object_or_404(Group, id=group_id)

    # 👉 Puede hacer admin el creador o cualquier admin
    is_creator = group.created_by_id == request.user.id
    is_admin = GroupMembership.objects.filter(
        group=group,
        user=request.user,
        is_admin=True
    ).exists()

    if not (is_creator or is_admin):
        return Response(
            {'error': 'Solo administradores pueden hacer admin a otros.'},
            status=status.HTTP_403_FORBIDDEN
        )

    user_id = request.data.get('user_id')
    if not user_id:
        return Response(
            {'error': 'user_id requerido'},
            status=status.HTTP_400_BAD_REQUEST
        )

    user = get_object_or_404(User, id=user_id)

    membership, _ = GroupMembership.objects.get_or_create(
        user=user,
        group=group,
    )
    membership.is_admin = True
    membership.save()

    return Response(
        {'status': 'user promoted to admin'},
        status=status.HTTP_200_OK
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_groups(request):
    group_ids = (
        GroupMembership.objects
        .filter(user=request.user)
        .values_list('group_id', flat=True)
    )
    groups = Group.objects.filter(id__in=group_ids).prefetch_related(
        Prefetch(
            "groupmembership_set",
            queryset=GroupMembership.objects.select_related("user").order_by(
                "joined_at", "id"
            ),
            to_attr="prefetched_memberships",
        )
    ).distinct()
    serializer = GroupSerializer(groups, many=True, context={'request': request})
    return Response(serializer.data)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def group_messages(request, group_id):
    group = get_object_or_404(Group, id=group_id)
    membership = GroupMembership.objects.filter(
        group=group,
        user=request.user,
    ).first()
    if membership is None:
        return Response({'error': 'You are not a member of this group'}, status=status.HTTP_403_FORBIDDEN)

    opened_at = timezone.now()
    messages = GroupMessage.objects.filter(
        group=group,
        timestamp__lte=opened_at,
    ).exclude(sender__in=blocks.hidden_ids(request.user)).prefetch_related('translations').order_by('-timestamp', '-id')
    # Paginación opcional: sin `page` se devuelve el historial completo
    # (compatibilidad con clientes antiguos).
    if 'page' in request.query_params:
        try:
            page, page_size = _page_params(request)
        except (TypeError, ValueError):
            return Response({'error': 'Invalid page'}, status=status.HTTP_400_BAD_REQUEST)
        start = (page - 1) * page_size
        messages = messages[start:start + page_size]
    serializer = GroupMessageSerializer(messages, many=True, context={'request': request})
    data = serializer.data
    membership.last_read_at = opened_at
    membership.save(update_fields=["last_read_at"])
    return Response(data)

@api_view(['POST'])
@parser_classes([JSONParser, MultiPartParser, FormParser])
@permission_classes([IsAuthenticated])
def send_group_message(request, group_id):
    group = get_object_or_404(Group, id=group_id)
    if not GroupMembership.objects.filter(group=group, user=request.user).exists():
        return Response({'error': 'You are not a member of this group'}, status=status.HTTP_403_FORBIDDEN)

    content = request.data.get('content', '')

    upload_error = validate_chat_uploads(request)
    if upload_error:
        return Response({'error': upload_error}, status=status.HTTP_400_BAD_REQUEST)

    image = request.FILES.get('image')
    video = request.FILES.get('video')

    # reply_to para mensajes de grupo
    reply_to_id = request.data.get('reply_to')
    replied_to = None
    if reply_to_id:
        try:
            replied_to = GroupMessage.objects.get(id=reply_to_id)
        except GroupMessage.DoesNotExist:
            replied_to = None

    message = GroupMessage.objects.create(
        group=group,
        sender=request.user,
        content=content,
        image=image,
        video=video,
        replied_to=replied_to,
    )

    files = request.FILES.getlist('attachments')
    for f in files:
        GroupMessageAttachment.objects.create(
            message=message,
            file=f,
            file_type=getattr(f, 'content_type', '') or '',
            is_image=(getattr(f, 'content_type', '') or '').startswith('image/'),
            is_video=(getattr(f, 'content_type', '') or '').startswith('video/'),
        )

    save_sender_translation(request, message, "group_message")

    serializer = GroupMessageSerializer(message, context={'request': request})
    return Response(serializer.data, status=status.HTTP_201_CREATED)
