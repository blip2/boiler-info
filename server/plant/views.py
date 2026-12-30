import json

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import Device, Telemetry
from .telemetry import clean_fields, from_ns, store

MAX_BATCH = 1000


@csrf_exempt
@require_POST
def ingest(request):
    """Store a batch: {"readings": [{"ts": <ns>, "clock_ok": true, "fields": {...}}]}.

    A 200 means the whole batch has been dealt with and the sender can drop it. Unusable
    readings are counted, not refused, so one bad row cannot block the sender's queue.
    """
    scheme, _, token = request.headers.get("Authorization", "").partition(" ")
    device = None
    if scheme.lower() == "bearer" and token:
        device = Device.objects.filter(token_hash=Device.hash_token(token)).first()
    if device is None:
        return JsonResponse({"error": "invalid token"}, status=401)

    try:
        readings = json.loads(request.body)["readings"]
    except (ValueError, KeyError, TypeError):
        return JsonResponse({"error": "expected JSON with a readings list"}, status=400)
    if not isinstance(readings, list) or len(readings) > MAX_BATCH:
        return JsonResponse({"error": f"readings must be a list of up to {MAX_BATCH}"}, status=400)

    rows, unusable = [], 0
    for reading in readings:
        try:
            ts = from_ns(reading["ts"])
            fields = clean_fields(reading["fields"])
            clock_ok = reading.get("clock_ok")
        except (KeyError, TypeError, ValueError, AttributeError):
            unusable += 1
            continue
        if not fields:
            unusable += 1
            continue
        if not isinstance(clock_ok, bool):
            clock_ok = None
        rows.append(Telemetry(device=device, ts=ts, clock_ok=clock_ok, **fields))

    store(rows)
    Device.objects.filter(pk=device.pk).update(last_seen=timezone.now())
    return JsonResponse({"received": len(rows), "unusable": unusable})
