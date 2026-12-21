// POST /ai/image/ accepts a single still image up to 900 px and 512 KiB.
export const MAX_EDGE = 900
export const MAX_UPLOAD_BYTES = 512 * 1024
const QUALITY = 0.7

export function scaledSize(width, height) {
  if (![width, height].every((n) => Number.isFinite(n) && n > 0)) {
    throw new Error('이미지가 준비되지 않았습니다. 잠시 후 다시 시도해 주세요.')
  }
  const ratio = Math.min(1, MAX_EDGE / Math.max(width, height))
  return {
    width: Math.max(1, Math.round(width * ratio)),
    height: Math.max(1, Math.round(height * ratio)),
  }
}

function encode(canvas, mime, quality) {
  return new Promise((resolve) => {
    canvas.toBlob(resolve, mime, quality)
  })
}

export async function encodeForUpload(canvas) {
  // Some browsers silently return PNG for an unsupported WebP encoding request.
  let blob = await encode(canvas, 'image/webp', QUALITY)
  if (blob?.type !== 'image/webp' || !blob.size || blob.size > MAX_UPLOAD_BYTES) {
    const quality = blob?.type === 'image/webp' && blob.size > MAX_UPLOAD_BYTES ? 0.55 : QUALITY
    blob = await encode(canvas, 'image/jpeg', quality)
    if (blob?.type !== 'image/jpeg' || !blob.size) {
      throw new Error('사진을 변환하지 못했습니다. 다른 사진으로 시도해 주세요.')
    }
  }
  if (blob.size > MAX_UPLOAD_BYTES) {
    throw new Error('압축 후에도 사진이 512 KiB를 넘습니다. 다른 사진을 선택해 주세요.')
  }
  const name = blob.type === 'image/webp' ? 'capture.webp' : 'capture.jpg'
  return new File([blob], name, { type: blob.type })
}

export function prepareFrame(source, width, height) {
  const size = scaledSize(width, height)
  const canvas = document.createElement('canvas')
  canvas.width = size.width
  canvas.height = size.height
  const ctx = canvas.getContext('2d')
  if (!ctx) throw new Error('이미지를 처리할 수 없는 브라우저입니다.')
  // The AI receives a still frame on a predictable background for transparent input.
  ctx.fillStyle = '#fff'
  ctx.fillRect(0, 0, size.width, size.height)
  ctx.drawImage(source, 0, 0, size.width, size.height)
  return encodeForUpload(canvas)
}

export async function preparePhoto(file) {
  const image = new Image()
  const url = URL.createObjectURL(file)
  try {
    // Draw directly at the target size once loaded, without a separate full-size decode step.
    await new Promise((resolve, reject) => {
      image.onload = resolve
      image.onerror = () =>
        reject(new Error('사진을 읽지 못했습니다. 올바른 이미지 파일을 선택해 주세요.'))
      image.src = url
    })
    return prepareFrame(image, image.naturalWidth, image.naturalHeight)
  } finally {
    URL.revokeObjectURL(url)
  }
}
