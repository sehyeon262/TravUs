import time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from api.accessibility import ACCESSIBILITY_FIELDS, EXTRA_TEXT_FIELDS, normalized_values
from api.models import AccessibilityInfo, TravelSpot
from api.services.tour_api import tour_api_service


# Only fields backed by travel_spots columns belong in this update.
COMMON_FIELDS = {
    "overview": "overview", "homepage": "homepage", "tel": "tel",
    "addr1": "address", "mapx": "longitude", "mapy": "latitude",
    "firstimage": "image_url", "firstimage2": "thumbnail_url",
    "areacode": "area_code", "sigungucode": "sigungu_code",
}
INTRO_FIELDS = {"12": "infocenter", "39": "infocenterfood", "32": "infocenterlodging"}
FACILITY_KEYS = {key for key, _, _ in ACCESSIBILITY_FIELDS} | set(EXTRA_TEXT_FIELDS)


class SyncConflict(Exception):
    """A listing changed while we were waiting for the provider."""


def read_item(result, content_id):
    """Return one object, or None for an explicitly empty successful response."""
    if (not isinstance(result, dict) or result.get("status_code", 200) != 200
            or not isinstance(result.get("response"), dict)):
        raise ValueError("Invalid response")
    response = result["response"]
    header = response.get("header")
    body = response.get("body")
    if not isinstance(header, dict) or header.get("resultCode") != "0000":
        raise ValueError("Request failed")
    if not isinstance(body, dict) or "items" not in body:
        raise ValueError("Missing items")
    items = body["items"]
    if items in ("", [], {}):
        return None
    if not isinstance(items, dict) or "item" not in items:
        raise ValueError("Malformed collection")
    entry = items["item"]
    if isinstance(entry, list):
        if not entry:
            return None
        if len(entry) != 1:
            raise ValueError("Ambiguous result")
        entry = entry[0]
    if not isinstance(entry, dict):
        raise ValueError("Malformed item")
    # Some single-object facility responses omit the identifier.
    if "contentid" in entry and str(entry["contentid"]) != content_id:
        raise ValueError("Unexpected place")
    return entry


def place_changes(spot, common, intro):
    updates = {}
    for key, field in COMMON_FIELDS.items():
        value = common.get(key)
        if value is None or value == "":
            continue
        if key in ("mapx", "mapy", "areacode", "sigungucode") and type(value) in (int, float):
            value = str(value)
        if not isinstance(value, str):
            raise ValueError("Invalid common field")
        updates[field] = value
    info_key = INTRO_FIELDS.get(spot.content_type_id)
    if not spot.description and info_key and intro:
        description = intro.get(info_key)
        if description is not None and not isinstance(description, str):
            raise ValueError("Invalid description")
        if description:
            updates["description"] = description
    return updates


@transaction.atomic
def save_details(spot, updates, facilities):
    # One conditional UPDATE checks the version and acquires the write lock.
    current = TravelSpot.objects.filter(
        pk=spot.pk, content_id=spot.content_id, content_type_id=spot.content_type_id, is_active=True,
        last_synced_at=spot.last_synced_at,
    )
    if "description" in updates:
        current = current.filter(description=spot.description)
    if current.update(last_synced_at=timezone.now(), **updates) != 1:
        raise SyncConflict
    AccessibilityInfo.objects.update_or_create(travel_spot=spot, defaults=facilities)


class Command(BaseCommand):
    help = "여행지별로 상세 정보와 무장애 정보를 함께 갱신합니다."

    def add_arguments(self, parser):
        parser.add_argument("--content-id", help="여행지 content_id")
        parser.add_argument("--area-code", help="지역 코드 (예: 1=서울, 39=제주)")
        parser.add_argument("--limit", type=int, help="업데이트할 최대 개수")
        parser.add_argument("--skip-existing", action="store_true",
                            help="소개와 무장애 정보가 모두 있는 여행지는 건너뛰기")
        parser.add_argument("--fail-on-error", action="store_true",
                            help="실패가 있으면 나머지 여행지 처리 후 오류로 종료")

    def handle(self, *args, **options):
        spots = TravelSpot.objects.filter(is_active=True).order_by("pk")
        if options["content_id"]:
            spots = spots.filter(content_id=options["content_id"])
        if options["area_code"]:
            spots = spots.filter(area_code=options["area_code"])
        if options["skip_existing"]:
            spots = spots.filter(
                Q(description__isnull=True) | Q(description="") |
                Q(accessibility__isnull=True) | Q(last_synced_at__isnull=True)
            )
        if options["limit"] is not None:
            if options["limit"] < 0:
                raise CommandError("--limit은 0 이상이어야 합니다.")
            spots = spots[:options["limit"]]

        total = spots.count()
        self.stdout.write(f"대상 여행지 {total}개, API 요청 간격 3초")
        updated = failed = skipped = not_found = 0
        for number, spot in enumerate(spots.iterator(chunk_size=200), 1):
            self.stdout.write(f"[{number}/{total}] {spot.name} (ID: {spot.content_id})")
            params = {"content_id": spot.content_id, "content_type_id": spot.content_type_id}
            stage = "상세"
            try:
                result = tour_api_service.get_detail_common(**params)
                if isinstance(result, dict) and result.get("status_code") == 404:
                    not_found += 1
                    continue
                common = read_item(result, spot.content_id)
                if common is None:
                    skipped += 1
                    continue
                if "contentid" not in common:
                    raise ValueError("Missing place identifier")

                time.sleep(3)
                stage = "소개"
                intro = read_item(tour_api_service.get_detail_intro(**params), spot.content_id)
                if intro and "contentid" not in intro:
                    raise ValueError("Missing intro identifier")
                updates = place_changes(spot, common, intro)

                time.sleep(3)
                stage = "무장애"
                raw = read_item(tour_api_service.get_detail_with_tour(spot.content_id), spot.content_id)
                if not raw:
                    skipped += 1
                    continue
                # An ID-only item represents a known place with unknown facilities.
                # An unrelated object must never clear an existing set of 24 fields.
                if raw.keys() != {"contentid"} and FACILITY_KEYS.isdisjoint(raw):
                    raise ValueError("Unrecognized facility payload")
                facilities = normalized_values(raw)

                stage = "저장"
                save_details(spot, updates, facilities)
                updated += 1
                self.stdout.write(self.style.SUCCESS("  [성공] 저장 완료"))
            except Exception as exc:
                # Continue the batch. Provider messages and SQL may contain sensitive values.
                failed += 1
                self.stdout.write(self.style.ERROR(f"  [실패] {stage} ({type(exc).__name__})"))
            finally:
                if number < total:
                    time.sleep(3)

        self.stdout.write(f"  - 성공: {updated}개")
        self.stdout.write(f"  - 실패: {failed}개")
        self.stdout.write(f"  - 건너뜀 (데이터 없음): {skipped}개")
        self.stdout.write(f"  - 404 (API에 없음): {not_found}개")
        if failed and options["fail_on_error"]:
            raise CommandError(f"여행지 {failed}개 동기화 실패")
