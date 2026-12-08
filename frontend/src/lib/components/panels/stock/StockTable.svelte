<script lang="ts">
	// 종목 테이블 — 검색·가상 스크롤·AI 추천 목록
	import {
		allStocks,
		selectedStock,
		hintq,
		type SearchSuggestion
	} from '$lib/stores/stocks';
	import {
		recommendations,
		recommendLoading,
		recommendRefreshing,
		recq
	} from '$lib/stores/recommend';
	import { tradingStatus, watchCodes } from '$lib/stores/trading';
	import type { RecommendStock } from '$lib/types';
	import Modal from '$lib/components/ui/Modal.svelte';
	import './StockTable.css';

	let searchInput = $state('');
	let searchError = $state('');
	let suggestions = $state<SearchSuggestion[]>([]);
	let showSuggestions = $state(false);
	let debounceTimer: ReturnType<typeof setTimeout>;
	let recModal = $state<RecommendStock | null>(null);
	// 워치리스트 코드 집합 (AUTO 배지용)
	const autoSet = $derived.by(() => new Set($watchCodes));

	// 검색어로 필터링된 종목 목록
	const filteredStocks = $derived.by(() => {
		const q = searchInput.trim().toLowerCase();
		if (!q) return $allStocks;
		return $allStocks.filter(
			(s) => s.name.toLowerCase().includes(q) || s.code.includes(q)
		);
	});

	// 가상 스크롤
	const ITEM_HEIGHT = 33;
	const OVERSCAN = 5;
	let scrollContainer: HTMLDivElement;
	let scrollTop = $state(0);
	let containerHeight = $state(400);

	// 화면에 보이는 가상 범위 계산
	const virtualStart = $derived(Math.max(0, Math.floor(scrollTop / ITEM_HEIGHT) - OVERSCAN));
	const virtualEnd = $derived(Math.min(filteredStocks.length, Math.ceil((scrollTop + containerHeight) / ITEM_HEIGHT) + OVERSCAN));
	const virtualItems = $derived(filteredStocks.slice(virtualStart, virtualEnd));
	const totalHeight = $derived(filteredStocks.length * ITEM_HEIGHT);
	const offsetY = $derived(virtualStart * ITEM_HEIGHT);

	// 스크롤 위치/높이 추적
	function scroll(e: Event) {
		const el = e.target as HTMLDivElement;
		scrollTop = el.scrollTop;
		containerHeight = el.clientHeight;
	}

	// 검색 입력 디바운스 → 자동완성
	function input() {
		searchError = '';
		clearTimeout(debounceTimer);
		const q = searchInput.trim();
		if (q.length < 1) {
			suggestions = [];
			showSuggestions = false;
			return;
		}
		debounceTimer = setTimeout(async () => {
			suggestions = await hintq(q);
			showSuggestions = suggestions.length > 0;
		}, 300);
	}

	// 자동완성 항목 선택
	function pick(item: SearchSuggestion) {
		showSuggestions = false;
		searchInput = '';
		selectedStock.set(item.code);
	}

	// 검색 제출 → 첫 결과 선택
	function query(e: SubmitEvent) {
		e.preventDefault();
		const q = searchInput.trim().toLowerCase();
		if (!q) return;
		showSuggestions = false;
		const filtered = $allStocks.filter(
			(s) => s.name.toLowerCase().includes(q) || s.code.includes(q)
		);
		if (filtered.length > 0) {
			selectedStock.set(filtered[0].code);
			searchInput = '';
		} else {
			searchError = '종목을 찾을 수 없습니다';
		}
	}

	// 자동완성 닫기 (블러 지연)
	function blur() {
		setTimeout(() => (showSuggestions = false), 200);
	}

	// 종목 선택
	function select(code: string) {
		selectedStock.set(code);
	}

	// 추천 상세 모달 열기
	function modal(rec: RecommendStock) {
		selectedStock.set(rec.code);
		recModal = rec;
	}

	// 시그널 한글 라벨
	function sig(signal: string): string {
		if (signal === 'buy') return '매수';
		if (signal === 'sell') return '매도';
		return '관망';
	}

	// 추천 종합 설명 문장 생성
	function note(rec: RecommendStock): string {
		const s = rec.signal;
		const score = rec.score.toFixed(0);
		const factors = rec.factors ?? [];

		// 긍정/부정 팩터 정렬
		const positives = factors.filter(f => f.score > 0).sort((a, b) => b.score - a.score);
		const negatives = factors.filter(f => f.score < 0).sort((a, b) => a.score - b.score);
		const topPos = positives.slice(0, 2).map(f => f.reason);
		const topNeg = negatives.slice(0, 1).map(f => f.reason);

		let detail = '';
		if (topPos.length > 0) detail += topPos.join(', ');
		if (topNeg.length > 0) detail += (detail ? '. 다만, ' : '') + topNeg.join(', ');

		if (s === 'buy')
			return `종합 스코어 ${score}점으로 매수 구간입니다. ${detail}.`;
		if (s === 'sell')
			return `종합 스코어 ${score}점으로 매도 구간입니다. ${detail}.`;
		return `종합 스코어 ${score}점으로 관망 구간입니다.${detail ? ' ' + detail + '.' : ''}`;
	}

	// 원화 콤마 포맷
	function won(n: number): string {
		return n.toLocaleString('ko-KR');
	}
