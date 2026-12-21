(() => {
  const SANS_FONT = '"PingFang SC","Microsoft YaHei","Noto Sans SC",-apple-system,BlinkMacSystemFont,sans-serif';
  const MONO_FONT = '"Geist Mono","JetBrains Mono","Cascadia Mono","Consolas","Microsoft YaHei",monospace';

  let currentExportBlob = null;
  let currentExportUrl = null;
  let currentExportFilename = '经营总览汇总.png';

  function roundRect(ctx, x, y, w, h, r) {
    const radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.arcTo(x + w, y, x + w, y + h, radius);
    ctx.arcTo(x + w, y + h, x, y + h, radius);
    ctx.arcTo(x, y + h, x, y, radius);
    ctx.arcTo(x, y, x + w, y, radius);
    ctx.closePath();
  }

  function truncateText(ctx, text, maxWidth) {
    const str = String(text ?? '');
    if (!str || ctx.measureText(str).width <= maxWidth) return str;
    let lo = 0;
    let hi = str.length;
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2);
      if (ctx.measureText(str.slice(0, mid) + '…').width <= maxWidth) lo = mid;
      else hi = mid - 1;
    }
    return lo > 0 ? str.slice(0, lo) + '…' : '…';
  }

  function statusTextAndStyle(status) {
    const textMap = {
      success: '成功',
      complete: '成本完整',
      failed: '失败',
      partial: '数据不完整',
      unsettled: '未结算',
      running: '运行中',
      interrupted: '已中断',
      missing: '缺少成本',
      incomplete: '成本不完整',
      verified_import: '已验证迁移',
    };
    const label = textMap[status] || status || '—';
    if (status === 'success' || status === 'complete') {
      return { label, bg: '#ECFDF5', fg: '#047857', bd: '#A7F3D0' };
    }
    if (status === 'failed' || status === 'missing') {
      return { label, bg: '#FEF2F2', fg: '#B91C1C', bd: '#FECACA' };
    }
    return { label, bg: '#FFFBEB', fg: '#B45309', bd: '#FDE68A' };
  }

  function platformStyle(platform) {
    const p = String(platform || '').toLowerCase();
    if (p === 'ozon') return { label: 'Ozon', bg: '#EFF6FF', fg: '#0369A1', bd: '#BAE6FD' };
    if (p === 'wb') return { label: 'WB', bg: '#F5F3FF', fg: '#6D28D9', bd: '#DDD6FE' };
    if (p === 'kaspi') return { label: 'Kaspi', bg: '#FEF2F2', fg: '#B91C1C', bd: '#FECACA' };
    return { label: platformName(platform), bg: '#F1F5F9', fg: '#334155', bd: '#CBD5E1' };
  }

  function drawPill(ctx, x, y, text, style, fontSize = 11.5) {
    ctx.save();
    ctx.font = `600 ${fontSize}px ${SANS_FONT}`;
    const textW = ctx.measureText(text).width;
    const pw = textW + 14;
    const ph = 22;
    roundRect(ctx, x, y - ph / 2, pw, ph, 6);
    ctx.fillStyle = style.bg;
    ctx.fill();
    if (style.bd) {
      ctx.strokeStyle = style.bd;
      ctx.lineWidth = 1;
      ctx.stroke();
    }
    ctx.fillStyle = style.fg;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(text, x + 7, y + 0.5);
    ctx.restore();
    return pw;
  }

  function collectFilterChips(data) {
    const basisLabel = data.basis === 'financial' ? '财务实际' : '经营预估';
    const groupSelect = $('#dashGroup');
    const groupLabel = groupSelect?.options[groupSelect.selectedIndex]?.textContent?.trim() || '按SKU';
    const storeLabel = $('#dashAccountSummary')?.textContent?.trim() || '全部店铺';
    const operatorLabel = $('#dashOperatorSummary')?.textContent?.trim() || '全部运营';
    const salesOnly = $('#dashSalesOnly')?.checked;
    const search = ($('#dashSearch')?.value || '').trim();
    const dateRange = data.start === data.end ? data.start : `${data.start} 至 ${data.end}`;

    const chips = [
      `日期：${dateRange}`,
      `口径：${basisLabel}`,
      `运营：${operatorLabel}`,
      `店铺：${storeLabel}`,
      `汇总：${groupLabel}`,
    ];
    if (salesOnly) chips.push('仅看有销量');
    if (search) chips.push(`搜索：${search}`);
    return { chips, basisLabel, operatorLabel, dateRange };
  }

  function collectKpiItems(data) {
    const totals = data.totals_by_currency || {};
    const entries = Object.entries(totals);
    const cny = data.totals_cny;
    const basis = data.basis || 'estimated';
    const isFinancial = basis === 'financial';
    const combined = { units: 0, orders: 0, profitCny: 0 };
    const profitAvailable = entries.length > 0 && entries.some(([, v]) => v.profit_cny != null);
    entries.forEach(([, v]) => {
      combined.units += Number(v.units || 0);
      combined.orders += Number(v.orders || 0);
      combined.profitCny += Number(v.profit_cny || 0);
    });
    const rawSales = entries.map(([c, v]) => money(v.sales, c)).join(' / ') || '0';
    const rawAds = entries.map(([c, v]) => money(v.ad_spend, c)).join(' / ') || '0';
    const salesVal = cny && cny.sales != null ? money(cny.sales, 'CNY') : rawSales;
    const adsVal = cny && cny.ad_spend != null ? money(cny.ad_spend, 'CNY') : rawAds;
    const profitNum = cny && cny.profit_cny != null ? Number(cny.profit_cny) : (profitAvailable ? combined.profitCny : null);
    const profitVal = profitNum != null ? money(profitNum, 'CNY') : '—';

    const salesSub = cny && cny.sales != null && entries.length > 1
      ? `按生效汇率折合（${rawSales}）`
      : '按生效汇率折合人民币';
    const adsSub = isFinancial
      ? '已含在平台结算费用内'
      : (cny && cny.ad_spend != null && entries.length > 1 ? `折合（${rawAds}）` : '全平台推广花费');
    const profitSub = isFinancial
      ? `完整 ${data.settled_rows || 0} 项 / 待核对 ${data.unsettled_rows || 0} 项`
      : '按历史生效汇率换算';

    return [
      { label: isFinancial ? '实际净销量' : '销量', value: number(combined.units), sub: isFinancial ? '财务实际净销量' : '件', tone: 'neutral' },
      { label: isFinancial ? '实际销售额（人民币）' : '销售额（人民币）', value: salesVal, sub: salesSub, tone: 'neutral' },
      { label: '推广费（人民币）', value: adsVal, sub: adsSub, tone: 'neutral' },
      {
        label: isFinancial ? '财务实际利润（人民币）' : '经营利润（人民币）',
        value: profitVal,
        sub: profitSub,
        tone: profitNum == null ? 'neutral' : profitNum > 0.005 ? 'good' : profitNum < -0.005 ? 'bad' : 'neutral',
      },
    ];
  }

  function buildTableModel(data) {
    const basis = data.basis || 'estimated';
    const metrics = visibleMetrics(basis);
    const feeColumn = basis === 'financial';
    const metricLabel = (k) =>
      basis === 'financial' && k === 'units'
        ? '实际销量'
        : basis === 'financial' && k === 'sales'
          ? '实际销售额'
          : basis === 'financial' && k === 'profit'
            ? '财务利润(CNY)'
            : k === 'profit'
              ? '利润(CNY)'
              : metricDefs[k].label;

    const rows = sortedDashboardRows(data.rows || [], basis);
    const columns = [
      { key: 'platform', label: '平台', align: 'left', minW: 72, maxW: 86 },
      { key: 'store_name', label: '店铺', align: 'left', minW: 112, maxW: 158 },
      { key: 'chinese_name', label: '商品中文名', align: 'left', minW: 130, maxW: 200 },
      { key: 'sku', label: 'SKU / 平台商品名', align: 'left', minW: 168, maxW: 230 },
      ...metrics.map((k) => ({
        key: k,
        label: metricLabel(k),
        align: 'right',
        isMetric: true,
        minW: k === 'units' || k === 'orders' || k === 'profit_rate' ? 76 : 110,
        maxW: 146,
      })),
      ...(feeColumn
        ? [{ key: 'fee_gap', label: '费用差异', align: 'right', minW: 110, maxW: 140 }]
        : []),
      { key: 'status', label: '状态', align: 'center', minW: 88, maxW: 102 },
    ];

    const bodyRows = rows.map((r) => {
      const cells = {
        platform: platformStyle(r.platform),
        store_name: String(r.store_name || '—'),
        chinese_name: String(r.chinese_name || '—'),
        sku: { main: String(r.platform_sku || '—'), sub: String(r.name || '') },
        status: statusTextAndStyle(dashboardStatus(r)),
      };
      metrics.forEach((k) => {
        const val = metricDefs[k].render(r);
        let tone = 'neutral';
        if (k === 'profit' && r.profit_cny != null) {
          tone = Number(r.profit_cny) > 0.005 ? 'good' : Number(r.profit_cny) < -0.005 ? 'bad' : 'neutral';
        } else if (k === 'profit_rate' && r.profit_rate != null) {
          tone = Number(r.profit_rate) > 0.005 ? 'good' : Number(r.profit_rate) < -0.005 ? 'bad' : 'neutral';
        }
        cells[k] = { text: val, tone };
      });
      if (feeColumn) {
        const c = r.fee_comparison;
        if (c && c.status === 'complete') {
          cells.fee_gap = {
            text: signed(c.gap_pp, 'pp'),
            tone: c.gap_pp > 0.01 ? 'bad' : c.gap_pp < -0.01 ? 'good' : 'neutral',
          };
        } else {
          cells.fee_gap = { text: '—', tone: 'neutral' };
        }
      }
      return cells;
    });

    const totalRows = [];
    const totalsCny = data.totals_cny;
    const totals = data.totals_by_currency || {};
    if (rows.length || (totalsCny && totalsCny.hidden_zero_sales_cost_rows)) {
      if (totalsCny) {
        const hiddenCount = Number(totalsCny.hidden_zero_sales_cost_rows || 0);
        const label = hiddenCount > 0
          ? `汇总（折合人民币 · 含 ${hiddenCount} 个无销量商品费用）`
          : '汇总（折合人民币）';
        const summary = { ...totalsCny, sales_currency: 'CNY', ad_currency: 'CNY', profit_currency: 'CNY' };
        const tCells = {};
        metrics.forEach((k) => {
          const val = metricDefs[k].render(summary);
          let tone = 'neutral';
          if (k === 'profit' && summary.profit_cny != null) {
            tone = Number(summary.profit_cny) > 0.005 ? 'good' : Number(summary.profit_cny) < -0.005 ? 'bad' : 'neutral';
          } else if (k === 'profit_rate' && summary.profit_rate != null) {
            tone = Number(summary.profit_rate) > 0.005 ? 'good' : Number(summary.profit_rate) < -0.005 ? 'bad' : 'neutral';
          }
          tCells[k] = { text: val, tone };
        });
        if (feeColumn) tCells.fee_gap = { text: '按SKU查看', tone: 'neutral' };
        totalRows.push({ label, cells: tCells });
      } else {
        Object.entries(totals).forEach(([currency, total]) => {
          const unitCostBase = basis === 'financial' ? total.fixed_cost : total.total_cost;
          const summary = {
            ...total,
            sales_currency: currency,
            ad_currency: currency,
            profit_currency: currency,
            unit_cost: total.units ? unitCostBase / total.units : null,
            profit_rate: total.sales && total.profit_cny_complete !== false ? (total.profit / total.sales) * 100 : null,
          };
          const tCells = {};
          metrics.forEach((k) => {
            const val = metricDefs[k].render(summary);
            let tone = 'neutral';
            if (k === 'profit' && summary.profit_cny != null) {
              tone = Number(summary.profit_cny) > 0.005 ? 'good' : Number(summary.profit_cny) < -0.005 ? 'bad' : 'neutral';
            } else if (k === 'profit_rate' && summary.profit_rate != null) {
              tone = Number(summary.profit_rate) > 0.005 ? 'good' : Number(summary.profit_rate) < -0.005 ? 'bad' : 'neutral';
            }
            tCells[k] = { text: val, tone };
          });
          if (feeColumn) tCells.fee_gap = { text: '按SKU查看', tone: 'neutral' };
          totalRows.push({ label: `汇总（${currency}）`, cells: tCells });
        });
      }
    }

    return { columns, bodyRows, totalRows };
  }

  function renderDashboardReportCanvas(data) {
    const measureCanvas = document.createElement('canvas');
    const mctx = measureCanvas.getContext('2d');

    const { chips, basisLabel, operatorLabel, dateRange } = collectFilterChips(data);
    const kpis = collectKpiItems(data);
    const { columns, bodyRows, totalRows } = buildTableModel(data);

    // Compute clean column widths based on actual content
    columns.forEach((col) => {
      mctx.font = `600 12px ${SANS_FONT}`;
      let w = mctx.measureText(col.label).width + 24;
      bodyRows.forEach((row) => {
        const cell = row[col.key];
        if (col.key === 'platform') {
          mctx.font = `600 11.5px ${SANS_FONT}`;
          w = Math.max(w, mctx.measureText(cell.label).width + 28);
        } else if (col.key === 'status') {
          mctx.font = `600 11.5px ${SANS_FONT}`;
          w = Math.max(w, mctx.measureText(cell.label).width + 26);
        } else if (col.key === 'sku') {
          mctx.font = `600 12.5px ${MONO_FONT}`;
          w = Math.max(w, mctx.measureText(cell.main).width + 24);
        } else if (col.isMetric || col.key === 'fee_gap') {
          mctx.font = `600 12.5px ${MONO_FONT}`;
          w = Math.max(w, mctx.measureText(cell.text).width + 22);
        } else {
          mctx.font = col.key === 'chinese_name' ? `600 13px ${SANS_FONT}` : `500 12.5px ${SANS_FONT}`;
          w = Math.max(w, mctx.measureText(String(cell)).width + 22);
        }
      });
      totalRows.forEach((tr) => {
        const cell = tr.cells[col.key];
        if (cell) {
          mctx.font = `700 12.5px ${MONO_FONT}`;
          w = Math.max(w, mctx.measureText(cell.text).width + 22);
        }
      });
      col.width = Math.round(Math.max(col.minW, Math.min(col.maxW, w)));
    });

    const outerPad = 24;
    const cardPadX = 28;
    const tableW = Math.max(1120, columns.reduce((s, c) => s + c.width, 0));
    const currentSum = columns.reduce((s, c) => s + c.width, 0);
    if (tableW > currentSum) {
      // Distribute extra width to chinese_name and sku
      const extra = tableW - currentSum;
      const cnCol = columns.find((c) => c.key === 'chinese_name');
      const skuCol = columns.find((c) => c.key === 'sku');
      if (cnCol && skuCol) {
        cnCol.width += Math.floor(extra * 0.45);
        skuCol.width += extra - Math.floor(extra * 0.45);
      }
    }

    const cardW = tableW + cardPadX * 2;
    const canvasW = cardW + outerPad * 2;

    // Layout filter chips into wrapped lines
    mctx.font = `500 12px ${SANS_FONT}`;
    const chipLines = [];
    let curLine = [];
    let curW = 0;
    const maxChipRowW = tableW;
    chips.forEach((chip) => {
      const cw = mctx.measureText(chip).width + 22;
      if (curLine.length && curW + cw + 8 > maxChipRowW) {
        chipLines.push(curLine);
        curLine = [{ text: chip, w: cw }];
        curW = cw;
      } else {
        curLine.push({ text: chip, w: cw });
        curW += (curLine.length > 1 ? 8 : 0) + cw;
      }
    });
    if (curLine.length) chipLines.push(curLine);

    // Compute vertical layout
    const headerH = 66 + chipLines.length * 32 + 12;
    const kpiH = 92;
    const sectionTitleH = 44;
    const theadH = 40;
    const rowH = 48;
    const emptyH = 72;
    const bodyH = bodyRows.length ? bodyRows.length * rowH : emptyH;
    const totalH = totalRows.length * 44;
    const footerH = 44;

    const cardH = 4 + headerH + kpiH + 20 + sectionTitleH + theadH + bodyH + totalH + footerH;
    const canvasH = cardH + outerPad * 2;

    // Pick crisp DPR while staying safely within Chromium canvas limit (16384px)
    let dpr = 2;
    if (canvasH * dpr > 15800 || canvasW * dpr > 15800) {
      dpr = Math.max(1, Math.min(1.5, 15600 / Math.max(canvasH, canvasW)));
    }

    const canvas = document.createElement('canvas');
    canvas.width = Math.round(canvasW * dpr);
    canvas.height = Math.round(canvasH * dpr);
    const ctx = canvas.getContext('2d');
    ctx.scale(dpr, dpr);

    // 1. Background canvas
    ctx.fillStyle = '#EEF2F6';
    ctx.fillRect(0, 0, canvasW, canvasH);

    // 2. Main white report card
    const cx = outerPad;
    const cy = outerPad;
    ctx.save();
    roundRect(ctx, cx, cy, cardW, cardH, 16);
    ctx.fillStyle = '#FFFFFF';
    ctx.fill();
    ctx.strokeStyle = '#CBD5E1';
    ctx.lineWidth = 1;
    ctx.stroke();
    ctx.clip();

    // Top 4px Stitch accent stripe
    const grad = ctx.createLinearGradient(cx, cy, cx + cardW, cy);
    grad.addColorStop(0, '#0284C7');
    grad.addColorStop(0.65, '#0EA5E9');
    grad.addColorStop(1, '#059669');
    ctx.fillStyle = grad;
    ctx.fillRect(cx, cy, cardW, 4);

    // 3. Header Title + Meta + Filter Chips
    let y = cy + 28;
    const leftX = cx + cardPadX;
    const rightX = cx + cardW - cardPadX;

    ctx.fillStyle = '#0284C7';
    ctx.font = `700 11px ${MONO_FONT}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'top';
    ctx.fillText('QUANJUDA ERP · RANGE PERFORMANCE REPORT', leftX, y);

    const nowText = `生成时间：${new Date().toLocaleString('zh-CN', { hour12: false }).replace(/\//g, '-')}`;
    ctx.fillStyle = '#64748B';
    ctx.font = `500 12px ${MONO_FONT}`;
    ctx.textAlign = 'right';
    ctx.fillText(nowText, rightX, y);

    y += 18;
    const title = data.basis === 'financial' ? '财务实际利润汇总' : '经营总览 · 商品表现汇总';
    ctx.fillStyle = '#0F172A';
    ctx.font = `700 22px ${SANS_FONT}`;
    ctx.textAlign = 'left';
    ctx.fillText(title, leftX, y);

    ctx.fillStyle = '#475569';
    ctx.font = `600 13px ${SANS_FONT}`;
    ctx.textAlign = 'right';
    ctx.fillText(`共 ${bodyRows.length} 个商品`, rightX, y + 6);

    y += 38;
    chipLines.forEach((line) => {
      let chipX = leftX;
      line.forEach((chip) => {
        roundRect(ctx, chipX, y, chip.w, 24, 6);
        ctx.fillStyle = '#F1F5F9';
        ctx.fill();
        ctx.strokeStyle = '#E2E8F0';
        ctx.lineWidth = 1;
        ctx.stroke();
        ctx.fillStyle = '#334155';
        ctx.font = `500 12px ${SANS_FONT}`;
        ctx.textAlign = 'left';
        ctx.textBaseline = 'middle';
        ctx.fillText(chip.text, chipX + 11, y + 12.5);
        chipX += chip.w + 8;
      });
      y += 32;
    });

    y += 8;

    // 4. 4 KPI Cards
    const kpiGap = 14;
    const kpiCardW = (tableW - kpiGap * 3) / 4;
    kpis.forEach((kpi, idx) => {
      const kx = leftX + idx * (kpiCardW + kpiGap);
      roundRect(ctx, kx, y, kpiCardW, kpiH, 10);
      ctx.fillStyle = idx === 3 ? '#F8FAFC' : '#F8FAFC';
      ctx.fill();
      ctx.strokeStyle = idx === 3 && kpi.tone === 'good' ? '#A7F3D0' : idx === 3 && kpi.tone === 'bad' ? '#FECACA' : '#E2E8F0';
      ctx.lineWidth = 1;
      ctx.stroke();

      ctx.textAlign = 'left';
      ctx.textBaseline = 'top';
      ctx.fillStyle = '#64748B';
      ctx.font = `600 12px ${SANS_FONT}`;
      ctx.fillText(kpi.label, kx + 16, y + 14);

      ctx.fillStyle = kpi.tone === 'good' ? '#059669' : kpi.tone === 'bad' ? '#DC2626' : '#0F172A';
      ctx.font = `700 22px ${MONO_FONT}`;
      ctx.fillText(truncateText(ctx, kpi.value, kpiCardW - 32), kx + 16, y + 36);

      ctx.fillStyle = '#64748B';
      ctx.font = `400 11px ${SANS_FONT}`;
      ctx.fillText(truncateText(ctx, kpi.sub, kpiCardW - 32), kx + 16, y + 68);
    });

    y += kpiH + 20;

    // 5. Section Heading
    ctx.fillStyle = '#0F172A';
    ctx.font = `700 15px ${SANS_FONT}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(data.basis === 'financial' ? '财务利润明细' : '商品表现汇总', leftX, y + 16);

    const sort = state.dashboardSort[data.basis || 'estimated'];
    if (sort && sort.key) {
      const sortCol = columns.find((c) => c.key === sort.key);
      if (sortCol) {
        ctx.fillStyle = '#64748B';
        ctx.font = `500 12px ${SANS_FONT}`;
        ctx.textAlign = 'right';
        ctx.fillText(`排序：${sortCol.label} ${sort.direction === 'desc' ? '降序 ↓' : '升序 ↑'}`, rightX, y + 16);
      }
    }
    y += sectionTitleH;

    // 6. Table Header
    roundRect(ctx, leftX, y, tableW, theadH, 8);
    ctx.fillStyle = '#F1F5F9';
    ctx.fill();
    ctx.strokeStyle = '#CBD5E1';
    ctx.lineWidth = 1;
    ctx.stroke();

    let colX = leftX;
    columns.forEach((col) => {
      ctx.fillStyle = '#334155';
      ctx.font = `700 12px ${SANS_FONT}`;
      ctx.textBaseline = 'middle';
      if (col.align === 'right') {
        ctx.textAlign = 'right';
        ctx.fillText(col.label, colX + col.width - 10, y + theadH / 2 + 0.5);
      } else if (col.align === 'center') {
        ctx.textAlign = 'center';
        ctx.fillText(col.label, colX + col.width / 2, y + theadH / 2 + 0.5);
      } else {
        ctx.textAlign = 'left';
        ctx.fillText(col.label, colX + 10, y + theadH / 2 + 0.5);
      }
      colX += col.width;
    });
    y += theadH;

    // 7. Table Body Rows
    if (!bodyRows.length) {
      ctx.fillStyle = '#64748B';
      ctx.font = `500 13px ${SANS_FONT}`;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText('当前筛选范围暂无商品数据', leftX + tableW / 2, y + emptyH / 2);
      y += emptyH;
    } else {
      bodyRows.forEach((row, idx) => {
        if (idx % 2 === 1) {
          ctx.fillStyle = '#F8FAFC';
          ctx.fillRect(leftX, y, tableW, rowH);
        }
        ctx.strokeStyle = '#E2E8F0';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(leftX, y + rowH);
        ctx.lineTo(leftX + tableW, y + rowH);
        ctx.stroke();

        let rx = leftX;
        const midY = y + rowH / 2;
        columns.forEach((col) => {
          const cell = row[col.key];
          if (col.key === 'platform') {
            drawPill(ctx, rx + 10, midY, cell.label, cell, 11.5);
          } else if (col.key === 'status') {
            ctx.font = `600 11.5px ${SANS_FONT}`;
            const pw = ctx.measureText(cell.label).width + 14;
            drawPill(ctx, rx + (col.width - pw) / 2, midY, cell.label, cell, 11.5);
          } else if (col.key === 'sku') {
            ctx.textAlign = 'left';
            ctx.textBaseline = 'middle';
            ctx.fillStyle = '#0F172A';
            ctx.font = `600 12.5px ${MONO_FONT}`;
            if (cell.sub) {
              ctx.fillText(truncateText(ctx, cell.main, col.width - 18), rx + 10, y + 17);
              ctx.fillStyle = '#64748B';
              ctx.font = `400 11px ${SANS_FONT}`;
              ctx.fillText(truncateText(ctx, cell.sub, col.width - 18), rx + 10, y + 34);
            } else {
              ctx.fillText(truncateText(ctx, cell.main, col.width - 18), rx + 10, midY);
            }
          } else if (col.key === 'chinese_name') {
            ctx.textAlign = 'left';
            ctx.textBaseline = 'middle';
            ctx.fillStyle = '#0F172A';
            ctx.font = `600 13px ${SANS_FONT}`;
            ctx.fillText(truncateText(ctx, cell, col.width - 18), rx + 10, midY);
          } else if (col.key === 'store_name') {
            ctx.textAlign = 'left';
            ctx.textBaseline = 'middle';
            ctx.fillStyle = '#334155';
            ctx.font = `500 12.5px ${SANS_FONT}`;
            ctx.fillText(truncateText(ctx, cell, col.width - 18), rx + 10, midY);
          } else {
            // Metric or fee_gap
            ctx.textAlign = 'right';
            ctx.textBaseline = 'middle';
            ctx.fillStyle = cell.tone === 'good' ? '#059669' : cell.tone === 'bad' ? '#DC2626' : '#0F172A';
            const boldMetric = col.key === 'profit' || col.key === 'profit_rate' || col.key === 'units';
            ctx.font = `${boldMetric ? '700' : '500'} 12.5px ${MONO_FONT}`;
            ctx.fillText(truncateText(ctx, cell.text, col.width - 16), rx + col.width - 10, midY);
          }
          rx += col.width;
        });
        y += rowH;
      });
    }

    // 8. Total Summary Row(s)
    totalRows.forEach((tr) => {
      const th = 44;
      ctx.fillStyle = '#EFF6FF';
      ctx.fillRect(leftX, y, tableW, th);
      ctx.strokeStyle = '#0284C7';
      ctx.lineWidth = 1.5;
      ctx.beginPath();
      ctx.moveTo(leftX, y);
      ctx.lineTo(leftX + tableW, y);
      ctx.stroke();

      const labelSpanW = columns.slice(0, 4).reduce((s, c) => s + c.width, 0);
      ctx.fillStyle = '#0369A1';
      ctx.font = `700 13px ${SANS_FONT}`;
      ctx.textAlign = 'left';
      ctx.textBaseline = 'middle';
      ctx.fillText(truncateText(ctx, tr.label, labelSpanW - 18), leftX + 10, y + th / 2);

      let tx = leftX + labelSpanW;
      columns.slice(4).forEach((col) => {
        if (col.key === 'status') {
          ctx.fillStyle = '#0369A1';
          ctx.font = `700 12px ${SANS_FONT}`;
          ctx.textAlign = 'center';
          ctx.fillText('汇总', tx + col.width / 2, y + th / 2);
        } else {
          const cell = tr.cells[col.key];
          if (cell) {
            ctx.fillStyle = cell.tone === 'good' ? '#059669' : cell.tone === 'bad' ? '#DC2626' : '#0F172A';
            ctx.font = `700 12.5px ${MONO_FONT}`;
            ctx.textAlign = 'right';
            ctx.fillText(truncateText(ctx, cell.text, col.width - 16), tx + col.width - 10, y + th / 2);
          }
        }
        tx += col.width;
      });
      y += th;
    });

    // 9. Footer
    ctx.fillStyle = '#94A3B8';
    ctx.font = `500 11.5px ${SANS_FONT}`;
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText('全聚达跨境 ERP · 经营总览自动汇总图', leftX, y + footerH / 2);
    ctx.textAlign = 'right';
    ctx.fillText(`${basisLabel} | ${dateRange}`, rightX, y + footerH / 2);

    ctx.restore();

    const safeOperator = operatorLabel.replace(/[\\/:*?"<>|\s]+/g, '');
    const safeDate = dateRange.replace(/\s+至\s+/g, '_');
    const filename = `${basisLabel}_${safeOperator}_${safeDate}.png`;

    return { canvas, filename, logicalW: canvasW, logicalH: canvasH };
  }

  function releaseExportUrl() {
    if (currentExportUrl) {
      URL.revokeObjectURL(currentExportUrl);
      currentExportUrl = null;
    }
    currentExportBlob = null;
  }

  async function openDashboardImageExport() {
    const data = state.dashboardData;
    if (!data) {
      toast('经营总览数据尚未加载完成，请稍后再试', true);
      return;
    }
    const btn = $('#exportDashboardImage');
    if (btn) {
      btn.disabled = true;
      btn.textContent = '生成中…';
    }
    try {
      const { canvas, filename, logicalW, logicalH } = renderDashboardReportCanvas(data);
      const blob = await new Promise((resolve, reject) => {
        canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('生成图片失败'))), 'image/png');
      });
      releaseExportUrl();
      currentExportBlob = blob;
      currentExportFilename = filename;
      currentExportUrl = URL.createObjectURL(blob);

      const previewImg = $('#exportImagePreview');
      const metaEl = $('#exportImageMeta');
      if (previewImg) previewImg.src = currentExportUrl;
      if (metaEl) {
        const kb = Math.round(blob.size / 1024);
        metaEl.textContent = `已按当前筛选条件与排序生成 · ${canvas.width}×${canvas.height} 高清 PNG（约 ${kb} KB）`;
      }
      $('#exportImageDialog')?.showModal();
    } catch (err) {
      toast(err.message || '生成汇总图片失败', true);
    } finally {
      if (btn) {
        btn.disabled = false;
        btn.textContent = '导出汇总图片';
      }
    }
  }

  async function copyExportImage() {
    if (!currentExportBlob) return;
    if (!navigator.clipboard || typeof window.ClipboardItem === 'undefined') {
      toast('当前浏览器不支持一键复制图片，请点击「下载 PNG」保存后发送', true);
      return;
    }
    try {
      await navigator.clipboard.write([new ClipboardItem({ 'image/png': currentExportBlob })]);
      toast('汇总图片已复制到剪贴板，可直接 Ctrl+V 粘贴发给别人');
    } catch (err) {
      toast('复制受限，请直接点击「下载 PNG」或在预览图上右键复制图片', true);
    }
  }

  function downloadExportImage() {
    if (!currentExportUrl) return;
    const a = document.createElement('a');
    a.href = currentExportUrl;
    a.download = currentExportFilename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    toast(`已保存：${currentExportFilename}`);
  }

  document.addEventListener('DOMContentLoaded', () => {
    const exportBtn = $('#exportDashboardImage');
    if (exportBtn) exportBtn.onclick = openDashboardImageExport;
    const copyBtn = $('#copyExportImage');
    if (copyBtn) copyBtn.onclick = copyExportImage;
    const downloadBtn = $('#downloadExportImage');
    if (downloadBtn) downloadBtn.onclick = downloadExportImage;
    const dialog = $('#exportImageDialog');
    if (dialog) {
      dialog.addEventListener('close', () => {
        // Keep preview cleared when closed to free memory
        const previewImg = $('#exportImagePreview');
        if (previewImg) previewImg.removeAttribute('src');
        releaseExportUrl();
      });
    }
  });
})();
