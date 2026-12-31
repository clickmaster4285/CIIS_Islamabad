"""Talk to lane machines over HTTP digest login.

Hikvision access control and turnstile face machines receive employee faces
through ISAPI. Dahua face machines still use FaceInfoManager.
Every walk-through gate is asked whether it is alarming, and why.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import threading
from datetime import datetime, timedelta

import requests
from django.core.files.base import ContentFile
from django.utils import timezone
from requests.auth import HTTPDigestAuth

from .models import LaneAlarm, LaneAttendanceUse, LaneDevice, LaneDeviceLog, LaneRole

logger = logging.getLogger(__name__)

_PROBE_PATHS = (
    "/cgi-bin/magicBox.cgi?action=getDeviceType",
    "/cgi-bin/magicBox.cgi?action=getSerialNo",
    "/cgi-bin/magicBox.cgi?action=getMachineName",
)
_ALARM_PATHS = (
    "/cgi-bin/alarm.cgi?action=getInState",
    "/cgi-bin/alarm.cgi?action=getInStates",
)
_FACE_PATH = "/cgi-bin/FaceInfoManager.cgi?action=add"
_TIMEOUT = 8
_FACE_TIMEOUT = 20
_ALARM_DEDUPE = timedelta(minutes=2)


def _host_port(device: LaneDevice) -> tuple[str, int]:
    ip = (device.ip_address or "").strip()
    host = f"[{ip}]" if ":" in ip else ip
    return host, int(device.port or 80)


def _origin_from_location(location: str) -> str:
    location = (location or "").strip()
    if not location.startswith("http://") and not location.startswith("https://"):
        return ""
    # Keep scheme, host, and port only. The device may redirect / to its HTTPS page.
    rest = location.split("://", 1)[1]
    hostport = rest.split("/", 1)[0]
    scheme = location.split("://", 1)[0]
    if not hostport:
        return ""
    return f"{scheme}://{hostport}"


def _plain_get(url: str):
    kwargs = {"timeout": _TIMEOUT, "allow_redirects": False}
    if url.startswith("https://"):
        kwargs["verify"] = False
    return requests.request("GET", url, **kwargs)


def device_base_urls(device: LaneDevice) -> list[str]:
    """Addresses this machine actually answers on.

    Port 80 is HTTP. Some machines then redirect the browser to HTTPS on 443.
    HTTPS is not spoken on port 80, so that combination is not tried.
    """
    host, port = _host_port(device)
    http_base = f"http://{host}:{port}"
    https_same = f"https://{host}:{port}"
    https_443 = f"https://{host}:443"
    found: list[str] = []

    def _add(base: str) -> None:
        if base and base not in found:
            found.append(base)

    try:
        response = _plain_get(http_base + "/")
    except requests.exceptions.SSLError:
        _add(https_same)
    except requests.RequestException:
        response = None
    else:
        location = ""
        headers = getattr(response, "headers", None) or {}
        if hasattr(headers, "get"):
            location = headers.get("Location") or headers.get("location") or ""
        if response.status_code in (301, 302, 303, 307, 308):
            redirected = _origin_from_location(location)
            if redirected.startswith("https://"):
                _add(redirected)
            elif redirected:
                _add(redirected)
        else:
            _add(http_base)

    if port == 443:
        _add(https_same)
    elif https_443 not in found:
        try:
            _plain_get(https_443 + "/")
        except requests.RequestException:
            pass
        else:
            _add(https_443)
    if not found:
        _add(http_base)
    return found


def parse_dahua_kv(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key:
            out[key] = value.strip()
    return out


def parse_alarm_body(text: str) -> dict:
    """Turn a Dahua alarm page into alarming yes/no and a short reason."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    states: list[tuple[int, int]] = []
    for line in lines:
        match = re.search(r"(?:channels|alarm)\[(\d+)\]\.state\s*=\s*(\d+)", line, re.I)
        if match:
            states.append((int(match.group(1)), int(match.group(2))))
    active = [index for index, state in states if state]
    if active:
        labels = ", ".join(str(index + 1) for index in active)
        return {
            "alarming": True,
            "reason": (
                f"Alarm input {labels} is on. "
                "The gate did not say which side or height the metal was in."
            ),
        }
    interesting = [
        line
        for line in lines
        if re.search(r"zone|metal|left|right|alarm", line, re.I) and re.search(r"=1\b|=true\b", line, re.I)
    ]
    if interesting:
        return {"alarming": True, "reason": "; ".join(interesting[:4])[:400]}
    return {"alarming": False, "reason": ""}


def _auth(device: LaneDevice) -> HTTPDigestAuth:
    return HTTPDigestAuth(device.username or "", device.password or "")


def _request(method: str, url: str, device: LaneDevice, **kwargs):
    kwargs.setdefault("timeout", _TIMEOUT)
    kwargs.setdefault("allow_redirects", False)
    if url.startswith("https://"):
        kwargs.setdefault("verify", False)
    return requests.request(method, url, auth=_auth(device), **kwargs)


def configured(device: LaneDevice) -> str:
    if not device.is_active:
        return "This machine is turned off in the panel."
    if not device.ip_address:
        return "Enter the IP address."
    if not (device.username or "").strip():
        return "Enter the username."
    if not (device.password or "").strip():
        return "Enter the password."
    return ""


def _xml_text(body: str, tag: str) -> str:
    match = re.search(rf"<{tag}>([^<]*)</{tag}>", body or "", re.I)
    return match.group(1).strip() if match else ""


def _friendly_error(exc: Exception) -> str:
    text = str(exc)
    if "UNEXPECTED_EOF" in text or "SSL" in text:
        return "This port does not speak HTTPS. Use port 80 for HTTP, or port 443 if the machine redirects to HTTPS."
    if "timed out" in text.lower() or "Timeout" in type(exc).__name__:
        return "The machine did not answer in time. Check the IP address and that this computer can reach it."
    if "refused" in text.lower() or "10061" in text:
        return "Nothing answered on that IP and port."
    return "The machine could not be reached."


