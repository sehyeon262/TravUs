const messages = new Map([
  ['AI_RATE_LIMITED', '요청이 몰렸어요. 잠시 후 다시 시도해 주세요.'],
  ['AI_QUOTA_EXCEEDED', 'AI 사용 한도에 도달했어요. 관리자에게 알려 주세요.'],
  ['AI_TIMEOUT', '응답 시간이 초과됐어요. 잠시 후 다시 시도해 주세요.'],
  ['AI_UNAVAILABLE', '지금은 AI 서비스를 이용하기 어려워요. 잠시 후 다시 시도해 주세요.'],
  ['AI_INVALID_RESPONSE', 'AI 답변을 읽을 수 없어요. 다시 시도해 주세요.'],
  ['AI_INTERNAL_ERROR', '서버에서 AI 요청을 처리하지 못했어요.'],
  ['AI_INVALID_INPUT', '입력한 내용이나 파일을 확인해 주세요.'],
])

class InvalidAiResponse extends Error {}

// 성공 상태로 도착해도 빈 텍스트를 읽거나 다음 질문으로 전송하지 않는다.
export function requireAiText(value) {
  if (typeof value !== 'string' || !value.trim()) throw new InvalidAiResponse()
  return value.trim()
}

export function aiErrorMessage(error) {
  if (error instanceof InvalidAiResponse) return messages.get('AI_INVALID_RESPONSE')
  if (error?.code === 'ECONNABORTED' || error?.code === 'ETIMEDOUT') {
    return messages.get('AI_TIMEOUT')
  }
  if (error?.code === 'ERR_NETWORK') return '인터넷 연결을 확인하고 다시 시도해 주세요.'

  // 파일 검증 단계에서는 오류 코드 없이 HTTP 상태만 올 수 있다.
  const { status, data } = error?.response ?? {}
  if (status === 413) return '파일이 너무 커요. 더 작은 파일을 선택해 주세요.'
  if (status === 415) return '지원하지 않는 파일 형식이에요. 다른 파일을 선택해 주세요.'
  if (messages.has(data?.code)) return messages.get(data.code)
  if (status === 400) return messages.get('AI_INVALID_INPUT')
  return 'AI 요청을 완료하지 못했어요. 잠시 후 다시 시도해 주세요.'
}
