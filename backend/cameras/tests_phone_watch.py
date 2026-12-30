from unittest.mock import patch

from django.test import TestCase, override_settings

from cameras import detection_utils
from cameras.models import Camera, DetectionEvent, Nvr, Site
from cameras.phone_watch import PhoneWatch

PERSON = {"class_name": "person", "label": "person", "confidence": 0.9, "bbox": [0, 0, 200, 400]}


def phone(x):
    return {"class_name": "cell phone", "label": "cell phone", "confidence": 0.8, "bbox": [x, 100, x + 20, 140]}


@override_settings(DETECTION_CLIP_ENABLED=False)
class PhoneWatchTests(TestCase):
    def setUp(self):
        for state in (detection_utils._alert_active, detection_utils._alert_last_seen):
            state.clear()
            self.addCleanup(state.clear)
        site = Site.objects.create(name="ISLAMABAD", code="ISLAMABAD")
        nvr = Nvr.objects.create(site=site, name="N1", ip_address="10.0.0.5")
        self.camera = Camera.objects.create(
            nvr=nvr, name="Reception", code="C1", channel=1, purposes=["phone_detection"]
        )
        self.watch = PhoneWatch()
        self.addCleanup(self.watch.pool.shutdown)
        self.seen: list | None = []

    def sweep(self):
        def answer(url):
            if self.seen is None:
                raise ValueError("node down")
            if url.endswith("/live/status"):
                return {"cameras": [{"key": "k", "detections": len(self.seen)}]}
            return {"detections": self.seen}

        with patch.object(self.watch, "_get", side_effect=answer):
            return self.watch.sweep({"http://ml": {"k": self.camera}})

    def test_one_alert_while_the_phone_flickers(self):
        self.assertEqual(self.sweep(), 0)
        self.seen = [PERSON, phone(50)]
        self.assertEqual(self.sweep(), 1)
        self.seen = []
        self.sweep()
        self.seen = [PERSON, phone(120)]
        self.assertEqual(self.sweep(), 0)
        self.assertEqual(DetectionEvent.objects.filter(class_name="phone_detected").count(), 1)

    @override_settings(PHONE_ALERT_REARM_SEC=0)
    def test_alerts_again_once_the_phone_was_gone(self):
        self.seen = [PERSON, phone(50)]
        self.assertEqual(self.sweep(), 1)
        self.seen = None  # an unreachable node does not mean the phone is gone
        self.sweep()
        self.seen = [PERSON, phone(120)]
        self.assertEqual(self.sweep(), 0)
        self.seen = []
        self.sweep()
        self.seen = [PERSON, phone(120)]
        self.assertEqual(self.sweep(), 1)