def test_device(device: LaneDevice) -> dict:
    problem = configured(device)
    if problem:
        _save_test(device, ok=False, message=problem, summary="")
        return {"ok": False, "message": problem}

    errors: list[str] = []
    # Access control and the turnstile face reader here are Hikvision.
    # The walk-through gate is Dahua. The other brand is tried only if the first page is missing.
    brands = ("dahua", "hikvision") if device.role == LaneRole.WALKTHROUGH else ("hikvision", "dahua")
    for base in device_base_urls(device):
        for brand in brands:
            if brand == "hikvision":
                result = _probe_hikvision(device, base, errors)
            else:
                result = _probe_dahua(device, base, errors)
            if result is None:
                continue
            _save_test(device, ok=result["ok"], message=result["message"], summary=result.get("device_summary", ""))
            return result

    if device.role == LaneRole.WALKTHROUGH:
        fallback = "The walk-through gate did not answer the Dahua login page."
    else:
        fallback = "The access controller did not answer the Hikvision login page."
    message = errors[0] if errors else fallback
    _save_test(device, ok=False, message=message, summary="")
    return {"ok": False, "message": message}


def _probe_dahua(device: LaneDevice, base: str, errors: list[str]) -> dict | None:
    summary_parts: list[str] = []
    found = False
    for path in _PROBE_PATHS:
        try:
            response = _request("GET", base + path, device)
        except requests.RequestException as exc:
            errors.append(_friendly_error(exc))
            return None
        if response.status_code == 401:
            return {"ok": False, "message": "The machine refused the username or password."}
        if response.status_code >= 400:
            continue
        body = (response.text or "").strip()
        if not body or body.lower().startswith("<!doctype") or body.lower().startswith("<html"):
            continue
        found = True
        parsed = parse_dahua_kv(body)
        for key in ("type", "sn", "serialNo", "name"):
            if parsed.get(key):
                summary_parts.append(parsed[key])
    if not found:
        return None
    summary = " · ".join(dict.fromkeys(["Dahua", *summary_parts]))[:300]
    return {
        "ok": True,
        "message": f"Connected. The machine says: {summary}.",
        "device_summary": summary,
    }


def _probe_hikvision(device: LaneDevice, base: str, errors: list[str]) -> dict | None:
    try:
        response = _request("GET", base + "/ISAPI/System/deviceInfo", device)
    except requests.RequestException as exc:
        errors.append(_friendly_error(exc))
        return None
    if response.status_code == 401:
        return {"ok": False, "message": "The machine refused the username or password."}
    body = response.text or ""
    if response.status_code != 200 or not ("deviceInfo" in body or "<model>" in body or "<deviceName>" in body):
        return None
    bits = ["Hikvision"]
    for tag in ("deviceName", "model", "serialNumber"):
        value = _xml_text(body, tag)
        if value:
            bits.append(value)
    summary = " · ".join(bits)[:300]
    return {
        "ok": True,
        "message": f"Connected. The machine says: {summary}.",
        "device_summary": summary,
    }


def _save_test(device: LaneDevice, *, ok: bool, message: str, summary: str) -> None:
    device.last_test_ok = ok
    device.last_test_at = timezone.now()
    device.last_test_message = message[:512]
    device.device_summary = summary[:300]
    device.save(
        update_fields=[
            "last_test_ok",
            "last_test_at",
            "last_test_message",
            "device_summary",
            "updated_at",
        ]
    )


def check_walkthrough_alarm(device: LaneDevice) -> dict:
    if device.role != LaneRole.WALKTHROUGH:
        return {"ok": False, "message": "Only the walk-through gate reports this alarm."}
    problem = configured(device)
    if problem:
        return {"ok": False, "message": problem}

    last_body = ""
    reached = False
    for base in device_base_urls(device):
        try:
            probe = _request("GET", base + _PROBE_PATHS[0], device)
        except requests.RequestException as exc:
            continue
        if probe.status_code == 401:
            return {"ok": False, "message": "The machine refused the username or password."}
        for path in _ALARM_PATHS:
            try:
                response = _request("GET", base + path, device)
            except requests.RequestException:
                continue
            if response.status_code == 401:
                return {"ok": False, "message": "The machine refused the username or password."}
            if response.status_code >= 400:
                continue
            body = (response.text or "").strip()
            if not body or body.lower().startswith("<html"):
                continue
            reached = True
            last_body = body[:2000]
            parsed = parse_alarm_body(body)
            if parsed["alarming"]:
                _record_alarm(device, parsed["reason"], last_body)
                message = parsed["reason"]
                _save_alarm_check(device, message)
                return {"ok": True, "alarming": True, "message": message}
        if reached:
            message = "The walk-through gate is quiet right now."
            _save_alarm_check(device, message)
            return {"ok": True, "alarming": False, "message": message}
    if not reached:
        message = (
            "This gate did not open an alarm page. "
            "A gate that only has a buzzer wire cannot send the reason over the network."
        )
        _save_alarm_check(device, message)
        return {"ok": False, "alarming": False, "message": message}
    message = "The walk-through gate is quiet right now."
    _save_alarm_check(device, message)
    return {"ok": True, "alarming": False, "message": message}


def _save_alarm_check(device: LaneDevice, message: str) -> None:
    device.last_alarm_check_at = timezone.now()
    device.last_alarm_check_message = message[:512]
    device.save(update_fields=["last_alarm_check_at", "last_alarm_check_message", "updated_at"])


def _record_alarm(device: LaneDevice, reason: str, detail: str) -> None:
    recent = (
        LaneAlarm.objects.filter(device=device, reason=reason, alarmed_at__gte=timezone.now() - _ALARM_DEDUPE)
        .order_by("-id")
        .first()
    )
    if recent:
        return
    LaneAlarm.objects.create(device=device, reason=reason[:400], detail=detail[:2000])


