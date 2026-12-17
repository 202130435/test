"use strict";

const MAX_CURVE_POINTS = 200;
const MAX_SVG_CIRCLES = 60;

const uiState = {
  selectedSymbol: "ALL",
  selectedEvent: "ALL",
  selectedPeriod: "daily",
  calMonth: null,
  selectedDay: null,
  calcFilledSymbol: null,
  fxRate: null,
  fxInfo: null,
  lastCalcResult: null,
  latestData: null,
  controlToken: null,
  calcTimer: null,
  runnerBusy: false,
  runnerMessage: "",
};

const esc = (value) =>
  String(value ?? "-").replace(/[&<>"']/g, (ch) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[ch]));

const money = (value) =>
  value == null || Number.isNaN(Number(value))
    ? "-"
    : Number(value).toLocaleString("ko-KR", {
        minimumFractionDigits: 2,
        maximumFractionDigits: 2,
      });

const signedMoney = (value) =>
  value == null || Number.isNaN(Number(value))
    ? "-"
    : `${Number(value) > 0 ? "+" : ""}${money(value)}`;

const krw = (usdtValue) => {
  if (usdtValue == null || Number.isNaN(Number(usdtValue)) || !uiState.fxRate) return "-";
  return `${Math.round(Number(usdtValue) * uiState.fxRate).toLocaleString("ko-KR")}원`;
};

const signedKrw = (usdtValue) => {
  if (usdtValue == null || Number.isNaN(Number(usdtValue)) || !uiState.fxRate) return "-";
  const won = Math.round(Number(usdtValue) * uiState.fxRate);
  return `${won > 0 ? "+" : ""}${won.toLocaleString("ko-KR")}원`;
};

const priceFmt = (value) => {
  if (value == null || Number.isNaN(Number(value))) return "-";
  const num = Number(value);
  const digits = Math.abs(num) >= 1000 ? 2 : Math.abs(num) >= 1 ? 4 : 6;
  return num.toLocaleString("ko-KR", {
    minimumFractionDigits: 2,
    maximumFractionDigits: digits,
  });
};

const pct = (value) =>
  value == null || Number.isNaN(Number(value))
    ? "-"
    : `${Number(value).toFixed(2)}%`;

const signedPct = (value) =>
  value == null || Number.isNaN(Number(value))
    ? "-"
    : `${Number(value) > 0 ? "+" : ""}${Number(value).toFixed(2)}%`;

const when = (value) =>
  value ? new Date(Number(value)).toLocaleString("ko-KR") : "-";

const pnlClass = (value) => (Number(value) >= 0 ? "positive" : "negative");

function filteredAccounts(data) {
  if (!data || !Array.isArray(data.accounts)) return [];
  if (uiState.selectedSymbol === "ALL") return data.accounts;
  return data.accounts.filter((a) => a.symbol === uiState.selectedSymbol);
}

function renderFxPill(fx) {
  const pill = document.querySelector("#fx-pill");
  if (!pill) return;
  if (!fx || !fx.rate) {
    pill.textContent = "환율 정보 없음";
    return;
  }
  const rateText = Math.round(Number(fx.rate)).toLocaleString("ko-KR");
  pill.textContent = `1 USDT = ${rateText}원 (${fx.source || "환율"})`;
}

function renderSummary(data) {
  const s = data.summary || {};
  const strip = document.querySelector("#summary-strip");
  const winText = s.total_closed_trades
    ? `${pct(s.overall_win_rate)} (${s.total_winning_trades}승 ${s.total_losing_trades}패)`
    : "-";
  strip.innerHTML = [
    `<div class="kpi"><span>총 가상 잔고</span><strong>${money(s.total_balance)} USDT</strong><small class="krw-sub">≈ ${krw(s.total_balance)}</small></div>`,
    `<div class="kpi"><span>총 실현 손익</span><strong class="${pnlClass(s.total_closed_net_pnl)}">${signedMoney(s.total_closed_net_pnl)} USDT</strong><small class="krw-sub ${pnlClass(s.total_closed_net_pnl)}">≈ ${signedKrw(s.total_closed_net_pnl)}</small></div>`,
    `<div class="kpi"><span>전체 승률</span><strong>${esc(winText)}</strong></div>`,
    `<div class="kpi"><span>활성 포지션</span><strong>${Number(s.active_positions || 0)}개</strong></div>`,
    `<div class="kpi"><span>지연 / 중단 계좌</span><strong class="${s.stale_or_halted_accounts > 0 ? "negative" : ""}">${Number(s.stale_or_halted_accounts || 0)}개</strong></div>`,
  ].join("");
}

function renderAccounts(accounts) {
  const container = document.querySelector("#accounts");
  if (!accounts.length) {
    container.innerHTML =
      '<div class="empty">표시할 모의매매 계좌 데이터가 없습니다.</div>';
    return;
  }
  container.innerHTML = accounts
    .map((a) => {
      const side = a.position ? a.position.side.toUpperCase() : "대기";
      const sideClass = a.position ? a.position.side.toLowerCase() : "neutral";
      const regime = String(a.regime || "unknown").toLowerCase();
      const risk = a.risk_summary || {};
      const gaugePct = Math.max(0, Math.min(100, Number(risk.daily_loss_pct || 0)));
      const priceLine =
        a.latest_price != null && Number(a.latest_price) > 0
          ? `<div class="price-dual">최신 시세 <b>${priceFmt(a.latest_price)} USDT</b> · <b>${krw(a.latest_price)}</b></div>`
          : "";
      const posInfo = a.position
        ? `진입 ${priceFmt(a.position.entry_price)} (${krw(a.position.entry_price)}) · 손절 ${priceFmt(a.position.stop_price)} · 수량 ${esc(a.position.quantity)}`
        : "현재 보유 포지션 없음";
      const staleBadge = a.is_stale
        ? '<span class="badge stale">지연 경고</span>'
        : "";
      const haltBanner = risk.halted
        ? `<div class="halt-banner">거래 중단: ${esc(risk.halt_reason || "리스크 한도 도달")}</div>`
        : "";
      return `<article class="card ${risk.halted ? "halted" : ""}">
        <div class="card-head">
          <span class="symbol-name">${esc(a.symbol)}</span>
          <div class="badges">
            <span class="badge ${esc(regime)}">${esc(regime)}</span>
            <span class="badge ${esc(sideClass)}">${esc(side)}</span>
            ${staleBadge}
          </div>
        </div>
        <div class="balance-block">
          <span>가상 잔고</span>
          <strong>${money(a.balance)} USDT</strong>
          <small class="krw-sub">≈ ${krw(a.balance)}</small>
        </div>
        ${priceLine}
        <div class="pos-detail">${posInfo}</div>
        <div class="gauge-block">
          <div class="gauge-head">
            <span>일일 손실 한도 (3R)</span>
            <span>${money(risk.daily_loss_used)} / ${money(risk.daily_loss_limit)} USDT (${pct(gaugePct)})</span>
          </div>
          <progress class="gauge-progress" max="100" value="${gaugePct.toFixed(1)}"></progress>
        </div>
        <div class="submetrics">
          <div><span>당일 거래</span><b>${Number(risk.trade_count || 0)} / ${Number(risk.max_daily_trades || 6)}회</b></div>
          <div><span>연속 손실</span><b>${Number(risk.consecutive_losses || 0)} / ${Number(risk.max_consecutive_losses || 3)}회</b></div>
          <div><span>수익률</span><b class="${pnlClass(a.return_pct)}">${pct(a.return_pct)}</b></div>
          <div><span>마지막 봉</span><b>${when(a.last_candle)}</b></div>
        </div>
        ${haltBanner}
      </article>`;
    })
    .join("");
}

function downsampleCurve(points, maxPoints = MAX_CURVE_POINTS) {
  if (points.length <= maxPoints || maxPoints < 4) return points;
  const interior = points.slice(1, -1);
  const numBuckets = Math.max(1, Math.floor((maxPoints - 2) / 2));
  const selected = [points[0]];

  for (let bucket = 0; bucket < numBuckets; bucket += 1) {
    const start = Math.floor((bucket * interior.length) / numBuckets);
    const end = Math.floor(((bucket + 1) * interior.length) / numBuckets);
    if (start >= end) continue;
    let minIdx = start;
    let maxIdx = start;
    let minVal = Number(interior[start].equity);
    let maxVal = Number(interior[start].equity);
    for (let idx = start + 1; idx < end; idx += 1) {
      const val = Number(interior[idx].equity);
      if (val < minVal) {
        minVal = val;
        minIdx = idx;
      }
      if (val > maxVal) {
        maxVal = val;
        maxIdx = idx;
      }
    }
    if (minIdx === maxIdx) {
      selected.push(interior[minIdx]);
    } else if (minIdx < maxIdx) {
      selected.push(interior[minIdx], interior[maxIdx]);
    } else {
      selected.push(interior[maxIdx], interior[minIdx]);
    }
  }

  selected.push(points[points.length - 1]);
  return selected;
}

function selectCircleCoords(coords, maxCircles = MAX_SVG_CIRCLES) {
  if (coords.length <= maxCircles) return coords;
  let minIdx = 0;
  let maxIdx = 0;
  for (let i = 1; i < coords.length; i += 1) {
    if (coords[i].equity < coords[minIdx].equity) minIdx = i;
    if (coords[i].equity > coords[maxIdx].equity) maxIdx = i;
  }
  const indices = new Set([0, coords.length - 1, minIdx, maxIdx]);
  const step = (coords.length - 1) / Math.max(1, maxCircles - 1);
  for (let i = 0; i < maxCircles && indices.size < maxCircles; i += 1) {
    indices.add(Math.min(coords.length - 1, Math.round(i * step)));
  }
  return Array.from(indices)
    .sort((a, b) => a - b)
    .slice(0, maxCircles)
    .map((idx) => coords[idx]);
}

function buildCombinedCurve(accounts) {
  if (!accounts.length) return [];
  if (accounts.length === 1) return downsampleCurve(accounts[0].equity_curve || []);
  const initialTotal = accounts.reduce(
    (sum, a) => sum + Number(a.initial_capital || 0),
    0
  );
  const trades = accounts
    .flatMap((a) =>
      (a.equity_curve || [])
        .slice(1)
        .map((pt) => ({ timestamp: pt.timestamp, net_pnl: Number(pt.net_pnl || 0) }))
    )
    .sort((a, b) => a.timestamp - b.timestamp);
  let equity = initialTotal;
  const curve = [{ timestamp: trades[0]?.timestamp || 0, equity, net_pnl: 0 }];
  for (const t of trades) {
    equity += t.net_pnl;
    curve.push({ timestamp: t.timestamp, equity, net_pnl: t.net_pnl });
  }
  return downsampleCurve(curve);
}

function renderPerformanceAndChart(accounts) {
  const perf = document.querySelector("#perf-summary");
  const chart = document.querySelector("#equity-chart");
  const caption = document.querySelector("#curve-caption");

  if (!accounts.length) {
    perf.innerHTML = "";
    chart.innerHTML = '<div class="empty">표시할 성과 데이터가 없습니다.</div>';
    return;
  }

  const totalInitial = accounts.reduce((s, a) => s + Number(a.initial_capital || 0), 0);
  const totalNet = accounts.reduce((s, a) => s + Number(a.closed_net_pnl || 0), 0);
  const totalFees = accounts.reduce((s, a) => s + Number(a.total_fees || 0), 0);
  const totalTrades = accounts.reduce((s, a) => s + Number(a.closed_trades || 0), 0);
  const totalWins = accounts.reduce((s, a) => s + Number(a.winning_trades || 0), 0);
  const totalLosses = accounts.reduce((s, a) => s + Number(a.losing_trades || 0), 0);
  const returnPct = totalInitial > 0 ? (totalNet / totalInitial) * 100 : 0;
  const winRate = totalTrades > 0 ? (totalWins / totalTrades) * 100 : 0;

  const worstAccount = accounts.reduce((best, acc) => {
    const pctVal = Number(acc.max_drawdown_pct || 0);
    const amtVal = Number(acc.max_drawdown_amount || 0);
    if (!best) return acc;
    const bestPct = Number(best.max_drawdown_pct || 0);
    const bestAmt = Number(best.max_drawdown_amount || 0);
    if (pctVal > bestPct || (pctVal === bestPct && amtVal > bestAmt)) return acc;
    return best;
  }, null);
  const worstMddPct = Number(worstAccount?.max_drawdown_pct || 0);
  const worstMddAmt = Number(worstAccount?.max_drawdown_amount || 0);
  const isMultiAccount = accounts.length > 1;
  const mddLabel = isMultiAccount ? "최대 낙폭 (독립 계좌 최악 MDD)" : "최대 낙폭 (MDD)";
  const mddValue =
    worstMddAmt > 0
      ? isMultiAccount
        ? `${esc(worstAccount.symbol)} -${pct(worstMddPct)} (-${money(worstMddAmt)})`
        : `-${pct(worstMddPct)} (-${money(worstMddAmt)})`
      : "0.00%";

  perf.innerHTML = [
    `<div class="perf-item"><span>누적 수익률</span><b class="${pnlClass(returnPct)}">${pct(returnPct)}</b></div>`,
    `<div class="perf-item"><span>승률</span><b>${totalTrades ? `${pct(winRate)} (${totalWins}승 ${totalLosses}패)` : "-"}</b></div>`,
    `<div class="perf-item"><span>${mddLabel}</span><b class="${worstMddAmt > 0 ? "negative" : ""}">${mddValue}</b></div>`,
    `<div class="perf-item"><span>누적 수수료</span><b>${money(totalFees)} USDT <span class="krw-sub">≈ ${krw(totalFees)}</span></b></div>`,
  ].join("");

  const curve = buildCombinedCurve(accounts);
  const scopeLabel =
    uiState.selectedSymbol === "ALL"
      ? "전체 합산 (독립 계좌 기준)"
      : uiState.selectedSymbol;
  caption.textContent = `${scopeLabel} · ${totalTrades}건 청산 기준`;

  if (curve.length < 2) {
    chart.innerHTML = '<div class="empty">청산 거래가 1건 이상 쌓이면 누적 수익 곡선이 표시됩니다.</div>';
    return;
  }

  const width = 620;
  const height = 200;
  const padL = 56;
  const padR = 16;
  const padT = 16;
  const padB = 26;
  const values = curve.map((p) => Number(p.equity));
  const minVal = Math.min(...values);
  const maxVal = Math.max(...values);
  const span = maxVal - minVal || Math.max(Math.abs(maxVal) * 0.02, 1);
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const coords = curve.map((p, idx) => {
    const x = padL + (idx / (curve.length - 1)) * plotW;
    const y = padT + (1 - (Number(p.equity) - minVal) / span) * plotH;
    return { x, y, equity: Number(p.equity) };
  });

  const polyline = coords.map((c) => `${c.x.toFixed(1)},${c.y.toFixed(1)}`).join(" ");
  const area = `${padL},${(padT + plotH).toFixed(1)} ${polyline} ${(padL + plotW).toFixed(1)},${(padT + plotH).toFixed(1)}`;
  const isUp = coords[coords.length - 1].equity >= coords[0].equity;
  const stroke = isUp ? "#2dd4a7" : "#fb7185";
  const fill = isUp ? "rgba(45,212,167,0.16)" : "rgba(251,113,133,0.16)";
  const baseY = coords[0].y.toFixed(1);

  const circles = selectCircleCoords(coords)
    .map((c) => `<circle cx="${c.x.toFixed(1)}" cy="${c.y.toFixed(1)}" r="3" fill="${stroke}"></circle>`)
    .join("");

  chart.innerHTML = `<svg class="chart-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="누적 수익 곡선">
    <line x1="${padL}" y1="${baseY}" x2="${width - padR}" y2="${baseY}" stroke="#334155" stroke-dasharray="4 4"></line>
    <polygon points="${area}" fill="${fill}"></polygon>
    <polyline points="${polyline}" fill="none" stroke="${stroke}" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round"></polyline>
    ${circles}
    <text x="6" y="${padT + 10}" fill="#93a3bc" font-size="11">${esc(money(maxVal))}</text>
    <text x="6" y="${padT + plotH}" fill="#93a3bc" font-size="11">${esc(money(minVal))}</text>
    <text x="${padL}" y="${height - 6}" fill="#93a3bc" font-size="11">시작 (${esc(money(coords[0].equity))})</text>
    <text x="${width - padR}" y="${height - 6}" text-anchor="end" fill="#93a3bc" font-size="11">현재 (${esc(money(coords[coords.length - 1].equity))})</text>
  </svg>`;
}

function renderTables(accounts) {
  const trades = accounts
    .flatMap((a) => (a.recent_trades || []).map((t) => ({ ...t, symbol: a.symbol })))
    .sort((a, b) => b.closed_at - a.closed_at)
    .slice(0, 30);

  document.querySelector("#trades-count").textContent = `${trades.length}건`;
  document.querySelector("#trades").innerHTML = trades.length
    ? `<table><thead><tr><th>시간</th><th>종목</th><th>방향</th><th>진입가 (USDT / 원)</th><th>청산가 (USDT / 원)</th><th>순손익 (USDT / 원)</th><th>수수료</th><th>펀딩</th><th>사유</th></tr></thead><tbody>${trades
        .map(
          (t) => `<tr>
        <td>${when(t.closed_at)}</td>
        <td>${esc(t.symbol)}</td>
        <td>${esc(String(t.side || "").toUpperCase())}</td>
        <td>${priceFmt(t.entry_price)}<span class="calc-krw">${krw(t.entry_price)}</span></td>
        <td>${priceFmt(t.exit_price)}<span class="calc-krw">${krw(t.exit_price)}</span></td>
        <td class="${pnlClass(t.net_pnl)}">${signedMoney(t.net_pnl)} USDT<span class="calc-krw">${signedKrw(t.net_pnl)}</span></td>
        <td>${money(t.fees)}</td>
        <td class="${pnlClass(t.funding_pnl ?? 0)}">${money(t.funding_pnl ?? 0)}</td>
        <td class="reason-cell">${esc(t.reason)}</td>
      </tr>`
        )
        .join("")}</tbody></table>`
    : '<div class="empty">아직 청산된 거래가 없습니다.</div>';

  const events = accounts
    .flatMap((a) => (a.recent_events || []).map((e) => ({ ...e, symbol: a.symbol })))
    .filter((e) => uiState.selectedEvent === "ALL" || e.event === uiState.selectedEvent)
    .sort((a, b) => b.candle - a.candle)
    .slice(0, 40);

  document.querySelector("#events").innerHTML = events.length
    ? `<table><thead><tr><th>시간</th><th>종목</th><th>판단</th><th>가격</th><th>사유</th></tr></thead><tbody>${events
        .map(
          (e) => `<tr>
        <td>${when(e.candle)}</td>
        <td>${esc(e.symbol)}</td>
        <td>${esc(e.event)}</td>
        <td>${priceFmt(e.price ?? e.payload?.price)}</td>
        <td class="reason-cell">${esc(e.reason || "-")}</td>
      </tr>`
        )
        .join("")}</tbody></table>`
    : '<div class="empty">선택한 조건의 전략 판단 이력이 없습니다.</div>';
}

function renderRunner(runner) {
  const bar = document.querySelector("#runner-bar");
  if (!bar) return;
  if (!runner || runner.enabled === false) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");

  const dot = document.querySelector("#runner-dot");
  const title = document.querySelector("#runner-title");
  const sub = document.querySelector("#runner-sub");
  const startBtn = document.querySelector("#runner-start-btn");
  const stopBtn = document.querySelector("#runner-stop-btn");
  const feedback = document.querySelector("#runner-feedback");

  const workers = Object.values(runner.workers || {});
  const errored = workers.filter((w) => w.state === "error");
  const runningSymbols = runner.running_symbols || [];
  const canControl = Boolean(uiState.controlToken);
  const localOnlyNotice = "로컬(127.0.0.1) 직접 접속 시에만 실행 제어 가능";

  dot.classList.toggle("running", Boolean(runner.running));
  dot.classList.toggle("error", !runner.running && errored.length > 0);

  if (runner.running) {
    title.textContent = `모의매매 실행 중 (${runningSymbols.join(", ")})`;
    const stateParts = workers.map(
      (w) =>
        `${w.symbol}: ${w.state === "running" ? "실행 중" : w.state === "error" ? "오류" : "대기"}`
    );
    sub.textContent = stateParts.join(" · ");
  } else {
    title.textContent = "모의매매 대기 중";
    sub.textContent = canControl
      ? "종목을 선택하고 [▶ 시작]을 누르면 백그라운드 수집이 시작됩니다."
      : localOnlyNotice;
  }

  startBtn.disabled = uiState.runnerBusy || !canControl;
  stopBtn.disabled = uiState.runnerBusy || !canControl || !runner.running;

  const errorMessages = [];
  if (!canControl && runner.running) errorMessages.push(localOnlyNotice);
  if (uiState.runnerMessage) errorMessages.push(uiState.runnerMessage);
  for (const w of errored) {
    if (w.last_log) errorMessages.push(`${w.symbol}: ${w.last_log}`);
  }
  if (errorMessages.length) {
    feedback.textContent = errorMessages.join(" | ");
    feedback.classList.remove("hidden");
  } else {
    feedback.textContent = "";
    feedback.classList.add("hidden");
  }
}

function currentKstDate() {
  const now = new Date(Date.now() + 9 * 3600 * 1000);
  return now.toISOString().slice(0, 10);
}

function activeAnalytics(data) {
  if (!data || !data.analytics) return null;
  return data.analytics[uiState.selectedSymbol] || data.analytics.ALL || null;
}

function renderPeriodChart(data) {
  const container = document.querySelector("#period-chart");
  const detail = document.querySelector("#period-detail");
  if (!container || !detail) return;

  const perf = activeAnalytics(data);
  const points = (perf && perf.series && perf.series[uiState.selectedPeriod]) || [];
  if (!points.length) {
    container.innerHTML =
      '<div class="empty">아직 청산된 거래가 없어 기간별 차트가 비어 있습니다.</div>';
    detail.textContent = "표시할 청산 데이터가 없습니다.";
    return;
  }

  const width = 620;
  const height = 225;
  const padL = 52;
  const padR = 16;
  const padT = 16;
  const padB = 30;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  const allVals = [
    0,
    ...points.map((p) => Number(p.return_pct || 0)),
    ...points.map((p) => Number(p.cumulative_return_pct || 0)),
  ];
  let maxVal = Math.max(...allVals);
  let minVal = Math.min(...allVals);
  if (maxVal === minVal) {
    maxVal += 1;
    minVal -= 1;
  }
  const margin = (maxVal - minVal) * 0.14;
  maxVal += margin;
  minVal -= margin;
  const yOf = (val) => padT + ((maxVal - val) / (maxVal - minVal)) * plotH;
  const zeroY = yOf(0);

  const stepX = plotW / points.length;
  const barW = Math.min(32, Math.max(8, stepX * 0.56));
  const labelEvery = Math.max(1, Math.ceil(points.length / 7));

  const parts = [
    `<svg class="period-svg" viewBox="0 0 ${width} ${height}" role="img" aria-label="기간별 수익률 차트">`,
  ];

  [maxVal, (maxVal + minVal) / 2, 0, minVal].forEach((val) => {
    const y = yOf(val);
    const cls = val === 0 ? "period-zero" : "period-grid";
    parts.push(
      `<line x1="${padL}" y1="${y.toFixed(1)}" x2="${width - padR}" y2="${y.toFixed(1)}" class="${cls}"></line>`
    );
    parts.push(
      `<text x="${padL - 8}" y="${(y + 4).toFixed(1)}" text-anchor="end" class="period-axis-text">${val === 0 ? "0%" : esc(signedPct(val))}</text>`
    );
  });

  const lineCoords = [];
  points.forEach((p, idx) => {
    const cx = padL + stepX * idx + stepX / 2;
    const retVal = Number(p.return_pct || 0);
    const by = yOf(retVal);
    const top = Math.min(by, zeroY);
    const barH = Math.max(2, Math.abs(zeroY - by));
    const cls = retVal >= 0 ? "period-bar-pos" : "period-bar-neg";
    parts.push(
      `<rect x="${(cx - barW / 2).toFixed(1)}" y="${top.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="4" class="${cls}" data-idx="${idx}"></rect>`
    );
    lineCoords.push(
      `${cx.toFixed(1)},${yOf(Number(p.cumulative_return_pct || 0)).toFixed(1)}`
    );
    if (idx % labelEvery === 0 || idx === points.length - 1) {
      parts.push(
        `<text x="${cx.toFixed(1)}" y="${height - 8}" text-anchor="middle" class="period-axis-text">${esc(p.label)}</text>`
      );
    }
  });

  if (lineCoords.length >= 2) {
    parts.push(`<polyline points="${lineCoords.join(" ")}" class="period-line"></polyline>`);
  }
  points.forEach((p, idx) => {
    const cx = padL + stepX * idx + stepX / 2;
    const cy = yOf(Number(p.cumulative_return_pct || 0));
    parts.push(
      `<circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4" class="period-dot" data-idx="${idx}"></circle>`
    );
  });
  parts.push("</svg>");
  container.innerHTML = parts.join("");

  const showPoint = (idx) => {
    const p = points[idx];
    if (!p) return;
    detail.innerHTML = `<span><b>${esc(p.key)}</b> · 거래 ${Number(p.trades)}회 (${Number(p.wins)}승)</span><span>기간 <b class="${pnlClass(p.return_pct)}">${signedPct(p.return_pct)} (${signedMoney(p.net_pnl)} USDT / ${signedKrw(p.net_pnl)})</b> · 누적 <b class="${pnlClass(p.cumulative_return_pct)}">${signedPct(p.cumulative_return_pct)}</b></span>`;
  };
  showPoint(points.length - 1);
  container.querySelectorAll("[data-idx]").forEach((el) => {
    el.addEventListener("mouseenter", () => showPoint(Number(el.dataset.idx)));
    el.addEventListener("click", () => showPoint(Number(el.dataset.idx)));
  });
}

function calIntensityClass(returnPct) {
  const mag = Math.abs(Number(returnPct || 0));
  const prefix = Number(returnPct) >= 0 ? "pos-" : "neg-";
  if (mag >= 0.8) return `${prefix}3`;
  if (mag >= 0.3) return `${prefix}2`;
  return `${prefix}1`;
}

function renderCalendar(data) {
  const grid = document.querySelector("#pnl-calendar");
  const title = document.querySelector("#cal-title");
  const badge = document.querySelector("#cal-month-total");
  const detail = document.querySelector("#cal-detail");
  if (!grid || !title || !badge || !detail) return;

  const perf = activeAnalytics(data);
  const cal = (perf && perf.calendar) || {
    months: [currentKstDate().slice(0, 7)],
    days: {},
  };
  const months =
    Array.isArray(cal.months) && cal.months.length
      ? cal.months
      : [currentKstDate().slice(0, 7)];
  if (!uiState.calMonth) {
    uiState.calMonth = months[months.length - 1];
  }

  const [year, month] = uiState.calMonth.split("-").map(Number);
  title.textContent = `${year}년 ${month}월`;

  let monthPnl = 0;
  let monthTrades = 0;
  Object.entries(cal.days || {}).forEach(([dayKey, info]) => {
    if (dayKey.startsWith(`${uiState.calMonth}-`)) {
      monthPnl += Number(info.net_pnl || 0);
      monthTrades += Number(info.trades || 0);
    }
  });
  const monthRet =
    perf && perf.initial_capital ? (monthPnl / Number(perf.initial_capital)) * 100 : 0;
  badge.className = `cal-month-badge ${monthTrades ? pnlClass(monthPnl) : ""}`;
  badge.textContent = monthTrades
    ? `${signedPct(monthRet)} (${signedMoney(monthPnl)} USDT / ${signedKrw(monthPnl)})`
    : "거래 없음";

  const firstWeekday = new Date(Date.UTC(year, month - 1, 1)).getUTCDay();
  const daysInMonth = new Date(Date.UTC(year, month, 0)).getUTCDate();
  const todayStr = currentKstDate();

  const cells = [];
  for (let i = 0; i < firstWeekday; i += 1) {
    cells.push('<div class="cal-day empty"></div>');
  }
  for (let day = 1; day <= daysInMonth; day += 1) {
    const key = `${year}-${String(month).padStart(2, "0")}-${String(day).padStart(2, "0")}`;
    const info = cal.days ? cal.days[key] : null;
    const classes = ["cal-day"];
    if (info) classes.push(calIntensityClass(info.return_pct));
    if (key === todayStr) classes.push("today");
    if (key === uiState.selectedDay) classes.push("selected");
    cells.push(`<div class="${classes.join(" ")}" data-day="${key}">
      <div class="cal-num"><span>${day}</span>${info ? `<span class="cal-cnt">${Number(info.trades)}건</span>` : ""}</div>
      ${
        info
          ? `<div class="cal-pct ${pnlClass(info.return_pct)}">${signedPct(info.return_pct)}</div><div class="cal-usd">${signedMoney(info.net_pnl)}</div>`
          : '<div class="cal-usd">-</div>'
      }
    </div>`);
  }
  grid.innerHTML = cells.join("");

  const showDay = (key) => {
    const info = cal.days && cal.days[key];
    if (!info) {
      detail.innerHTML = `<span><b>${esc(key)}</b></span><span>청산된 거래가 없습니다.</span>`;
      return;
    }
    const wr = info.trades ? ((Number(info.wins) / Number(info.trades)) * 100).toFixed(0) : "0";
    detail.innerHTML = `<span><b>${esc(key)}</b> · 거래 ${Number(info.trades)}회 (승률 ${wr}%)</span><span class="${pnlClass(info.net_pnl)}"><b>${signedPct(info.return_pct)} (${signedMoney(info.net_pnl)} USDT / ${signedKrw(info.net_pnl)})</b></span>`;
  };

  if (uiState.selectedDay && uiState.selectedDay.startsWith(`${uiState.calMonth}-`)) {
    showDay(uiState.selectedDay);
  } else {
    const monthDays = Object.keys(cal.days || {})
      .filter((k) => k.startsWith(`${uiState.calMonth}-`))
      .sort();
    if (monthDays.length) {
      showDay(monthDays[monthDays.length - 1]);
    } else {
      detail.textContent = `${year}년 ${month}월에는 아직 청산된 거래가 없습니다.`;
    }
  }

  grid.querySelectorAll("[data-day]").forEach((el) => {
    el.addEventListener("click", () => {
      uiState.selectedDay = el.dataset.day;
      renderCalendar(data);
    });
  });
}

function shiftCalendarMonth(delta) {
  const base = uiState.calMonth || currentKstDate().slice(0, 7);
  const [y, m] = base.split("-").map(Number);
  const next = new Date(Date.UTC(y, m - 1 + delta, 1));
  uiState.calMonth = `${next.getUTCFullYear()}-${String(next.getUTCMonth() + 1).padStart(2, "0")}`;
  if (uiState.latestData) renderCalendar(uiState.latestData);
}

function formatInputPrice(value) {
  const num = Number(value);
  if (!Number.isFinite(num) || num <= 0) return "";
  const digits = Math.abs(num) >= 1000 ? 2 : Math.abs(num) >= 1 ? 4 : 6;
  return num.toFixed(digits);
}

function renderCalcQuickFill(data) {
  const bar = document.querySelector("#calc-quick-bar");
  if (!bar) return;
  const pricedAccounts = (data?.accounts || []).filter(
    (a) => a.latest_price != null && Number(a.latest_price) > 0
  );
  if (!pricedAccounts.length) {
    bar.innerHTML =
      '<span class="calc-quick-label">수집된 최신 시세가 있으면 빠른 입력 버튼이 표시됩니다.</span>';
    return;
  }
  bar.innerHTML = [
    '<span class="calc-quick-label">최신 시세 불러오기:</span>',
    ...pricedAccounts.map((a) => {
      const activeCls = uiState.calcFilledSymbol === a.symbol ? " active" : "";
      return `<button type="button" class="quick-price-btn${activeCls}" data-fill-symbol="${esc(a.symbol)}">${esc(a.symbol)} · ${priceFmt(a.latest_price)} USDT / ${krw(a.latest_price)}</button>`;
    }),
  ].join("");
}

function applyAccountPriceToCalculator(symbol) {
  const accounts = uiState.latestData?.accounts || [];
  const target = accounts.find((a) => a.symbol === symbol);
  if (!target || !target.latest_price || Number(target.latest_price) <= 0) return;

  const entry = Number(target.latest_price);
  const sideEl = document.querySelector("#calc-side");
  const equityEl = document.querySelector("#calc-equity");
  const entryEl = document.querySelector("#calc-entry");
  const stopEl = document.querySelector("#calc-stop");
  const noteEl = document.querySelector("#calc-quick-note");

  const side = sideEl ? sideEl.value : "long";
  const stopPrice = side === "short" ? entry * 1.02 : entry * 0.98;

  if (entryEl) entryEl.value = formatInputPrice(entry);
  if (stopEl) stopEl.value = formatInputPrice(stopPrice);
  if (equityEl && Number(target.balance) > 0) {
    equityEl.value = Number(target.balance).toFixed(2);
  }

  uiState.calcFilledSymbol = symbol;
  if (uiState.latestData) renderCalcQuickFill(uiState.latestData);
  if (noteEl) {
    const dirLabel = side === "short" ? "+2%" : "-2%";
    noteEl.textContent = `${symbol} 최신 마감 시세(${priceFmt(entry)} USDT / ${krw(entry)}) · 잔고(${money(target.balance)} USDT / ${krw(target.balance)}) 반영 완료 (손절가 ${dirLabel} 기본 설정)`;
    noteEl.classList.remove("hidden");
  }
  runRiskCalculator();
}

function renderCalcResult(body) {
  const resultBox = document.querySelector("#calc-result");
  if (!resultBox || !body) return;
  const totalCost = Number(body.estimated_fees) + Number(body.estimated_slippage);
  resultBox.innerHTML = [
    `<div class="calc-cell"><span>권장 수량</span><b>${esc(Number(body.quantity).toFixed(6))}</b></div>`,
    `<div class="calc-cell"><span>손절 거리</span><b>${pct(body.stop_distance_pct)}</b></div>`,
    `<div class="calc-cell"><span>명목가치</span><b>${money(body.notional)} USDT<span class="calc-krw">≈ ${krw(body.notional)}</span></b></div>`,
    `<div class="calc-cell"><span>필요 증거금 (${esc(body.leverage)}x)</span><b>${money(body.required_margin)} USDT<span class="calc-krw">≈ ${krw(body.required_margin)}</span></b></div>`,
    `<div class="calc-cell"><span>1R 허용 손실액</span><b>${money(body.risk_budget)} USDT<span class="calc-krw">≈ ${krw(body.risk_budget)}</span></b></div>`,
    `<div class="calc-cell"><span>예상 수수료 + 슬리피지</span><b>${money(totalCost)} USDT<span class="calc-krw">≈ ${krw(totalCost)}</span></b></div>`,
    `<div class="calc-cell"><span>1R 익절 참고가 (가격 거리·비용 제외)</span><b class="positive">${priceFmt(body.take_profit_1r)} USDT<span class="calc-krw">≈ ${krw(body.take_profit_1r)}</span></b></div>`,
    `<div class="calc-cell"><span>2R / 3R 익절 참고가 (가격 거리·비용 제외)</span><b class="positive">${priceFmt(body.take_profit_2r)} / ${priceFmt(body.take_profit_3r)} USDT<span class="calc-krw">${krw(body.take_profit_2r)} / ${krw(body.take_profit_3r)}</span></b></div>`,
  ].join("");
}

function render(data) {
  uiState.latestData = data;
  uiState.fxInfo = data.fx || null;
  uiState.fxRate = data.fx && Number(data.fx.rate) > 0 ? Number(data.fx.rate) : null;
  uiState.controlToken =
    typeof data.control_token === "string" && data.control_token
      ? data.control_token
      : null;

  renderFxPill(uiState.fxInfo);
  const pill = document.querySelector("#status-pill");
  const updated = new Date(data.generated_at).toLocaleTimeString("ko-KR");
  const warnCount = Number(data.summary?.stale_or_halted_accounts || 0);
  pill.textContent = warnCount > 0 ? `갱신 ${updated} · 주의 ${warnCount}` : `갱신 ${updated} · 정상`;
  pill.classList.toggle("warn", warnCount > 0);

  renderRunner(data.runner);
  renderSummary(data);
  renderCalcQuickFill(data);
  const accounts = filteredAccounts(data);
  renderAccounts(accounts);
  renderPerformanceAndChart(accounts);
  renderPeriodChart(data);
  renderCalendar(data);
  renderTables(accounts);
  if (uiState.lastCalcResult) {
    renderCalcResult(uiState.lastCalcResult);
  }

  document.querySelector("#errors").innerHTML = (data.errors || [])
    .map((e) => `<div class="error">${esc(e.database)}: ${esc(e.error)}</div>`)
    .join("");
}

async function controlRunner(action) {
  let payload = {};
  if (action === "start") {
    const checked = Array.from(
      document.querySelectorAll('#runner-symbols input[type="checkbox"]:checked')
    ).map((el) => el.value);
    if (!checked.length) {
      uiState.runnerMessage = "시작할 종목을 최소 1개 이상 선택해 주세요.";
      if (uiState.latestData) renderRunner(uiState.latestData.runner);
      return;
    }
    payload = { symbols: checked };
  }

  uiState.runnerBusy = true;
  uiState.runnerMessage = "";
  if (uiState.latestData) renderRunner(uiState.latestData.runner);

  try {
    if (!uiState.controlToken) {
      await refresh();
    }
    const headers = { "Content-Type": "application/json" };
    if (uiState.controlToken) {
      headers["X-CoinPilot-Token"] = uiState.controlToken;
    }
    const response = await fetch(`/api/runner/${action}`, {
      method: "POST",
      headers,
      body: JSON.stringify(payload),
    });
    const body = await response.json();
    if (!response.ok) {
      uiState.runnerMessage = body.detail || "실행 제어 요청에 실패했습니다.";
    } else if (uiState.latestData) {
      uiState.latestData.runner = body;
    }
  } catch (error) {
    uiState.runnerMessage = `실행 제어 오류: ${error.message}`;
  } finally {
    uiState.runnerBusy = false;
    await refresh();
    if (action === "start") {
      setTimeout(refresh, 2000);
    }
  }
}

async function refresh() {
  try {
    const response = await fetch("/api/dashboard");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    render(await response.json());
  } catch (error) {
    document.querySelector("#errors").innerHTML = `<div class="error">대시보드를 불러오지 못했습니다: ${esc(error.message)}</div>`;
  }
}

async function runRiskCalculator() {
  const errorBox = document.querySelector("#calc-error");
  const resultBox = document.querySelector("#calc-result");
  const payload = {
    side: document.querySelector("#calc-side").value,
    equity: Number(document.querySelector("#calc-equity").value),
    risk_pct: Number(document.querySelector("#calc-risk-pct").value),
    leverage: Number(document.querySelector("#calc-leverage").value),
    entry_price: Number(document.querySelector("#calc-entry").value),
    stop_price: Number(document.querySelector("#calc-stop").value),
    fee_pct: Number(document.querySelector("#calc-fee").value),
    slippage_pct: Number(document.querySelector("#calc-slippage").value),
  };

  try {
    const response = await fetch("/api/calc-risk", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const body = await response.json();
    if (!response.ok) {
      uiState.lastCalcResult = null;
      errorBox.textContent = body.detail || "입력값을 확인해 주세요.";
      errorBox.classList.remove("hidden");
      resultBox.innerHTML = "";
      return;
    }
    errorBox.classList.add("hidden");
    errorBox.textContent = "";
    uiState.lastCalcResult = body;
    renderCalcResult(body);
  } catch (error) {
    errorBox.textContent = `계산 요청 실패: ${error.message}`;
    errorBox.classList.remove("hidden");
  }
}

function scheduleCalc() {
  clearTimeout(uiState.calcTimer);
  uiState.calcTimer = setTimeout(runRiskCalculator, 200);
}

function bindEvents() {
  document.querySelector("#symbol-tabs").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-symbol]");
    if (!btn) return;
    uiState.selectedSymbol = btn.dataset.symbol;
    document.querySelectorAll("#symbol-tabs .tab-btn").forEach((el) => {
      el.classList.toggle("active", el === btn);
    });
    if (uiState.latestData) render(uiState.latestData);
  });

  document.querySelector("#event-tabs").addEventListener("click", (event) => {
    const btn = event.target.closest("button[data-event]");
    if (!btn) return;
    uiState.selectedEvent = btn.dataset.event;
    document.querySelectorAll("#event-tabs .tab-btn").forEach((el) => {
      el.classList.toggle("active", el === btn);
    });
    if (uiState.latestData) render(uiState.latestData);
  });

  const periodTabs = document.querySelector("#period-tabs");
  if (periodTabs) {
    periodTabs.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-period]");
      if (!btn) return;
      uiState.selectedPeriod = btn.dataset.period;
      document.querySelectorAll("#period-tabs .tab-btn").forEach((el) => {
        el.classList.toggle("active", el === btn);
      });
      if (uiState.latestData) renderPeriodChart(uiState.latestData);
    });
  }

  const calPrev = document.querySelector("#cal-prev");
  const calNext = document.querySelector("#cal-next");
  if (calPrev) calPrev.addEventListener("click", () => shiftCalendarMonth(-1));
  if (calNext) calNext.addEventListener("click", () => shiftCalendarMonth(1));

  const calcQuickBar = document.querySelector("#calc-quick-bar");
  if (calcQuickBar) {
    calcQuickBar.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-fill-symbol]");
      if (!btn) return;
      applyAccountPriceToCalculator(btn.dataset.fillSymbol);
    });
  }

  document.querySelector("#refresh-btn").addEventListener("click", refresh);
  document.querySelector("#runner-start-btn").addEventListener("click", () => controlRunner("start"));
  document.querySelector("#runner-stop-btn").addEventListener("click", () => controlRunner("stop"));

  const form = document.querySelector("#risk-form");
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    runRiskCalculator();
  });
  form.addEventListener("input", scheduleCalc);
  form.addEventListener("change", scheduleCalc);
}

document.addEventListener("DOMContentLoaded", () => {
  bindEvents();
  refresh();
  runRiskCalculator();
  setInterval(refresh, 30000);
});
