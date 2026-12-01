"""Temas del feed: lo que la persona eligió la primera vez que entró (Profile.feed_topics).

- `null`: todavía no los elige (la app le muestra la pantalla para elegirlos).
- `[]`: los saltó; el feed sigue mostrando todo.
- `["Salud", ...]`: el modo "Mis temas" del Inicio (`?my_topics=1`) muestra solo las
  aportaciones con alguno de esos temas en sus categorías (o de ese tipo: consejos…).

`start_mode` (Profile.feed_start_mode) dice con qué empieza el Inicio al abrir la app:
"general" (todo) o "temas" (Mis temas). Se elige en el menú de 3 puntos del perfil propio;
en el filtro se puede cambiar de modo solo por esa vez.
"""
import re
from collections import Counter

from django.db.models import Q
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from . import models as ms
from .serializers import file_to_abs_url

MAX_TOPICS = 30
MAX_TOPIC_LENGTH = 100
MAX_OPTIONS = 40
# Etiquetas de estado, no temas.
NOT_TOPICS = {"aprobada", "aprobadas", "aprovada", "aprovadas", "procesando"}
START_MODES = ("general", "temas")


def clean_topics(value):
    """Lista de temas sin repetir (sin importar mayúsculas), sin vacíos. None si no es lista."""
    if not isinstance(value, list):
        return None
    topics, seen = [], set()
    for raw in value:
        topic = " ".join(str(raw or "").split())[:MAX_TOPIC_LENGTH]
        key = topic.casefold()
        if topic and key not in seen:
            seen.add(key)
            topics.append(topic)
    return topics[:MAX_TOPICS]


def topics_q(topics, prefix=""):
    """Q que deja las tareas con cualquiera de `topics` (como palabra completa en su ruta
    de categorías) o cuyo tipo (pch) sea uno de ellos."""
    query = Q(pk__in=[])
    for topic in topics or []:
        pattern = rf"(?:^|,)\s*{re.escape(topic)}\s*(?:,|$)"
        query |= Q(**{f"{prefix}categories__iregex": pattern}) | Q(**{f"{prefix}pch__iexact": topic})
    return query


def my_topics_for(user, params):
    """Temas con que filtra `?my_topics=1`: los de la persona o, si manda `topics` (lista JSON),
    solo los de esa lista que sí son suyos (en el Inicio quitó algunos de los marcados)."""
    import json

    topics = ms.Profile.objects.filter(user=user).values_list("feed_topics", flat=True).first() or []
    raw = params.get("topics")
    if not raw:
        return topics
    try:
        subset = clean_topics(json.loads(raw)) or []
    except (TypeError, ValueError):
        return topics
    wanted = {topic.casefold() for topic in subset}
    return [topic for topic in topics if topic.casefold() in wanted]


def topic_options(request):
    """Temas para elegir: los del catálogo (con imagen y descripción) y los más usados
    en las aportaciones publicadas."""
    from .views import exclude_hidden_tasks, exclude_testimonials

    options, seen = [], set()
    roots = ms.NewCategory.objects.filter(parent__isnull=True).order_by("name")
    for category in roots:
        key = category.name.casefold()
        if key in seen or key in NOT_TOPICS:
            continue
        seen.add(key)
        options.append({
            "name": category.name,
            "pch": category.pch,
            "description": category.description,
            "image_url": file_to_abs_url(category.image, request) if category.image else None,
        })

    tasks = exclude_testimonials(exclude_hidden_tasks(ms.Task.objects.all(), viewer=request.user))
    used = Counter()
    names = {}
    for categories in tasks.exclude(categories="").values_list("categories", flat=True)[:2000]:
        first = next((part.strip() for part in str(categories or "").split(",") if part.strip()), "")
        key = first.casefold()
        if not first or key in NOT_TOPICS:
            continue
        used[key] += 1
        names.setdefault(key, first)
    for key, _count in used.most_common():
        if len(options) >= MAX_OPTIONS:
            break
        if key in seen:
            continue
        seen.add(key)
        options.append({"name": names[key], "pch": "", "description": "", "image_url": None})
    return options


@api_view(["GET", "PUT"])
@permission_classes([IsAuthenticated])
def feed_topics(request):
    profile, _ = ms.Profile.objects.get_or_create(user=request.user)
    if request.method == "PUT":
        # Se puede mandar solo `topics`, solo `start_mode` o los dos.
        if "topics" not in request.data and "start_mode" not in request.data:
            return Response({"topics": "Manda los temas o el modo de inicio."}, status=400)
        fields = []
        if "topics" in request.data:
            topics = clean_topics(request.data.get("topics"))
            if topics is None:
                return Response({"topics": "Debe ser una lista de temas."}, status=400)
            profile.feed_topics = topics
            fields.append("feed_topics")
        if "start_mode" in request.data:
            start_mode = request.data.get("start_mode")
            if start_mode not in START_MODES:
                return Response({"start_mode": "Debe ser general o temas."}, status=400)
            profile.feed_start_mode = start_mode
            fields.append("feed_start_mode")
        profile.save(update_fields=fields)
        return Response({"topics": profile.feed_topics, "start_mode": profile.feed_start_mode})
    data = {"topics": profile.feed_topics, "start_mode": profile.feed_start_mode}
    if request.query_params.get("with_options") in ("1", "true", "True"):
        data["options"] = topic_options(request)
    return Response(data)
