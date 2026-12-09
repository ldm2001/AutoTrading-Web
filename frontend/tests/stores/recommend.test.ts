import assert from 'node:assert/strict';
import { test } from 'node:test';
import * as store from '../../src/lib/stores/recommend.ts';

type Rec = Parameters<typeof store.predmark>[0];

// 참고용 표시 — 목록 배지 툴팁과 모달 태그 문구
const REF = { live: false, tip: '참고용 예측 (매매 점수 미반영)', tag: '참고용 · 점수 미반영' };

// Direction 팩터 한 줄 (이름·형식은 서버 strategy의 팩터 목록 그대로)
function direction(score: unknown, reason: string) {
	return { name: 'Direction', score, max: 10, reason };
}

// 추천 예측 요약 — applied를 안 주면 필드 자체가 없음
function summary(applied?: unknown) {
	return {
		current_price: 105_000,
		predicted_5d: 104_000,
		change_pct: 4,
		trend: '상승',
		base_close: 100_000,
		base_date: '2026-11-20',
		source: 'pooled',
		validated: true,
		...(applied === undefined ? {} : { applied })
	};
}

// 추천 항목에서 배지가 읽는 부분 — 예측 요약과 팩터 목록 (서버 strategy._FACTORS 순서: 앞 팩터 4개 · 주어진 줄 · 뒤 팩터 4개)
// 앞뒤 팩터 점수를 0이 아닌 값으로 둬서, Direction이 아닌 줄을 집으면 결과가 달라짐
function item(factors: unknown[], applied?: unknown): Rec {
	return {
		prediction: summary(applied),
		factors: [
			{ name: 'RSI', score: 7, max: 15, reason: 'RSI 과매도' },
			{ name: 'MACD', score: 6, max: 15, reason: 'MACD 골든크로스' },
			{ name: 'Bollinger', score: 4, max: 10, reason: '하단 밴드 근접' },
			{ name: 'Volatility', score: 3, max: 12, reason: '변동성 보통' },
			...factors,
			{ name: 'FVG', score: 8, max: 8, reason: 'FVG 지지' },
			{ name: 'OrderBlock', score: 2, max: 7, reason: 'OB 근접' },
			{ name: 'FVG 15m', score: 9, max: 15, reason: '15분 FVG' },
			{ name: 'Structure', score: 1, max: 8, reason: '상승 구조' }
		]
	} as Rec;
}

test('predmark is live only when the server marks the prediction applied and the verdict has a Direction factor', () => {
	assert.equal(typeof store.predmark, 'function', 'predmark 없음');
	const up = direction(10, '방향 필터: 상승 +4.0% (5일)');
	assert.deepEqual(store.predmark(item([up], true)), {
		live: true,
		tip: '검증 모델 예측 · Direction +10점 (방향 필터: 상승 +4.0% (5일))',
		tag: '공용 검증 모델 · Direction +10점'
	});
	// 서버가 반영 아님이라고 했거나(false) 말하지 않았으면(필드 없음·불리언 아님) 참고용 — Direction 줄이 있어도
	for (const applied of [false, undefined, null, 'true', 1]) {
		assert.deepEqual(store.predmark(item([up], applied)), REF, `applied=${String(applied)}`);
	}
	// 반영이라고 했어도 평가에 Direction이 없으면(평가 실패 = 팩터 빈 목록, 옛 응답 = 목록 없음) 참고용
	assert.deepEqual(store.predmark(item([], true)), REF);
	assert.deepEqual(store.predmark({ prediction: summary(true), factors: [] } as unknown as Rec), REF);
	assert.deepEqual(store.predmark({ prediction: summary(true) } as unknown as Rec), REF);
	// 점수가 숫자가 아니면 반영으로 보지 않음
	assert.deepEqual(store.predmark(item([direction(null, '')], true)), REF);
	assert.deepEqual(store.predmark(item([direction(Number.NaN, '')], true)), REF);
	// 예측이 없는 항목
	assert.deepEqual(store.predmark({ prediction: null, factors: [up] } as unknown as Rec), REF);
	assert.deepEqual(store.predmark({ factors: [up] } as unknown as Rec), REF);
});

test('predmark shows the actual Direction score instead of claiming the score was applied', () => {
	assert.equal(typeof store.predmark, 'function', 'predmark 없음');
	// 문은 열렸지만 답이 중립(0점) — '반영됨'이라고 하지 않고 0점과 근거를 그대로
	const flat = store.predmark(item([direction(0, '방향 필터: 중립 ±0.3%')], true));
	assert.deepEqual(flat, {
		live: true,
		tip: '검증 모델 예측 · Direction 0점 (방향 필터: 중립 ±0.3%)',
		tag: '공용 검증 모델 · Direction 0점'
	});
	assert.doesNotMatch(flat.tip + flat.tag, /반영됨/);
	// 감점·약한 점수도 부호 그대로
	assert.equal(
		store.predmark(item([direction(-10, '방향 필터: 하락 -4.0% (5일)')], true)).tag,
		'공용 검증 모델 · Direction -10점'
	);
	assert.equal(
		store.predmark(item([direction(5, '방향 필터: 약상승 +1.5%')], true)).tip,
		'검증 모델 예측 · Direction +5점 (방향 필터: 약상승 +1.5%)'
	);
	// 근거 문구가 없으면 괄호 없이
	assert.equal(store.predmark(item([direction(10, '')], true)).tip, '검증 모델 예측 · Direction +10점');
});
