import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';

const panel = readFileSync(new URL('../../src/lib/components/panels/ai/PredictPanel.svelte', import.meta.url), 'utf-8');
const chart = readFileSync(new URL('../../src/lib/components/panels/stock/StockChart.svelte', import.meta.url), 'utf-8');
const table = readFileSync(new URL('../../src/lib/components/panels/stock/StockTable.svelte', import.meta.url), 'utf-8');
const types = readFileSync(new URL('../../src/lib/types.ts', import.meta.url), 'utf-8');
const panelcss = readFileSync(new URL('../../src/lib/components/panels/ai/PredictPanel.css', import.meta.url), 'utf-8');
const predstore = readFileSync(new URL('../../src/lib/stores/predict.ts', import.meta.url), 'utf-8');
const recstore = readFileSync(new URL('../../src/lib/stores/recommend.ts', import.meta.url), 'utf-8');

test('predict panel drops the normalized fit score and the predicted OHLC columns', () => {
	assert.doesNotMatch(panel, /적합도|accuracy_pct/);
	assert.doesNotMatch(types, /accuracy_pct/);
	assert.doesNotMatch(panel, /\.(open|high|low)\b/);
	assert.doesNotMatch(panel, /<th>(시가|고가|저가)<\/th>/);
});

test('predict panel shows validation error against the zero-change baseline', () => {
	assert.match(panel, /검증 오차/);
	assert.match(panel, /0% 예측 대비 개선율/);
	assert.match(panel, /검증 표본 수/);
	assert.match(panel, /metrics\.mae_zero/);
	assert.match(panel, /metrics\.n_val/);
	assert.match(panel, /skillnote\(/);
	assert.match(panel, /\{#if skill\.worse\}\s*<span class="metric-sub metric-worse">기준선\(변화 없음 예측\)보다 나쁨<\/span>/);
});

test('chart overlay is a close line that starts at the prediction base close, not the forming bar', () => {
	assert.match(chart, /time: pred\.base_date, value: pred\.base_close/);
	assert.doesNotMatch(chart, /lastCandle\.close/);
});

test('predict panel surfaces model source and validation status clearly', () => {
	assert.match(types, /source\?:\s*'pooled'\s*\|\s*'per_symbol'/);
	assert.match(types, /validated\?:\s*boolean/);
	// 문구는 스토어의 순수 함수(badge·predmark)가 만들고 tests/stores에서 값으로 검증 — 여기서는 문구가 있는 곳과 화면 연결만 확인
	assert.match(predstore, /공용 검증 모델/);
	assert.match(predstore, /매매 미반영/);
	assert.match(panel, /predict-source/);
	assert.doesNotMatch(table, />예측 계산중</);
	assert.match(recstore, /참고용 · 점수 미반영/);
});

test('predict panel badge comes from the store helper and every tone it returns is styled', () => {
	// 매매 점수의 문 사유 — /api/predict 응답의 gate (''=열림, 그 밖의 문자열=닫힌 사유)
	assert.match(types, /gate\?:\s*string/);
	assert.match(panel, /badge\(\$prediction\)/);
	assert.match(panel, /class="predict-source \{sourceBadge\.tone\}"/);
	assert.match(panel, /\{sourceBadge\.text\}/);
	// 판정이 패널에 남아 스토어 함수와 따로 놀지 않음
	assert.doesNotMatch(panel, /validated === true/);
	for (const tone of ['verified', 'held', 'unverified']) {
		assert.match(panelcss, new RegExp(`\\.predict-source\\.${tone}\\b`), tone);
	}
	// 색 — 톤마다 글자색이 있고(빈 규칙 아님), held(매매에 안 쓰임)는 verified(초록)와 다른 색
	const colors = Object.fromEntries(['verified', 'held', 'unverified'].map((tone) => [tone, tonecolor(panelcss, tone)]));
	for (const [tone, color] of Object.entries(colors)) assert.ok(color, `${tone} 글자색 없음`);
	assert.notEqual(colors.held, colors.verified);
});

// 선택자 목록에 `.predict-source.<tone>`이 든 규칙의 글자색 (주석은 빼고 읽음, 없으면 null)
function tonecolor(css: string, tone: string): string | null {
	const plain = css.replace(/\/\*[\s\S]*?\*\//g, '');
	for (const rule of plain.matchAll(/([^{}]+)\{([^}]*)\}/g)) {
		if (!rule[1].split(',').map((s) => s.trim()).includes(`.predict-source.${tone}`)) continue;
		const color = rule[2].match(/(?:^|[;\s])color\s*:\s*([^;]+)/);
		if (color) return color[1].trim();
	}
	return null;
}

test('recommend list reads applied through one helper for the badge class, tooltip and modal tag', () => {
	// 목록 배지와 모달이 각각 같은 함수로 판정
	assert.equal(table.match(/\{@const m = predmark\(rec\)\}/g)?.length, 2);
	// 목록 배지 — 참고용이면 점선(pred-ref), 툴팁은 함수가 만든 문구
	assert.match(table, /class:pred-ref=\{!m\.live\}/);
	assert.match(table, /title=\{m\.tip\}/);
	// 모달 태그 — 반영일 때만 검증 색, 문구는 함수가 만든 것
	assert.match(table, /<span class="rec-modal-pred-tag" class:verified=\{m\.live\}>\{m\.tag\}<\/span>/);
	// 클래스·모달 태그(=== false)와 툴팁(참·거짓)이 서로 다른 조건을 쓰던 자리 — applied를 직접 읽지 않음
	assert.doesNotMatch(table, /\.applied\b/);
	// 0점일 때도 나오던 '점수 반영됨' 고정 문구 제거 (실제 Direction 점수는 predmark가 표시)
	assert.doesNotMatch(table, /점수 반영됨/);
	assert.doesNotMatch(recstore, /점수 반영됨/);
});