def _face_ok(body: str, status: int) -> bool:
    text = (body or "").strip()
    if status != 200 or not text:
        return False
    lowered = text.lower()
    if lowered.startswith("error") or "fail" in lowered[:40]:
        return False
    return lowered.startswith("ok") or "result=ok" in lowered or '"result" : true' in lowered or '"success"' in lowered


def _is_hikvision(device: LaneDevice) -> bool:
    summary = (device.device_summary or "").strip().lower()
    if summary.startswith("dahua"):
        return False
    if "hikvision" in summary:
        return True
    return device.role in (LaneRole.FACE_ENTRY, LaneRole.TURNSTILE_FACE)


_NO_FACE_IN_PHOTO = "The machine could not read a face in this photo. Use a clear front-facing photo."


def _isapi_result(response) -> tuple[bool, str]:
    if response.status_code == 401:
        return False, "The machine refused the username or password."
    body = (response.text or "").strip()
    lowered = body.lower()
    if "subpicanalysismodelingerror" in lowered or "picturemodelingfailed" in lowered:
        return False, _NO_FACE_IN_PHOTO
    data = {}
    if body.startswith("{"):
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            data = {}
    status_code = data.get("statusCode")
    status_string = str(data.get("statusString") or "")
    if response.status_code == 200 and (status_code in (1, "1") or status_string.upper() == "OK"):
        return True, ""
    detail = str(data.get("errorMsg") or data.get("subStatusCode") or status_string or body[:160] or "no detail")
    return False, f"The machine answered {response.status_code}: {detail}"


def _already_stored(response) -> bool:
    text = (response.text or "").lower()
    return any(
        token in text
        for token in (
            "alreadyexist",
            "already exist",
            "employeenoalreadyexist",
            "deviceuseralreadyexist",
            "facealreadyexist",
        )
    )