</script>

<div class="watchlist-wrap">
	<!-- 상단: 전체 종목 -->
	<div class="watchlist-section my-stocks">
		<div class="watchlist-header">
			<span class="watchlist-title">종목 <span class="watchlist-count">{$allStocks.length}</span></span>
		</div>

		<div class="watchlist-search">
			<form onsubmit={query} class="search-form">
				<input
					bind:value={searchInput}
					oninput={input}
					onfocus={input}
					onblur={blur}
					type="text"
					placeholder="종목명/코드 검색..."
					class="search-input"
				/>
				{#if searchInput}
					<button type="button" class="search-clear" onclick={() => { searchInput = ''; suggestions = []; showSuggestions = false; }}>
						&times;
					</button>
				{/if}
			</form>

			{#if showSuggestions}
				<div class="suggestions">
					{#each suggestions as item (item.code)}
						<button
							type="button"
							class="suggestion-item"
							onclick={() => pick(item)}
						>
							<span class="suggestion-name">{item.name}</span>
							<span class="suggestion-code">{item.code}</span>
						</button>
					{/each}
				</div>
			{/if}

			{#if searchError}
				<span class="search-error">{searchError}</span>
			{/if}
		</div>

		<div class="stock-list" bind:this={scrollContainer} onscroll={scroll}>
			<div style="height:{totalHeight}px;position:relative">
				<div style="transform:translateY({offsetY}px)">
					{#each virtualItems as stock (stock.code)}
						<button
							class="stock-item"
							class:selected={$selectedStock === stock.code}
							onclick={() => select(stock.code)}
							style="height:{ITEM_HEIGHT}px"
						>
							<div class="stock-main">
								<span class="stock-name">{stock.name}</span>
								{#if autoSet.has(stock.code)}
									<span class="stock-auto" class:live={$tradingStatus.is_running} class:off={!$tradingStatus.is_running}>AUTO</span>
								{/if}
							</div>
							<span class="stock-market-tag">{stock.market}</span>
						</button>
					{/each}
				</div>
			</div>

			{#if filteredStocks.length === 0}
				<div class="watchlist-empty">
					{searchInput ? '검색 결과가 없습니다' : '종목을 불러오는 중'}
				</div>
			{/if}
		</div>
	</div>

	<!-- 구분선 -->
	<div class="section-divider"></div>

	<!-- 하단: AI 추천 -->
	<div class="watchlist-section ai-picks">
		<div class="watchlist-header ai-header">
			<div class="ai-title-wrap">
					<span class="watchlist-title ai-title">AI 추천</span>
					{#if $recommendRefreshing}
						<span class="recommend-stage-badge pending">상세 분석중</span>
					{/if}
				</div>
			<button class="refresh-btn" onclick={() => recq()} disabled={$recommendLoading}>
				{$recommendLoading ? '분석중' : '새로고침'}
			</button>
		</div>

		<div class="stock-list">
			{#if $recommendLoading}
				<div class="recommend-loading">
					<div class="recommend-spinner"></div>
					<span>전략 분석 중</span>
				</div>
			{:else if $recommendations.length === 0}
				<div class="watchlist-empty">추천 종목을 불러오려면<br/>새로고침을 눌러주세요</div>
			{:else}
				{#each $recommendations as rec (rec.code)}
					<button
						class="stock-item recommend-item"
						class:selected={$selectedStock === rec.code}
						onclick={() => modal(rec)}
					>
						<span class="stock-name">{rec.name}</span>
						{#if rec.prediction}
							<span
								class="rec-pred-badge"
								class:pred-up={rec.prediction.change_pct > 0}
								class:pred-down={rec.prediction.change_pct < 0}
								class:pred-ref={rec.prediction.applied === false}
								title={rec.prediction.applied ? '검증 모델 예측 (점수 반영됨)' : '참고용 예측 (매매 점수 미반영)'}
							>
								{rec.prediction.change_pct > 0 ? "+" : ""}{rec.prediction.change_pct.toFixed(1)}%{rec.prediction.trend === "상승" ? "↑" : rec.prediction.trend === "하락" ? "↓" : "→"}
							</span>
						{/if}
						<span class="rec-signal {rec.signal}">{sig(rec.signal)}</span>
					</button>
				{/each}
			{/if}
		</div>
	</div>
</div>

<!-- AI 추천 상세 팝업 -->
{#if recModal}
	{@const rec = recModal}
	<Modal
		open={true}
		title="AI 추천 분석 — {rec.name}"
		onclose={() => recModal = null}
	>
		<div class="rec-modal-body">
			<!-- 시그널 + 점수 + 현재가 -->
			<div class="rec-modal-signal-row">
				<span class="rec-modal-signal {rec.signal}">{sig(rec.signal)}</span>
				<span class="rec-modal-score">{rec.score > 0 ? '+' : ''}{rec.score.toFixed(0)}점 / 100</span>
				<span class="rec-modal-price">{won(rec.price)}원</span>
			</div>

			<!-- 종합 설명 문장 -->
			<p class="rec-modal-narrative">{note(rec)}</p>

			<!-- 팩터별 근거 -->
			{#if rec.factors && rec.factors.length > 0}
				<div class="rec-modal-section">
					<h4 class="rec-modal-section-title">팩터별 분석</h4>
					{#each rec.factors as f}
						<div class="rec-modal-factor">
							<div class="rec-modal-factor-top">
								<span class="rec-modal-factor-name">{f.name}</span>
								<div class="rec-modal-bar-wrap">
									<span
										class="rec-modal-bar"
										class:pos={f.score > 0}
										class:neg={f.score < 0}
										class:neutral={f.score === 0}
										style="transform: scaleX({f.score === 0 ? 1 : Math.min(Math.abs(f.score) / f.max, 1)})"
									></span>
								</div>
								<span class="rec-modal-factor-score" class:pos={f.score > 0} class:neg={f.score < 0}>
									{f.score > 0 ? '+' : ''}{f.score.toFixed(0)}
								</span>
							</div>
							<p class="rec-modal-factor-reason">{f.reason}</p>
						</div>
					{/each}
				</div>
			{/if}

			<!-- Transformer 예측 -->
			{#if rec.prediction}
				{@const p = rec.prediction}
				<div class="rec-modal-section">
					<h4 class="rec-modal-section-title">
						AI Transformer 5일 예측
						{#if p.applied === false}
							<span class="rec-modal-pred-tag">참고용 · 점수 미반영</span>
						{:else if p.source === 'pooled' && p.validated}
							<span class="rec-modal-pred-tag verified">공용 검증 모델</span>
						{/if}
					</h4>
					<div class="rec-modal-pred-row">
						<!-- 등락률 기준은 예측이 출발한 확정 종가 (현재가는 위 시그널 줄) -->
						<div class="rec-modal-pred-item">
							<span class="rec-modal-pred-label">기준 종가{p.base_date ? ` (${p.base_date})` : ''}</span>
							<span class="rec-modal-pred-val">{won(p.base_close)}원</span>
						</div>
						<span class="rec-modal-pred-arrow">→</span>
						<div class="rec-modal-pred-item">
							<span class="rec-modal-pred-label">5일 후 예측</span>
							<span class="rec-modal-pred-val" class:pred-up={p.change_pct > 0} class:pred-down={p.change_pct < 0}>
								{won(p.predicted_5d)}원
							</span>
						</div>
						<span class="rec-modal-pred-badge" class:pred-up={p.change_pct > 0} class:pred-down={p.change_pct < 0}>
							{p.change_pct > 0 ? '+' : ''}{p.change_pct.toFixed(1)}%&nbsp;{p.trend === '상승' ? '↑' : p.trend === '하락' ? '↓' : '→'}
						</span>
					</div>
				</div>
			{/if}
		</div>
	</Modal>
{/if}
