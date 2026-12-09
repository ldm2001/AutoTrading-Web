import assert from 'node:assert/strict';
import { test } from 'node:test';
import { get } from 'svelte/store';
import * as store from '../../src/lib/stores/predict.ts';

function jsonr(body: unknown, status = 200) {
	return new Response(JSON.stringify(body), {
		status,
		headers: { 'Content-Type': 'application/json' }
	});
}

// 종목별 예측 응답 본문 (2단계 형식 — 예측 {date, close, change_pct}, 지표 {mae, mae_zero, skill, n_val})
function body(code: string, close: number) {
	return {
		code,
		name: code,
		predictions: [{ date: '2026-11-24', close, change_pct: 0 }],
		metrics: { mae: 3.2, mae_zero: 3.3, skill: 0.03, n_val: 26 },
		base_close: close,
		base_date: '2026-11-23',
		status: 'success'
	};
}

// 요청마다 응답 시점을 테스트가 정하는 가짜 fetch
function gated() {
	const gates = new Map<string, (resp: Response | Error) => void>();
	globalThis.fetch = (input) =>
		new Promise<Response>((resolve, reject) => {
			gates.set(String(input), (resp) => (resp instanceof Error ? reject(resp) : resolve(resp)));
		});
	return gates;
}

test('predq keeps only the latest request when an older response arrives late', async () => {
	const gates = gated();
	const first = store.predq('005930');
	const second = store.predq('000660');
	assert.deepEqual([...gates.keys()], ['/api/predict/005930', '/api/predict/000660']);

	gates.get('/api/predict/000660')!(jsonr(body('000660', 200_000)));
	await second;
	assert.equal(get(store.prediction)?.code, '000660');
	assert.equal(get(store.predictionLoading), false);

	gates.get('/api/predict/005930')!(jsonr(body('005930', 100_000)));
	await first;
	assert.equal(get(store.prediction)?.code, '000660');
	assert.equal(get(store.predictionLoading), false);
});

test('predq ignores an older response or failure while the latest is in flight', async () => {
	const gates = gated();
	const first = store.predq('005930');
	const second = store.predq('000660');

	gates.get('/api/predict/005930')!(jsonr(body('005930', 100_000)));
	await first;
	assert.equal(get(store.prediction), null);
	assert.equal(get(store.predictionLoading), true);

	const third = store.predq('035420');
	gates.get('/api/predict/000660')!(jsonr({ error: 'Rate limit exceeded: 6 per 1 minute' }, 429));
	await second;
	assert.equal(get(store.predictionLoading), true);

	gates.get('/api/predict/035420')!(jsonr(body('035420', 300_000)));
	await third;
	assert.equal(get(store.prediction)?.code, '035420');
	assert.equal(get(store.predictionLoading), false);
	assert.equal(get(store.predictionError), null);
});

test('predq reports failures separately from an empty panel', async () => {
	assert.ok(store.predictionError, 'predictionError 스토어 없음');
	const cases: [Response | Error, string][] = [
		[jsonr({ error: 'Rate limit exceeded: 6 per 1 minute' }, 429), '요청이 많습니다. 잠시 후 다시 시도하세요'],
		[
			jsonr({ detail: '학습 데이터 부족: 005930 (150일 < 200일)' }, 404),
			'예측 실패 (404): 학습 데이터 부족: 005930 (150일 < 200일)'
		],
		[new Response('Bad Gateway', { status: 502 }), '예측 실패 (502)'],
		[new TypeError('fetch failed'), '서버 연결 실패']
	];
	for (const [reply, message] of cases) {
		const gates = gated();
		const done = store.predq('005930');
		gates.get('/api/predict/005930')!(reply);
		await done;
		assert.equal(get(store.predictionError), message);
		assert.equal(get(store.prediction), null);
		assert.equal(get(store.predictionLoading), false);
	}

	const gates = gated();
	const done = store.predq('005930');
	assert.equal(get(store.predictionError), null);
	gates.get('/api/predict/005930')!(jsonr(body('005930', 100_000)));
	await done;
	assert.equal(get(store.prediction)?.code, '005930');
});