def _face_jpeg(photo: bytes) -> bytes:
    """Hikvision face terminals want a clear JPEG, about 60–200 KB, with the face filling the frame."""
    from io import BytesIO

    from PIL import Image

    image = Image.open(BytesIO(photo)).convert("RGB")
    width, height = image.size
    side = min(width, height)
    left = max(0, (width - side) // 2)
    top = max(0, min(height - side, int(height * 0.02)))
    crop = image.crop((left, top, left + side, top + side))
    prepared = crop.resize((960, 960))
    best = photo
    for quality in (92, 86, 78, 70):
        buf = BytesIO()
        prepared.save(buf, format="JPEG", quality=quality)
        best = buf.getvalue()
        if 60_000 <= len(best) <= 180_000:
            return best
        if len(best) < 60_000:
            break
    if len(best) > 180_000:
        prepared = crop.resize((720, 720))
        buf = BytesIO()
        prepared.save(buf, format="JPEG", quality=75)
        best = buf.getvalue()
    return best


def _hikvision_user_body(employee_no: str, name: str) -> dict:
    return {
        "UserInfo": {
            "employeeNo": employee_no[:32],
            "name": (name or employee_no)[:128],
            "userType": "normal",
            "Valid": {
                "enable": True,
                "beginTime": "2020-01-01T00:00:00",
                "endTime": "2037-12-31T23:59:59",
                "timeType": "local",
            },
            "doorRight": "1",
            "RightPlan": [{"doorNo": 1, "planTemplateNo": "1"}],
            "userVerifyMode": "face",
        }
    }


def _hikvision_face_parts(employee_no: str, name: str, jpeg: bytes, json_name: str = "FaceDataRecord") -> list:
    meta = json.dumps(
        {
            "faceLibType": "blackFD",
            "FDID": "1",
            "FPID": employee_no[:32],
            "name": (name or employee_no)[:128],
        }
    )
    return [
        (json_name, (None, meta, "application/json")),
        ("FaceImage", ("face.jpg", jpeg, "image/jpeg")),
    ]


def _push_hikvision_face(device: LaneDevice, *, user_id: str, user_name: str, photo: bytes) -> dict:
    employee_no = str(user_id or "").strip()[:32]
    if not employee_no:
        return {"ok": False, "message": "This employee has no number to store on the machine."}
    try:
        jpeg = _face_jpeg(photo)
    except Exception:
        return {"ok": False, "message": "The photo could not be prepared for this machine."}
    if len(jpeg) > 200_000:
        return {"ok": False, "message": "The photo is too large for this machine."}

    last = "The face page did not answer."
    user_body = _hikvision_user_body(employee_no, user_name)
    for base in device_base_urls(device):
        try:
            created = _request(
                "POST",
                base + "/ISAPI/AccessControl/UserInfo/Record?format=json",
                device,
                json=user_body,
                timeout=_FACE_TIMEOUT,
            )
        except requests.RequestException as exc:
            last = str(exc).splitlines()[0][:180]
            continue
        ok, message = _isapi_result(created)
        if created.status_code == 401:
            return {"ok": False, "message": message}
        if not ok and _already_stored(created):
            ok = False
            for method, path in (
                ("PUT", "/ISAPI/AccessControl/UserInfo/Modify?format=json"),
                ("PUT", "/ISAPI/AccessControl/UserInfo/SetUp?format=json"),
            ):
                try:
                    updated = _request(method, base + path, device, json=user_body, timeout=_FACE_TIMEOUT)
                except requests.RequestException as exc:
                    last = str(exc).splitlines()[0][:180]
                    break
                ok, message = _isapi_result(updated)
                if ok:
                    break
                last = message
            if not ok:
                return {"ok": False, "message": last}
        elif not ok:
            last = message
            continue

        parts = _hikvision_face_parts(employee_no, user_name, jpeg)
        try:
            face = _request(
                "POST",
                base + "/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json",
                device,
                files=parts,
                timeout=_FACE_TIMEOUT,
            )
        except requests.RequestException as exc:
            return {"ok": False, "message": str(exc).splitlines()[0][:180]}
        ok, message = _isapi_result(face)
        if ok:
            return {"ok": True, "message": f"{user_name} was sent."}
        if face.status_code == 401:
            return {"ok": False, "message": message}
        if _already_stored(face) or "exist" in (face.text or "").lower():
            from urllib.parse import quote

            replacements = (
                ("PUT", "/ISAPI/Intelligent/FDLib/FDSetUp?format=json", _hikvision_face_parts(employee_no, user_name, jpeg)),
                (
                    "PUT",
                    "/ISAPI/Intelligent/FDLib/FDModify?format=json&FDID=1&faceLibType=blackFD&FPID=" + quote(employee_no),
                    _hikvision_face_parts(employee_no, user_name, jpeg, "FaceDataModify"),
                ),
            )
            for method, path, replacement in replacements:
                try:
                    replaced = _request(method, base + path, device, files=replacement, timeout=_FACE_TIMEOUT)
                except requests.RequestException as exc:
                    last = str(exc).splitlines()[0][:180]
                    continue
                ok, message = _isapi_result(replaced)
                if ok:
                    return {"ok": True, "message": f"{user_name} was sent."}
                last = message
            return {"ok": False, "message": last}
        last = message
    return {"ok": False, "message": last}


def push_photo(device: LaneDevice, *, user_id: str, user_name: str, photo: bytes, filename: str) -> dict:
    problem = configured(device)
    if problem:
        return {"ok": False, "message": problem}
    if device.role == LaneRole.WALKTHROUGH:
        return {"ok": False, "message": "The walk-through gate does not take a face."}
    if _is_hikvision(device):
        return _push_hikvision_face(device, user_id=user_id, user_name=user_name, photo=photo)
    payload_json = {
        "UserID": user_id,
        "Info": {"UserName": user_name[:32], "PhotoData": [base64.b64encode(photo).decode("ascii")]},
    }
    last = "The face page did not answer."
    for base in device_base_urls(device):
        url = base + _FACE_PATH
        attempts = (
            {"data": {"UserID": user_id, "UserName": user_name[:32]}, "files": {"PhotoData": (filename, photo, "image/jpeg")}},
            {"json": payload_json},
        )
        for extra in attempts:
            try:
                response = _request("POST", url, device, timeout=_FACE_TIMEOUT, **extra)
            except requests.RequestException as exc:
                last = str(exc).splitlines()[0][:180]
                break
            if response.status_code == 401:
                return {"ok": False, "message": "The machine refused the username or password."}
            body = (response.text or "").strip()[:300]
            if _face_ok(body, response.status_code):
                return {"ok": True, "message": f"{user_name} was sent."}
            last = f"The machine answered {response.status_code}: {body or 'no detail'}"
    return {"ok": False, "message": last}


# Photo path -> how far the face is turned or tilted away from the camera, in degrees.
_PHOTO_TILT: dict[str, float] = {}
_TRY_PHOTOS = 3


def _photo_tilt(path: str, blob: bytes) -> float:
    """0 = straight into the camera. Raises MLServiceError when the ML node cannot be asked."""
    from ml.client import ml_analyze_faces

    if path not in _PHOTO_TILT:
        faces = ml_analyze_faces(blob).get("faces") or []
        if faces:
            box = lambda face: face.get("bbox") or [0, 0, 0, 0]  # noqa: E731
            main = max(faces, key=lambda face: (box(face)[2] - box(face)[0]) * (box(face)[3] - box(face)[1]))
            pose = main.get("pose") or {}
            _PHOTO_TILT[path] = max(abs(float(pose.get("yaw") or 0)), abs(float(pose.get("pitch") or 0)))
        else:
            _PHOTO_TILT[path] = 999.0
    return _PHOTO_TILT[path]


def _staff_photos(staff) -> list[tuple[bytes, str]]:
    """This employee's photos, the most front-facing first: a machine refuses a face that looks away."""
    from django.core.files.storage import default_storage

    from ml.client import MLServiceError
    from users.staff_photos import staff_display_photo_paths

    photos: list[tuple[float, str, bytes]] = []
    can_measure = True
    for path in staff_display_photo_paths(staff)[:10]:
        try:
            with default_storage.open(path, "rb") as handle:
                blob = handle.read()
        except OSError:
            continue
        tilt = 0.0 if "__front." in path.lower() else 500.0
        if tilt and can_measure:
            try:
                tilt = _photo_tilt(path, blob)
            except MLServiceError as exc:
                if exc.status_code in (400, 413, 422):
                    tilt = 999.0  # this picture itself is unusable
                else:
                    can_measure = False
        photos.append((tilt, path, blob))
    photos.sort(key=lambda item: item[0])
    return [(blob, path.rsplit("/", 1)[-1] or "face.jpg") for _tilt, path, blob in photos[:_TRY_PHOTOS]]


def push_staff_photos(device: LaneDevice, staff, photos: list[tuple[bytes, str]]) -> dict:
    """Send the best photo; when the machine finds no face in it, try the next one."""
    result = {"ok": False, "message": _NO_FACE_IN_PHOTO}
    for blob, filename in photos:
        result = push_photo(
            device,
            user_id=str(staff.pk),
            user_name=staff.full_name or str(staff.pk),
            photo=blob,
            filename=filename,
        )
        if result["ok"] or result["message"] != _NO_FACE_IN_PHOTO:
            break
    return result


def push_staff_face(staff_pk: int) -> None:
    """Copy one enrolled employee onto every face machine that has already connected."""
    from users.models import Staff

    devices = [
        device
        for device in LaneDevice.objects.filter(
            role__in=[LaneRole.FACE_ENTRY, LaneRole.TURNSTILE_FACE],
            is_active=True,
            last_test_ok=True,
        )
        if device.ip_address and device.username and device.password
    ]
    if not devices:
        return
    try:
        staff = Staff.objects.get(pk=staff_pk)
    except Staff.DoesNotExist:
        return
    photos = _staff_photos(staff)
    if not photos:
        return
    for device in devices:
        result = push_staff_photos(device, staff, photos)
        device.last_face_sync_at = timezone.now()
        device.last_face_sync_message = result["message"][:512]
        device.save(update_fields=["last_face_sync_at", "last_face_sync_message", "updated_at"])
        if not result["ok"]:
            logger.info("Lane face push to %s failed: %s", device.role, result["message"])


def send_enrolled_faces(device: LaneDevice, *, limit: int = 40) -> dict:
    from users.models import Staff

    if device.role == LaneRole.WALKTHROUGH:
        return {"ok": False, "message": "The walk-through gate does not take a face.", "sent": 0, "failed": 0}
    if not device.last_test_ok:
        return {
            "ok": False,
            "message": "Check the connection before sending faces.",
            "sent": 0,
            "failed": 0,
        }
    sent = 0
    failed = 0
    first_error = ""
    for staff in Staff.objects.order_by("full_name", "id"):
        photos = _staff_photos(staff)
        if not photos:
            continue
        result = push_staff_photos(device, staff, photos)
        if result["ok"]:
            sent += 1
        else:
            failed += 1
            if not first_error:
                first_error = f"{staff.full_name or staff.pk}: {result['message']}"
        if sent + failed >= limit:
            break
    if sent == 0 and failed == 0:
        message = "No employee has a face photo yet. Add the photo under Employees first."
    elif failed == 0:
        message = f"Sent {sent} employee face{'s' if sent != 1 else ''}."
    else:
        message = f"Sent {sent}. {failed} failed. {first_error}"
    device.last_face_sync_at = timezone.now()
    device.last_face_sync_message = message[:512]
    device.save(update_fields=["last_face_sync_at", "last_face_sync_message", "updated_at"])
    return {"ok": failed == 0 and sent > 0, "message": message, "sent": sent, "failed": failed}


def record_lane_log(device: LaneDevice, message: str, *, level: str = "info", detail: str = "", source: str = "panel", logged_at=None) -> None:
    when = logged_at or timezone.now()
    stamp = when.isoformat() if hasattr(when, "isoformat") else str(when)
    fingerprint = hashlib.sha256(f"{source}|{stamp}|{message}|{detail[:200]}".encode("utf-8")).hexdigest()[:40]
    LaneDeviceLog.objects.get_or_create(
        device=device,
        fingerprint=fingerprint,
        defaults={
            "logged_at": when,
            "source": source[:16],
            "level": level[:16],
            "message": message[:400],
            "detail": detail[:2000],
        },
    )


def seed_lane_log(device: LaneDevice) -> None:
    if device.logs.exists() or not device.last_test_at or not device.last_test_message:
        return
    record_lane_log(
        device,
        device.last_test_message,
        level="info" if device.last_test_ok else "error",
        logged_at=device.last_test_at,
    )


def _parse_when(value: str):
    text = (value or "").strip()
    if not text:
        return timezone.now()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        parsed = None
    if parsed is None:
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                parsed = datetime.strptime(text[:19], fmt)
            except ValueError:
                continue
            break
    if parsed is None:
        return timezone.now()
    if timezone.is_naive(parsed):
        return timezone.make_aware(parsed, timezone.get_current_timezone())
    return parsed


def _staff_for_device_number(employee_no: str):
    from users.models import Staff

    token = str(employee_no or "").strip()
    if not token:
        return None
    if token.isdigit():
        staff = Staff.objects.filter(pk=int(token)).first()
        if staff is not None:
            return staff
    return Staff.objects.filter(employee_id=token).first()


def _note_tag(record, tag: str) -> None:
    if tag and tag not in (record.notes or ""):
        record.notes = "; ".join(part for part in (record.notes, tag) if part)[:2000]


def _store_passage_photo(record, photo: bytes | None, *, checkout: bool) -> bool:
    """Keep the JPEG the access control took. Leave a photo that is already stored."""
    if not photo or not photo.startswith(b"\xff\xd8"):
        return False
    field = "check_out_image" if checkout else "image"
    if getattr(record, field):
        return False
    stamp = timezone.localtime().strftime("%Y%m%d%H%M%S")
    who = record.staff_id or "person"
    filename = f"lane-{who}-{'out' if checkout else 'in'}-{stamp}.jpg"
    getattr(record, field).save(filename, ContentFile(photo), save=False)
    return True


def record_face_passage(device: LaneDevice, staff, when, photo: bytes | None = None) -> str:
    """Save one face pass. A check-in machine never writes an exit time."""
    from users.attendance_service import AttendanceDecisionEngine
    from users.models import Attendance

    use = device.attendance_use or LaneAttendanceUse.NONE
    if use in (LaneAttendanceUse.NONE, LaneAttendanceUse.PREMISES_ENTRY, LaneAttendanceUse.PREMISES_EXIT) or device.role == LaneRole.WALKTHROUGH:
        return "premises" if use in (LaneAttendanceUse.PREMISES_ENTRY, LaneAttendanceUse.PREMISES_EXIT) else "ignored"
    record, _created = AttendanceDecisionEngine._get_or_create_today(staff, Attendance.SOURCE_ACCESS, when)
    local = timezone.localtime(when).strftime("%H:%M")
    checkout = use == LaneAttendanceUse.CHECK_OUT
    if checkout:
        if record.check_in is None or when <= record.check_in:
            return "no_check_in"
        if record.check_out is not None and when <= record.check_out:
            if _store_passage_photo(record, photo, checkout=True):
                record.save(update_fields=["check_out_image", "updated_at"])
                return "photo"
            return "already_out"
        record.check_out = when
        AttendanceDecisionEngine.apply_checkout_rules(record, staff, when, zone="exit")
        record.source = Attendance.SOURCE_ACCESS
        _note_tag(record, f"Check-out from {device.name}")
        fields = ["check_out", "status", "notes", "source", "updated_at"]
        if _store_passage_photo(record, photo, checkout=True):
            fields.append("check_out_image")
        record.save(update_fields=fields)
        return "check_out"
    if record.check_in is not None and when >= record.check_in:
        if _store_passage_photo(record, photo, checkout=False):
            record.save(update_fields=["image", "updated_at"])
            return "photo"
        return "already_in"
    record.check_in = when
    record.status = AttendanceDecisionEngine.determine_status(when, staff)
    record.source = Attendance.SOURCE_ACCESS
    _note_tag(record, f"Check-in from {device.name}")
    fields = ["check_in", "status", "notes", "source", "updated_at"]
    if _store_passage_photo(record, photo, checkout=False):
        fields.append("image")
    record.save(update_fields=fields)
    return f"check_in:{local}"


def apply_hikvision_face_events(device: LaneDevice, events: list) -> dict:
    """Turn face-pass events into attendance. Earliest pass of the day is the check-in."""
    ordered = []
    for event in events:
        if not isinstance(event, dict):
            continue
        if int(event.get("major") or 0) not in (0, 5):
            continue
        minor = event.get("minor")
        if minor not in (None, 75, "75"):
            continue
        when = _parse_when(str(event.get("time") or ""))
        employee_no = str(event.get("employeeNoString") or event.get("employeeNo") or "").strip()
        name = str(event.get("name") or "").strip()
        photo = event.pop("_photo", None)
        if not isinstance(photo, (bytes, bytearray)):
            photo = None
        ordered.append((when, employee_no, name, bytes(photo) if photo else None, event))
    ordered.sort(key=lambda item: item[0])
    marked: list[str] = []
    for when, employee_no, name, photo, event in ordered:
        staff = _staff_for_device_number(employee_no)
        who = (staff.full_name if staff is not None else "") or name or employee_no or "Unknown face"
        local = timezone.localtime(when).strftime("%H:%M")
        if staff is None:
            record_lane_log(
                device,
                f"{who} passed at {local}. This person is not in Employees.",
                source="device",
                level="warning",
                logged_at=when,
                detail=json.dumps(event, ensure_ascii=False)[:2000],
            )
            continue
        action = record_face_passage(device, staff, when, photo)
        saved_picture = "exists"
        if device.role != LaneRole.WALKTHROUGH:
            from users.attendance_day import remember_access_sighting

            sighting_kind = (
                "exit"
                if device.attendance_use in (LaneAttendanceUse.CHECK_OUT, LaneAttendanceUse.PREMISES_EXIT)
                else "entrance"
            )
            saved_picture = remember_access_sighting(
                device,
                staff,
                when,
                photo,
                str(event.get("serialNo") or ""),
                kind=sighting_kind,
            )
        if action.startswith("check_in"):
            message = f"{who} checked in at {local}."
            marked.append(who)
        elif action == "check_out":
            message = f"{who} checked out at {local}."
            marked.append(who)
        elif action == "premises":
            if device.attendance_use == LaneAttendanceUse.PREMISES_EXIT:
                message = f"{who} left the office at {local}."
            else:
                message = f"{who} entered the office at {local}."
            marked.append(who)
        elif action == "ignored":
            if saved_picture == "exists":
                continue
            if photo:
                message = f"Saved the picture of {who} at {local}."
                marked.append(who)
            else:
                message = f"{who} passed at {local}. This machine is not used for attendance."
        elif action == "photo":
            message = f"Saved the picture the access control took of {who}."
        elif action == "no_check_in":
            message = f"{who} passed at {local}. No check-in yet, so the exit was not saved."
        elif action == "already_out":
            message = f"{who} passed at {local}. Check-out stays earlier."
        else:
            message = f"{who} passed at {local}. Check-in stays at the first entry."
        record_lane_log(
            device,
            message,
            source="device",
            logged_at=when,
            detail=json.dumps({"employeeNo": employee_no, "action": action}, ensure_ascii=False),
        )
    return {"marked": marked}


def _enable_capture_pictures(device: LaneDevice, base: str) -> None:
    """Ask the access control to keep the picture it takes when a face matches."""
    try:
        response = _request("GET", base + "/ISAPI/AccessControl/AcsCfg?format=json", device, timeout=_TIMEOUT)
    except requests.RequestException:
        return
    if response.status_code != 200:
        return
    try:
        data = response.json()
    except ValueError:
        return
    cfg = data.get("AcsCfg")
    if not isinstance(cfg, dict):
        return
    wanted = {
        "uploadCapPic": True,
        "saveCapPic": True,
        "uploadVerificationPic": True,
        "saveVerificationPic": True,
        "saveFacePic": True,
        "uploadVerificationPicType": 1,
    }
    if all(cfg.get(key) == value for key, value in wanted.items()):
        return
    cfg.update(wanted)
    try:
        _request(
            "PUT",
            base + "/ISAPI/AccessControl/AcsCfg?format=json",
            device,
            json={"AcsCfg": cfg},
            headers={"Content-Type": "application/json"},
            timeout=_TIMEOUT,
        )
    except requests.RequestException:
        return


def _download_event_picture(device: LaneDevice, base: str, picture_url: str) -> bytes:
    from urllib.parse import urlparse

    raw = (picture_url or "").strip()
    if not raw:
        return b""
    if raw.startswith("http://") or raw.startswith("https://"):
        parsed = urlparse(raw)
        full = base + parsed.path + (f"?{parsed.query}" if parsed.query else "")
    elif raw.startswith("/"):
        full = base + raw
    else:
        full = base + "/" + raw
    try:
        response = _request("GET", full, device, timeout=_FACE_TIMEOUT)
    except requests.RequestException:
        return b""
    if response.status_code != 200:
        return b""
    body = response.content or b""
    return body if body.startswith(b"\xff\xd8") else b""


# Scans whose picture the machine would not give. Not asked again until the worker restarts.
_NO_PICTURE: set[str] = set()
_NO_PICTURE_MAX = 5000

# The full read and the live watch (lane_live) may hold the same scan: one saves at a time.
_SAVE_LOCK = threading.Lock()


def download_new_pictures(device: LaneDevice, pending: list, *, give_up: bool = True) -> int:
    """Download a scan's picture only when it is not stored yet and the person is an employee.

    The entry log covers two days and is read every poll, so without this every picture
    would be downloaded again each time. Returns how many pictures were requested.
    give_up=False: a missing picture is asked for again later (the scan is only just made).
    """
    from users.attendance_day import access_fingerprint
    from users.models import AttendanceSighting

    if not pending:
        return 0
    keyed = []
    for row, base in pending:
        when = _parse_when(str(row.get("time") or ""))
        keyed.append((access_fingerprint(device.pk, str(row.get("serialNo") or ""), when), row, base))
    stored = set(
        AttendanceSighting.objects.filter(fingerprint__in=[item[0] for item in keyed])
        .exclude(image="")
        .exclude(image__isnull=True)
        .values_list("fingerprint", flat=True)
    )
    known: dict[str, bool] = {}
    requested = 0
    for fingerprint, row, base in keyed:
        if fingerprint in stored or fingerprint in _NO_PICTURE:
            continue
        employee_no = str(row.get("employeeNoString") or row.get("employeeNo") or "").strip()
        if employee_no not in known:
            known[employee_no] = _staff_for_device_number(employee_no) is not None
        if not known[employee_no]:
            continue
        photo = _download_event_picture(device, base, str(row.get("pictureURL") or ""))
        requested += 1
        if photo:
            row["_photo"] = photo
        elif give_up:
            if len(_NO_PICTURE) >= _NO_PICTURE_MAX:
                _NO_PICTURE.clear()
            _NO_PICTURE.add(fingerprint)
    return requested


def _log_refused(device: LaneDevice, rows: list) -> None:
    for row in rows:
        when = _parse_when(str(row.get("time") or ""))
        record_lane_log(
            device,
            f"Face not recognised at {timezone.localtime(when).strftime('%H:%M')}.",
            source="device",
            level="warning",
            logged_at=when,
            detail=json.dumps({"refused": True, "serialNo": row.get("serialNo")}),
        )


def save_new_scans(device: LaneDevice, base: str, rows: list) -> None:
    """Save scans the live watch has just seen: accepted faces and refused ones."""
    accepted = [row for row in rows if row.get("minor") == 75]
    download_new_pictures(device, [(row, base) for row in accepted if row.get("pictureURL")], give_up=False)
    with _SAVE_LOCK:
        apply_hikvision_face_events(device, accepted)
        _log_refused(device, [row for row in rows if row.get("minor") == 76])


def collect_refused_faces(device: LaneDevice, base: str) -> int:
    """Log each face the machine did not recognise, for the alerts. It never touches attendance.

    Only the last hours are read: older refusals are not news. Returns how many the machine listed.
    """
    now = timezone.localtime()
    seen = 0
    for _page in range(8):
        payload = {
            "AcsEventCond": {
                "searchID": "lane-refused",
                "searchResultPosition": seen,
                "maxResults": 30,
                "major": 5,
                "minor": 76,
                "startTime": (now - timedelta(hours=3)).isoformat(timespec="seconds"),
                "endTime": (now + timedelta(hours=6)).isoformat(timespec="seconds"),
            }
        }
        try:
            response = _request(
                "POST",
                base + "/ISAPI/AccessControl/AcsEvent?format=json",
                device,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=_FACE_TIMEOUT,
            )
            body = (response.json().get("AcsEvent") or {}) if response.status_code < 400 else {}
        except (requests.RequestException, ValueError):
            break
        rows = body.get("InfoList") or []
        if isinstance(rows, dict):
            rows = [rows]
        with _SAVE_LOCK:
            _log_refused(device, rows)
        seen += len(rows)
        if body.get("responseStatusStrg") != "MORE" or not rows:
            break
    return seen


def collect_face_attendance(device: LaneDevice) -> dict:
    """Read successful face scans. Every access control keeps the picture. Attendance is saved only when this machine is set for check-in or check-out."""
    if device.role == LaneRole.WALKTHROUGH:
        return {"ok": True, "marked": [], "message": "This machine is not a face reader."}
    problem = configured(device)
    if problem:
        return {"ok": False, "marked": [], "message": problem}
    if not _is_hikvision(device):
        return {"ok": False, "marked": [], "message": "Attendance from a face scan is saved for Hikvision access control."}
    start = (timezone.localtime() - timedelta(days=2)).isoformat(timespec="seconds")
    end = (timezone.localtime() + timedelta(hours=6)).isoformat(timespec="seconds")
    events: list = []
    with_picture: list = []
    reached = False
    last = "The machine did not open its entry log."
    for base in device_base_urls(device):
        _enable_capture_pictures(device, base)
        position = 0
        try:
            for _page in range(8):
                payload = {
                    "AcsEventCond": {
                        "searchID": "lane-face",
                        "searchResultPosition": position,
                        "maxResults": 30,
                        "major": 5,
                        "minor": 75,
                        "picEnable": True,
                        "startTime": start,
                        "endTime": end,
                    }
                }
                response = _request(
                    "POST",
                    base + "/ISAPI/AccessControl/AcsEvent?format=json",
                    device,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                    timeout=_FACE_TIMEOUT,
                )
                if response.status_code == 401:
                    return {"ok": False, "marked": [], "message": "The machine refused the username or password."}
                if response.status_code >= 400:
                    last = f"The machine answered {response.status_code}."
                    break
                try:
                    data = response.json()
                except ValueError:
                    last = "The machine did not return an entry list."
                    break
                reached = True
                body = data.get("AcsEvent") or {}
                rows = body.get("InfoList") or []
                if isinstance(rows, dict):
                    rows = [rows]
                for row in rows:
                    if isinstance(row, dict) and row.get("pictureURL"):
                        with_picture.append((row, base))
                events.extend(rows)
                if body.get("responseStatusStrg") != "MORE" or not rows:
                    break
                position += len(rows)
        except requests.RequestException as exc:
            last = _friendly_error(exc)
            continue
        if reached:
            break
    if not reached:
        return {"ok": False, "marked": [], "message": last}
    download_new_pictures(device, with_picture)
    with _SAVE_LOCK:
        applied = apply_hikvision_face_events(device, events)
    collect_refused_faces(device, base)
    marked = applied["marked"]
    if device.attendance_use == LaneAttendanceUse.CHECK_OUT:
        kind = "check-out"
    elif device.attendance_use == LaneAttendanceUse.PREMISES_ENTRY:
        kind = "office entry"
    elif device.attendance_use == LaneAttendanceUse.PREMISES_EXIT:
        kind = "office exit"
    elif device.attendance_use == LaneAttendanceUse.NONE:
        kind = "picture"
    else:
        kind = "check-in"
    if marked:
        names = ", ".join(dict.fromkeys(marked))
        message = f"Saved {kind} for {names}."
    else:
        message = f"No new {kind}. Face scans already saved are left as they are."
    return {"ok": True, "marked": marked, "message": message}


def _pull_hikvision_logs(device: LaneDevice, base: str) -> int:
    payload = {
        "AcsEventCond": {
            "searchID": "lane",
            "searchResultPosition": 0,
            "maxResults": 30,
            "major": 0,
            "minor": 0,
        }
    }
    response = _request(
        "POST",
        base + "/ISAPI/AccessControl/AcsEvent?format=json",
        device,
        json=payload,
        headers={"Content-Type": "application/json"},
    )
    if response.status_code == 401:
        raise PermissionError("The machine refused the username or password.")
    if response.status_code >= 400:
        return -1
    try:
        data = response.json()
    except ValueError:
        return -1
    events = ((data.get("AcsEvent") or {}).get("InfoList")) or []
    if isinstance(events, dict):
        events = [events]
    saved = 0
    for event in events:
        if not isinstance(event, dict):
            continue
        when = _parse_when(str(event.get("time") or ""))
        name = str(event.get("name") or event.get("employeeNoString") or "").strip()
        major = event.get("major")
        minor = event.get("minor")
        message = name or f"Access event {major}/{minor}"
        detail = json.dumps(event, ensure_ascii=False)[:2000]
        before = LaneDeviceLog.objects.filter(device=device).count()
        record_lane_log(device, message, source="device", detail=detail, logged_at=when, level="info")
        if LaneDeviceLog.objects.filter(device=device).count() > before:
            saved += 1
    return saved


def _pull_dahua_logs(device: LaneDevice, base: str) -> int:
    response = _request(
        "GET",
        base + "/cgi-bin/recordFinder.cgi?action=find&name=AccessControlCardRec&count=30",
        device,
    )
    if response.status_code == 401:
        raise PermissionError("The machine refused the username or password.")
    if response.status_code >= 400:
        return -1
    body = response.text or ""
    if not body or body.lstrip().lower().startswith("<"):
        return -1
    rows: dict[int, dict[str, str]] = {}
    for line in body.splitlines():
        match = re.match(r"records\[(\d+)\]\.(\w+)=(.*)", line.strip())
        if not match:
            continue
        rows.setdefault(int(match.group(1)), {})[match.group(2)] = match.group(3).strip()
    saved = 0
    for row in rows.values():
        when = _parse_when(row.get("CreateTime") or row.get("Time") or "")
        who = row.get("CardName") or row.get("UserID") or row.get("CardNo") or "Gate record"
        status = row.get("Status") or row.get("ErrorCode") or ""
        message = f"{who} {status}".strip()
        before = LaneDeviceLog.objects.filter(device=device).count()
        record_lane_log(device, message, source="device", detail=json.dumps(row, ensure_ascii=False), logged_at=when)
        if LaneDeviceLog.objects.filter(device=device).count() > before:
            saved += 1
    return saved


def refresh_device_logs(device: LaneDevice) -> dict:
    seed_lane_log(device)
    if device.role in (LaneRole.FACE_ENTRY, LaneRole.TURNSTILE_FACE):
        result = collect_face_attendance(device)
        if result["ok"] or result["marked"]:
            record_lane_log(device, result["message"], level="info" if result["ok"] else "error")
            return {"ok": result["ok"], "message": result["message"], "pulled": len(result["marked"])}
    problem = configured(device)
    if problem:
        return {"ok": False, "message": problem, "pulled": 0}
    pulled = 0
    reached = False
    for base in device_base_urls(device):
        try:
            if device.role == LaneRole.WALKTHROUGH:
                count = _pull_dahua_logs(device, base)
                if count < 0:
                    count = _pull_hikvision_logs(device, base)
            else:
                count = _pull_hikvision_logs(device, base)
                if count < 0:
                    count = _pull_dahua_logs(device, base)
        except PermissionError as exc:
            return {"ok": False, "message": str(exc), "pulled": 0}
        except requests.RequestException:
            continue
        if count >= 0:
            reached = True
            pulled += count
            break
    if not reached:
        message = "The machine did not open a log page. Checks made from this panel are still listed."
        record_lane_log(device, message, level="warning")
        return {"ok": False, "message": message, "pulled": 0}
    message = f"Read {pulled} new log line{'s' if pulled != 1 else ''} from the machine."
    if pulled == 0:
        message = "The machine answered. No new log lines since the last read."
    record_lane_log(device, message)
    return {"ok": True, "message": message, "pulled": pulled}
