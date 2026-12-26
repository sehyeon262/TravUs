"""Offline regression tests for sync_detail_info. Run python validation_sync.py in Backend."""
import io
import os
import unittest
from unittest.mock import Mock, patch

os.environ["DJANGO_SETTINGS_MODULE"] = "travus.validation_settings"
os.environ["TRAVUS_VALIDATION_DB"] = ":memory:"

import django

django.setup()

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.utils import timezone
from rest_framework.test import APIClient

from api.management.commands import sync_detail_info as command
from api.models import AccessibilityInfo, TravelSpot
from validation_capture import envelope


def item(**fields):
    return envelope({"contentid": "spot", **fields})


def empty():
    return {"response": {"header": {"resultCode": "0000"}, "body": {"items": ""}}}


class SyncChecks(unittest.TestCase):
    def setUp(self):
        # TravelSpot is unmanaged. Create both tables in an isolated database.
        with connection.schema_editor() as editor:
            editor.create_model(TravelSpot)
            editor.create_model(AccessibilityInfo)
        self.spot = TravelSpot.objects.create(
            content_id="spot", content_type_id="12", name="예시", address="서울",
            rating=0, review_count=0, view_count=0, bookmark_count=0, is_active=True,
            overview="이전 소개",
        )
        AccessibilityInfo.objects.create(travel_spot=self.spot, wheelchair=True,
                                         wheelchair_info="대여 가능")
        self.original = self.snapshot()
        self.responses = {
            "common": item(overview="새 소개"),
            "intro": item(infocenter="안내소"),
            "with_tour": item(wheelchair="대여 불가"),
        }

    def tearDown(self):
        with connection.schema_editor() as editor:
            editor.delete_model(AccessibilityInfo)
            editor.delete_model(TravelSpot)

    def snapshot(self):
        return TravelSpot.objects.values().get(), AccessibilityInfo.objects.values().get()

    def sync(self, during=None, **options):
        output = io.StringIO()
        with patch.object(command, "tour_api_service") as service, \
                patch.object(command.time, "sleep"):
            service.get_detail_common.return_value = self.responses["common"]
            service.get_detail_intro.return_value = self.responses["intro"]
            service.get_detail_with_tour.side_effect = during
            service.get_detail_with_tour.return_value = self.responses["with_tour"]
            call_command("sync_detail_info", stdout=output, **options)
        return output.getvalue()

    def rejected(self, endpoint, response):
        self.responses[endpoint] = response
        output = self.sync()
        self.assertEqual(self.snapshot(), self.original)
        self.assertIn("실패: 1개", output)
        self.assertIn("성공: 0개", output)

    def test_wrong_common_id(self):
        self.rejected("common", item(contentid="other", overview="다른 장소"))

    def test_wrong_intro_id(self):
        self.rejected("intro", item(contentid="other", infocenter="다른 안내소"))

    def test_wrong_accessibility_id(self):
        self.rejected("with_tour", item(contentid="other", wheelchair="불가"))

    def test_intro_api_error(self):
        response = item(infocenter="무시할 값")
        response["response"]["header"]["resultCode"] = "9999"
        self.rejected("intro", response)

    def test_missing_accessibility_response(self):
        self.rejected("with_tour", None)

    def test_missing_intro_response(self):
        self.rejected("intro", None)

    def test_accessibility_404(self):
        self.rejected("with_tour", {"status_code": 404})

    def test_malformed_accessibility_body(self):
        self.rejected("with_tour", {"response": {"header": {"resultCode": "0000"}}})

    def test_unknown_object_cannot_clear_facilities(self):
        self.rejected("with_tour", envelope({"unexpected": "value"}))

    def test_missing_intro_id(self):
        self.rejected("intro", envelope({"infocenter": "다른 안내소"}))

    def test_ambiguous_accessibility(self):
        response = item(wheelchair="불가")
        response["response"]["body"]["items"]["item"].append({"contentid": "other"})
        self.rejected("with_tour", response)

    def test_malformed_common_field(self):
        self.rejected("common", item(overview={"unexpected": "value"}))

    def test_missing_common_response(self):
        self.rejected("common", None)

    def test_empty_accessibility_not_a_completed_sync(self):
        self.responses["with_tour"] = empty()
        output = self.sync()
        self.assertEqual(self.snapshot(), self.original)
        self.assertIn("성공: 0개", output)

    def via_http_adapter(self, *payloads):
        replies = []
        for payload in payloads:
            reply = Mock(status_code=200)
            reply.json.return_value = payload
            replies.append(reply)
        output = io.StringIO()
        with patch("api.services.tour_api.requests.get", side_effect=replies) as get, \
                patch.object(command.time, "sleep"):
            call_command("sync_detail_info", stdout=output)
        self.assertEqual(get.call_count, len(replies))
        return output.getvalue()

    def test_common_no_results_through_http_adapter(self):
        output = self.via_http_adapter(empty())
        self.assertIn("건너뜀 (데이터 없음): 1개", output)
        self.assertEqual(self.snapshot(), self.original)

    def test_three_http_responses_through_detail_api(self):
        output = self.via_http_adapter(
            item(overview="공원", addr1="서울", mapx="126.978", mapy="37.5665"),
            item(infocenter="여행 안내소"), item(wheelchair="대여 불가", parking="가능"),
        )
        self.assertIn("성공: 1개", output)
        response = APIClient().get("/api/travel-spots/by_content_id/", {"content_id": "spot"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json()["accessibility"]["wheelchair"])
        self.assertTrue(response.json()["accessibility"]["parking"])
        self.spot.refresh_from_db()
        self.assertEqual(self.spot.overview, "공원")
        self.assertEqual(self.spot.description, "여행 안내소")
        self.assertEqual(str(self.spot.longitude), "126.9780000")

    def test_rollback_on_place_error(self):
        self.abort_update("travel_spots")
        self.assertIn("실패: 1개", self.sync())
        self.assertEqual(self.snapshot(), self.original)

    def test_rollback_on_facility_error(self):
        self.abort_update("accessibility_info")
        self.assertIn("실패: 1개", self.sync())
        self.assertEqual(self.snapshot(), self.original)

    @staticmethod
    def abort_update(table):
        with connection.cursor() as cursor:
            cursor.execute(f"""CREATE TRIGGER reject_update BEFORE UPDATE ON {table}
                               BEGIN SELECT RAISE(ABORT, 'injected write failure'); END""")

    def test_view_during_collection(self):
        statuses = []

        def read(_):
            statuses.append(APIClient().get(f"/api/travel-spots/{self.spot.pk}/").status_code)
            return self.responses["with_tour"]

        self.assertIn("성공: 1개", self.sync(read))
        self.assertEqual(statuses, [200])
        self.assertEqual(TravelSpot.objects.get().view_count, 1)
        self.assertFalse(AccessibilityInfo.objects.get().wheelchair)

    def test_late_sync_cannot_replace_another_commit(self):
        saved = []

        def interleave(_):
            self.sync()
            saved.append(self.snapshot())
            return item(wheelchair="가능")

        self.sync(interleave)
        self.assertEqual(len(saved), 1)
        self.assertFalse(saved[0][1]["wheelchair"])
        self.assertEqual(self.snapshot(), saved[0])

    def test_inactive_during_collection(self):
        def deactivate(_):
            TravelSpot.objects.update(is_active=False)
            return self.responses["with_tour"]

        self.sync(deactivate)
        self.assertFalse(TravelSpot.objects.get().is_active)
        self.assertEqual(AccessibilityInfo.objects.values().get(), self.original[1])

    def test_repeated_sync(self):
        for _ in range(3):
            self.assertIn("성공: 1개", self.sync())
        spot, facility = self.snapshot()  # get() enforces a single row in each table
        self.assertEqual(spot["overview"], "새 소개")
        self.assertEqual(spot["description"], "안내소")
        self.assertIsNotNone(spot["last_synced_at"])
        self.assertIs(facility["wheelchair"], False)
        self.assertEqual(facility["source_payload"]["wheelchair"], "대여 불가")

    def test_retry_after_error(self):
        self.responses["with_tour"] = None
        self.sync()
        self.responses["with_tour"] = item(wheelchair="대여 불가")
        self.sync(skip_existing=True)
        self.assertFalse(AccessibilityInfo.objects.get().wheelchair)
        self.assertIsNotNone(TravelSpot.objects.get().last_synced_at)

    def test_skip_existing_repairs_missing_child(self):
        TravelSpot.objects.update(description="이미 있는 설명", last_synced_at=timezone.now())
        AccessibilityInfo.objects.all().delete()
        self.sync(skip_existing=True)
        self.assertEqual(AccessibilityInfo.objects.filter(wheelchair=False).count(), 1)
        self.assertEqual(TravelSpot.objects.get().description, "이미 있는 설명")

    def test_no_network_wait_inside_transaction(self):
        observed = []

        def observe(endpoint):
            def respond(*args, **kwargs):
                observed.append((endpoint, connection.in_atomic_block))
                return self.responses[endpoint]
            return respond

        def observe_sleep(_):
            observed.append(("sleep", connection.in_atomic_block))

        with patch.object(command, "tour_api_service") as service, \
                patch.object(command.time, "sleep", side_effect=observe_sleep):
            for key in self.responses:
                getattr(service, "get_detail_" + key).side_effect = observe(key)
            output = io.StringIO()
            call_command("sync_detail_info", stdout=output)
        self.assertIn("성공: 1개", output.getvalue())
        self.assertEqual([k for k, _ in observed if k != "sleep"], list(self.responses))
        self.assertFalse(any(atomic for _, atomic in observed))

    def test_strict_mode_finishes_batch_before_signalling_error(self):
        other = TravelSpot.objects.get()
        other.pk = None
        other.content_id = "other"
        other.save()
        with patch.object(command, "tour_api_service") as service, \
                patch.object(command.time, "sleep"), self.assertRaises(CommandError):
            service.get_detail_common.side_effect = lambda content_id, **_: (
                None if content_id == "spot" else item(contentid=content_id, overview="정상")
            )
            service.get_detail_intro.return_value = empty()
            service.get_detail_with_tour.return_value = item(contentid="other", parking="가능")
            call_command("sync_detail_info", fail_on_error=True, stdout=io.StringIO())
        other.refresh_from_db()
        self.assertEqual(other.overview, "정상")
        self.assertTrue(other.accessibility.parking)
        self.assertIsNone(TravelSpot.objects.get(content_id="spot").last_synced_at)


if __name__ == "__main__":
    unittest.main(verbosity=2)
