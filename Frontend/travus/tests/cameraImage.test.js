import { test } from 'node:test'
import assert from 'node:assert/strict'
import { encodeForUpload, MAX_UPLOAD_BYTES, scaledSize } from '../src/utils/cameraImage.js'

function canvasFor(...outputs) {
  const requests = []
  return {
    requests,
    toBlob(done, type, quality) {
      requests.push([type, quality])
      done(outputs.shift())
    },
  }
}

const jpeg = () => new Blob(['test'], { type: 'image/jpeg' })

test('가로·세로 비율을 유지하고 작은 사진을 확대하지 않는다', () => {
  assert.deepEqual(scaledSize(6000, 4000), { width: 900, height: 600 })
  assert.deepEqual(scaledSize(2000, 3000), { width: 600, height: 900 })
  assert.deepEqual(scaledSize(600, 300), { width: 600, height: 300 })
  assert.deepEqual(scaledSize(1, 3000), { width: 1, height: 900 })
})

test('준비되지 않은 카메라의 0 크기 프레임은 전송하지 않는다', () => {
  for (const n of [0, -1, Infinity, NaN, undefined]) {
    assert.throws(() => scaledSize(900, n), /준비/)
  }
})

test('512 KiB 이내 WebP는 한 번만 인코딩하고 확장자와 MIME을 맞춘다', async () => {
  const canvas = canvasFor(new Blob([new Uint8Array(MAX_UPLOAD_BYTES)], { type: 'image/webp' }))
  const file = await encodeForUpload(canvas)
  assert.equal(file.size, 512 * 1024)
  assert.equal(file.name, 'capture.webp')
  assert.equal(file.type, 'image/webp')
  assert.deepEqual(canvas.requests, [['image/webp', 0.7]])
})

test('WebP가 null, 빈 파일 또는 PNG로 반환되면 JPEG로 전환한다', async () => {
  for (const unsupported of [null, new Blob([], { type: 'image/webp' }), new Blob(['png'], { type: 'image/png' })]) {
    const canvas = canvasFor(unsupported, jpeg())
    const file = await encodeForUpload(canvas)
    assert.equal(file.name, 'capture.jpg')
    assert.equal(file.type, 'image/jpeg')
    assert.deepEqual(canvas.requests[1], ['image/jpeg', 0.7])
  }
})

test('과대 WebP는 한 번만 더 압축하고 결과가 여전히 크면 중단한다', async () => {
  const data = new Uint8Array(MAX_UPLOAD_BYTES + 1)
  const big = new Blob([data], { type: 'image/webp' })
  const canvas = canvasFor(big, jpeg())
  assert.equal((await encodeForUpload(canvas)).type, 'image/jpeg')
  assert.deepEqual(canvas.requests[1], ['image/jpeg', 0.55])
  await assert.rejects(encodeForUpload(canvasFor(big, new Blob([data], { type: 'image/jpeg' }))), /512/)
})

test('두 변환 모두 실패하면 화면에 표시할 오류를 반환한다', async () => {
  await assert.rejects(encodeForUpload(canvasFor(null, null)), /변환/)
})
