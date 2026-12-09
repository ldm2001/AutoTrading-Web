import { writable } from 'svelte/store';
import type { PredictionResult } from '$lib/types';

// 5일 예측 결과 스토어
export const prediction = writable<PredictionResult | null>(null);
// 예측 로딩 상태
export const predictionLoading = writable(false);
// 예측 실패 문구 (429 포함) — 빈 화면과 구분
export const predictionError = writable<string | null>(null);

// 요청 순번 — 가장 최근 요청의 응답만 스토어에 반영
let seq = 0;

// 0% 예측 대비 개선율 표시 — skill(1 − mae/mae_zero)을 %로, 0 이하면 worse (기준선보다 나쁨), 없거나 유한하지 않으면 '-'
export function skillnote(skill: number | null | undefined): { text: string; worse: boolean } {
	if (typeof skill !== 'number' || !Number.isFinite(skill)) return { text: '-', worse: false };
	const pct = skill * 100;
	return { text: `${pct > 0 ? '+' : ''}${pct.toFixed(1)}%`, worse: skill <= 0 };
}

// 모델 출처·검증 배지 — 미검증·즉석 학습 결과를 실전 검증 모델과 구분
// 검증 모델이라도 매매 점수의 문(gate)이 닫혀 있으면 닫힌 사유와 함께 '매매 미반영' (플래그 꺼짐·사양 불일치·공용 모델 없음 등)
// tone = 배지 색: verified(검증 + 문 열림 또는 모름) · held(검증됐지만 문 닫힘) · unverified(미검증·즉석 학습)
// gate가 없거나 문자열이 아니면(옛 서버 응답·형식 어긋남) 닫힘으로 단정하지 않고 기존 표시 유지 — 배지는 모델 설명일 뿐 매매 반영은 서버 문(predgate)이 정함
// (predmark는 '점수 반영'을 직접 말하는 표시라 모르면 참고용으로 닫음 — 두 함수의 방향이 다른 건 의도)
export function badge(
	p: Pick<PredictionResult, 'source' | 'validated' | 'gate'> | null | undefined
): { text: string; tone: 'verified' | 'held' | 'unverified' } | null {
	if (!p) return null;
	if (p.source === 'pooled' && p.validated === true) {
		if (typeof p.gate === 'string' && p.gate !== '') {
			return { text: `공용 검증 모델 (매매 미반영 · ${p.gate})`, tone: 'held' };
		}
		return { text: '공용 검증 모델', tone: 'verified' };
	}
	if (p.source === 'pooled') {
		return { text: '공용 모델 · 미검증 (매매 미반영)', tone: 'unverified' };
	}
	return { text: '종목별 즉석 학습 · 참고용 (매매 미반영)', tone: 'unverified' };
}

// 실패 응답 문구 — 서버 detail이 있으면 덧붙임
async function reason(resp: Response): Promise<string> {
	if (resp.status === 429) return '요청이 많습니다. 잠시 후 다시 시도하세요';
	let detail = '';
	try {
		const body = await resp.json();
		if (typeof body?.detail === 'string') detail = body.detail;
	} catch {
		// JSON이 아닌 응답 (프록시 오류 페이지 등)
	}
	return detail ? `예측 실패 (${resp.status}): ${detail}` : `예측 실패 (${resp.status})`;
}

// 종목 Transformer 예측 조회 (그 사이 다른 종목을 골랐으면 늦게 온 응답은 버림)
export async function predq(code: string): Promise<void> {
	const my = ++seq;
	predictionLoading.set(true);
	predictionError.set(null);
	prediction.set(null);
	try {
		const resp = await fetch(`/api/predict/${code}`);
		if (resp.ok) {
			const result: PredictionResult = await resp.json();
			if (my === seq) prediction.set(result);
		} else {
			const message = await reason(resp);
			if (my === seq) predictionError.set(message);
		}
	} catch {
		if (my === seq) predictionError.set('서버 연결 실패');
	} finally {
		if (my === seq) predictionLoading.set(false);
	}
}
