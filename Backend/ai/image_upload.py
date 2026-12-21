"""AI 카메라가 보낸 사진의 용량, 실제 형식, 해상도를 확인한다."""
from io import BytesIO

from PIL import Image, UnidentifiedImageError


MAX_IMAGE_BYTES = 512 * 1024
MAX_IMAGE_DIMENSION = 900
MIME_TYPES = {"JPEG": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp"}
TOO_LARGE = "파일 크기를 512 KiB 이하로 줄여 주세요."
TOO_WIDE = "사진의 긴 변을 900픽셀 이하로 줄여 주세요."
UNSUPPORTED = "움직이지 않는 JPEG, PNG 또는 WebP 사진을 선택해 주세요."
CORRUPT = "사진을 읽을 수 없습니다. 다른 사진을 선택해 주세요."


class ImageUploadError(Exception):
    def __init__(self, status_code, message):
        self.status_code = status_code
        super().__init__(message)


def validated_image(upload):
    """이미 압축된 파일은 재인코딩하지 않고 원래 바이트와 검증된 MIME을 반환한다."""
    if not upload or not upload.size:
        raise ImageUploadError(400, "분석할 사진을 선택해 주세요.")
    if upload.size > MAX_IMAGE_BYTES:
        raise ImageUploadError(413, TOO_LARGE)

    data = upload.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        raise ImageUploadError(413, TOO_LARGE)

    try:
        # 파일 이름과 요청의 Content-Type을 신뢰하지 않는다.
        with Image.open(BytesIO(data), formats=tuple(MIME_TYPES)) as image:
            if max(image.size) > MAX_IMAGE_DIMENSION:
                raise ImageUploadError(413, TOO_WIDE)
            if image.format not in MIME_TYPES or getattr(image, "is_animated", False):
                raise ImageUploadError(415, UNSUPPORTED)
            mime = MIME_TYPES[image.format]
            if image.format == "PNG":
                # PNG 체크섬 검증 후에는 픽셀 디코딩을 위해 다시 열어야 한다.
                image.verify()
                with Image.open(BytesIO(data), formats=("PNG",)) as png:
                    png.load()
            else:
                image.load()
    except Image.DecompressionBombError as exc:
        raise ImageUploadError(413, TOO_WIDE) from exc
    except UnidentifiedImageError as exc:
        if data.startswith((b"\xff\xd8", b"\x89PNG")) or data[8:12] == b"WEBP":
            raise ImageUploadError(400, CORRUPT) from exc
        raise ImageUploadError(415, UNSUPPORTED) from exc
    except (OSError, SyntaxError, ValueError, EOFError) as exc:
        raise ImageUploadError(400, CORRUPT) from exc

    return data, mime
