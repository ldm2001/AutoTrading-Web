import { get, writable } from 'svelte/store';
import type { RecommendResponse, RecommendStock } from '$lib/types';

// 추천 종목 목록 스토어
export const recommendations = writable<RecommendStock[]>([]);
// 추천 최초 로딩 상태
export const recommendLoading = writable(false);
// 추천 백그라운드 보강 상태
export const recommendRefreshing = writable(false);

// 보강 재폴링 타이머
let _enhanceTimer: ReturnType<typeof setTimeout> | null = null;

// 추천 예측 배지 표시 — 목록 배지 클래스(live)·툴팁(tip)·모달 태그(tag)가 같은 판정을 쓰도록 한 곳에서 계산
// live = 서버가 매매 점수 반영이라고 했고(applied가 정확히 true) 평가에 Direction 팩터가 실제로 있음 — 하나라도 아니면 참고용
// 반영일 때는 '반영됨'이라고만 하지 않고 실제 Direction 점수와 근거를 그대로 보여 줌 (문은 열렸지만 답이 중립이면 0점)
export function predmark(rec: Pick<RecommendStock, 'prediction' | 'factors'>): {
	live: boolean;
	tip: string;
	tag: string;
} {
	const row = rec.prediction?.applied === true ? rec.factors?.find((f) => f.name === 'Direction') : undefined;
	// 점수가 유한한 숫자가 아니면(null·NaN 등 형식이 어긋난 응답) 반영으로 보지 않음
	if (!row || !Number.isFinite(row.score)) {
		return { live: false, tip: '참고용 예측 (매매 점수 미반영)', tag: '참고용 · 점수 미반영' };
	}
	const pts = `Direction ${row.score > 0 ? '+' : ''}${row.score.toFixed(0)}점`;
	return {
		live: true,
		tip: `검증 모델 예측 · ${pts}${row.reason ? ` (${row.reason})` : ''}`,
		tag: `공용 검증 모델 · ${pts}`
	};
}

// 추천 응답을 스토어에 반영
function recset(payload: RecommendResponse) {
	recommendations.set(payload.items);
	recommendLoading.set(payload.loading);
	recommendRefreshing.set(payload.refreshing);
}

// 추천 종목 조회 (보강 진행 중이면 5초 후 재폴링)
export async function recq(options?: { silent?: boolean }) {
	if (!options?.silent) {
		recommendLoading.set(true);
		recommendRefreshing.set(false);
	}
	if (_enhanceTimer) {
		clearTimeout(_enhanceTimer);
		_enhanceTimer = null;
	}
	try {
		const resp = await fetch('/api/stocks/recommend');
		if (resp.ok) {
			const data = await resp.json();
			const payload: RecommendResponse = Array.isArray(data)
				? { items: data as RecommendStock[], loading: false, refreshing: false }
				: data;
			recset(payload);
			if (payload.loading || payload.refreshing) {
				_enhanceTimer = setTimeout(async () => {
					await recq({ silent: true });
				}, 5_000);
			}
		}
	} catch {
		// ignore
	} finally {
		if (!options?.silent && !get(recommendLoading)) recommendLoading.set(false);
	}
}
