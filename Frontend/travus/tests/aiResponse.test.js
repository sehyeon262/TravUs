import assert from 'node:assert/strict'
import { test } from 'node:test'
import { aiErrorMessage, requireAiText } from '../src/utils/aiResponse.js'

function failure(status, code) {
  return {
    message: 'RAW_AXIOS',
    response: { status, data: { code, error: 'RAW_ERROR', detail: 'RAW_DETAIL' } },
  }
}

test('429 요청 제한과 사용 한도 소진을 구분해 안내한다', () => {
  const busy = aiErrorMessage(failure(429, 'AI_RATE_LIMITED'))
  const exhausted = aiErrorMessage(failure(429, 'AI_QUOTA_EXCEEDED'))
  assert.match(busy, /잠시 후/)
  assert.match(exhausted, /한도/)
  assert.doesNotMatch(exhausted, /다시 시도/)
})

test('오류 코드로 안내를 선택하고 외부 오류 원문은 노출하지 않는다', () => {
  for (const [status, code, expected] of [
    [504, 'AI_TIMEOUT', /시간/],
    [503, 'AI_UNAVAILABLE', /서비스/],
    [502, 'AI_INVALID_RESPONSE', /답변/],
    [500, 'AI_INTERNAL_ERROR', /서버/],
    [400, 'AI_INVALID_INPUT', /입력/],
    [400, undefined, /입력/],
    [413, 'AI_INVALID_INPUT', /작은 파일/],
    [415, undefined, /파일 형식/],
    [500, 'RAW_UNKNOWN', /요청/],
    [500, 'constructor', /요청/],
  ]) {
    const message = aiErrorMessage(failure(status, code))
    assert.match(message, expected)
    assert.doesNotMatch(message, /RAW_/)
  }
})

test('서버 응답이 없는 브라우저 시간 초과와 네트워크 오류를 구분한다', () => {
  for (const code of ['ECONNABORTED', 'ETIMEDOUT']) {
    assert.equal(aiErrorMessage({ code }), aiErrorMessage(failure(504, 'AI_TIMEOUT')))
  }
  assert.match(aiErrorMessage({ code: 'ERR_NETWORK' }), /연결/)
  assert.doesNotMatch(aiErrorMessage(new Error('RAW_AXIOS')), /RAW_/)
})

test('성공 응답의 앞뒤 공백만 제거하고 본문의 줄바꿈은 유지한다', () => {
  assert.equal(requireAiText('  경복궁\n서울  '), '경복궁\n서울')
})

test('빈 값이나 문자열이 아닌 결과를 읽거나 전송하기 전에 중단한다', () => {
  const invalid = aiErrorMessage(failure(502, 'AI_INVALID_RESPONSE'))
  for (const value of [undefined, null, '', '  \n', 42, false, ['질문'], { text: '질문' }]) {
    assert.throws(() => requireAiText(value), (error) => aiErrorMessage(error) === invalid)
  }
})