test('skillnote marks zero or negative improvement over the zero-change forecast as worse', () => {
	assert.equal(typeof store.skillnote, 'function', 'skillnote 없음');
	assert.deepEqual(store.skillnote(0.0117), { text: '+1.2%', worse: false });
	assert.deepEqual(store.skillnote(0), { text: '0.0%', worse: true });
	assert.deepEqual(store.skillnote(-1.1163), { text: '-111.6%', worse: true });
	assert.deepEqual(store.skillnote(null), { text: '-', worse: false });
	assert.deepEqual(store.skillnote(Number.NaN), { text: '-', worse: false });
});

// 배지가 읽는 응답 필드(source·validated·gate)를 덧붙인 본문 — 형식이 어긋난 값도 넣어 봄
function sample(extra: Record<string, unknown>) {
	return { ...body('005930', 100_000), ...extra } as Parameters<typeof store.badge>[0];
}

test('badge sets apart a validated pooled model whose trade gate is closed and shows the closing reason', () => {
	assert.equal(typeof store.badge, 'function', 'badge 없음');
	const open = { text: '공용 검증 모델', tone: 'verified' };
	const fresh = { text: '공용 모델 · 미검증 (매매 미반영)', tone: 'unverified' };
	const local = { text: '종목별 즉석 학습 · 참고용 (매매 미반영)', tone: 'unverified' };

	// 문 열림('') — 검증 모델 표시 그대로
	assert.deepEqual(store.badge(sample({ source: 'pooled', validated: true, gate: '' })), open);
	// 문 닫힘 — 플래그뿐 아니라 어떤 사유든 '매매 미반영'과 그 사유를 같이 표시
	for (const why of ['예측 연동 꺼짐', '공용 모델 사양 불일치', '공용 모델 확인 실패']) {
		assert.deepEqual(store.badge(sample({ source: 'pooled', validated: true, gate: why })), {
			text: `공용 검증 모델 (매매 미반영 · ${why})`,
			tone: 'held'
		});
	}
	// gate가 없거나(옛 응답) 문자열이 아니면 닫힘으로 단정하지 않음
	assert.deepEqual(store.badge(sample({ source: 'pooled', validated: true })), open);
	assert.deepEqual(store.badge(sample({ source: 'pooled', validated: true, gate: null })), open);
	assert.deepEqual(store.badge(sample({ source: 'pooled', validated: true, gate: false })), open);
	// 문자열이 아닌 참 값(true·1·객체)도 닫힘으로 단정하지 않음 — 빈 문자열 검사만으로 바꾸면 여기서 걸림
	for (const gate of [true, 1, {}]) {
		assert.deepEqual(store.badge(sample({ source: 'pooled', validated: true, gate })), open, `gate=${JSON.stringify(gate)}`);
	}
	// 미검증·즉석 학습은 문 사유와 무관하게 기존 문구 (validated는 정확히 true일 때만 검증)
	assert.deepEqual(store.badge(sample({ source: 'pooled', validated: false, gate: '검증 전 예측' })), fresh);
	assert.deepEqual(store.badge(sample({ source: 'pooled', validated: 'true', gate: '' })), fresh);
	assert.deepEqual(store.badge(sample({ source: 'pooled', gate: '' })), fresh);
	assert.deepEqual(store.badge(sample({ source: 'per_symbol', validated: false, gate: '예측 연동 꺼짐' })), local);
	assert.deepEqual(store.badge(sample({ source: 'per_symbol', validated: true, gate: '' })), local);
	assert.deepEqual(store.badge(sample({})), local);
	// 예측이 없으면 배지도 없음
	assert.equal(store.badge(null), null);
	assert.equal(store.badge(undefined), null);
});
