(() => {
  const csState = {
    status: 'pending_review',
    configPayload: null,
    items: [],
    counts: {},
  };

  const categoryLabels = {
    auto_praise: ['好评感谢', 'good'],
    auto_general: ['常规互动', 'good'],
    pending_spec: ['尺寸/用途待定', 'warn'],
    pending_risk: ['售后/风险待定', 'bad'],
  };

  const replySourceLabels = {
    template: '本地4-5星模板自动回',
    ai_auto: 'Gemini AI 自动回',
    manual: '人工确认回复',
  };

  function updateInteractionsBadge(count) {
    const el = $('#navInteractionsBadge');
    if (!el) return;
    const n = Number(count || 0);
    el.textContent = n > 99 ? '99+' : String(n);
    el.hidden = n <= 0;
  }

  function renderCsKpis() {
    const counts = csState.counts || {};
    const payload = csState.configPayload || {};
    const cfg = payload.config || {};
    const lastSync = cfg.last_sync_at
      ? String(cfg.last_sync_at).replace('T', ' ').slice(0, 16)
      : '尚未抓取';
    const modeText = cfg.dry_run !== false ? '试运行（仅分类起草）' : '已开启自动发送';
    const geminiText = payload.gemini_configured ? `Gemini 已配置 · ${cfg.model || 'gemini-2.5-flash'}` : '未配置 Gemini Key';
    $('#csKpis').innerHTML = [
      ['待定需人工处理', number(counts.pending_review || 0), '涉及具体尺寸参数或售后争议'],
      ['AI 已自动回复', number(counts.auto_replied || 0), '4-5星评价与常规提问直回'],
      ['已人工回复', number(counts.manual_replied || 0), '经运营核对后发回平台'],
      ['自动调度状态', cfg.enabled !== false ? `每 ${cfg.interval_minutes || 60} 分钟` : '已暂停', `${modeText} · ${geminiText} · 上次 ${lastSync}`],
    ]
      .map((x) => `<div class="kpi"><small>${x[0]}</small><strong>${x[1]}</strong><em>${e(x[2])}</em></div>`)
      .join('');
    $('#csModeHint').textContent =
      cfg.dry_run !== false
        ? '当前为【试运行模式】：只抓取、分类并生成草稿，暂不自动发回平台（可在「AI 与规则设置」关闭试运行）'
        : '自动回复已生效：满足规则的评价/提问将按以下各店铺开关自动发送';
  }

  function renderStorePolicies() {
    const payload = csState.configPayload;
    if (!payload) return;
    const stores = payload.stores || [];
    const filterEl = $('#csAccountFilter');
    const prevVal = filterEl ? filterEl.value : '';
    if (filterEl) {
      filterEl.innerHTML =
        '<option value="">全部店铺</option>' +
        stores.map((s) => `<option value="${s.account_id}">${platformName(s.platform)} · ${e(s.store_name)}</option>`).join('');
      if ([...filterEl.options].some((o) => o.value === prevVal)) filterEl.value = prevVal;
    }

    $('#csStorePolicies').innerHTML = stores.length
      ? stores
          .map(
            (s) => `
        <article class="cs-store-card" data-account-id="${s.account_id}">
          <div class="cs-store-head">
            <strong>${e(s.store_name)}</strong>
            <span class="platform ${e(s.platform)}">${platformName(s.platform)}</span>
          </div>
          <div class="cs-store-switches">
            <label class="cs-store-switch">
              <span>每小时自动抓取</span>
              <input class="toggle cs-policy-toggle" type="checkbox" data-account-id="${s.account_id}" data-field="fetch_enabled" ${s.fetch_enabled ? 'checked' : ''}>
            </label>
            <label class="cs-store-switch">
              <span>4-5星评价自动回复</span>
              <input class="toggle cs-policy-toggle" type="checkbox" data-account-id="${s.account_id}" data-field="auto_reply_reviews" ${s.auto_reply_reviews ? 'checked' : ''}>
            </label>
            <label class="cs-store-switch">
              <span>非具体参数提问自动回复</span>
              <input class="toggle cs-policy-toggle" type="checkbox" data-account-id="${s.account_id}" data-field="auto_reply_questions" ${s.auto_reply_questions ? 'checked' : ''}>
            </label>
          </div>
        </article>`
          )
          .join('')
      : '<div class="empty">暂无支持评价/提问抓取的 WB 或 Ozon 店铺</div>';

    $$('.cs-policy-toggle').forEach((input) => {
      input.onchange = async () => {
        const accountId = input.dataset.accountId;
        const card = input.closest('.cs-store-card');
        const policy = {
          fetch_enabled: card.querySelector('[data-field="fetch_enabled"]').checked,
          auto_reply_reviews: card.querySelector('[data-field="auto_reply_reviews"]').checked,
          auto_reply_questions: card.querySelector('[data-field="auto_reply_questions"]').checked,
        };
        try {
          csState.configPayload = await api('/api/interactions/config', {
            method: 'PATCH',
            body: JSON.stringify({ store_policies: { [accountId]: policy } }),
          });
          renderCsKpis();
          toast('店铺自动回复开关已保存');
        } catch (err) {
          input.checked = !input.checked;
          toast(err.message, true);
        }
      };
    });
  }

  function renderInteractionsList() {
    const counts = csState.counts || {};
    $('#csCountPending').textContent = counts.pending_review || 0;
    $('#csCountAuto').textContent = counts.auto_replied || 0;
    $('#csCountManual').textContent = counts.manual_replied || 0;
    $('#csCountAll').textContent = counts.all || 0;
    updateInteractionsBadge(counts.pending_review || 0);

    const items = csState.items || [];
    if (!items.length) {
      $('#interactionList').innerHTML =
        '<div class="panel"><div class="empty">当前筛选条件下暂无评价或提问记录；可点击右上角「立即抓取并分类」拉取最新消息。</div></div>';
      return;
    }

    $('#interactionList').innerHTML = items
      .map((item) => {
        const isReview = item.item_type === 'review';
        const typeTag = isReview
          ? `<span class="badge good">评价${item.rating ? ' ' + '★'.repeat(item.rating) : ''}</span>`
          : '<span class="badge warn">买家提问</span>';
        const [catText, catCls] = categoryLabels[item.ai_category] || [item.ai_category || '未分类', 'warn'];
        const confText = item.ai_confidence != null ? ` · 置信度 ${Math.round(item.ai_confidence * 100)}%` : '';
        const timeStr = (item.created_at_platform || item.fetched_at || '').replace('T', ' ').slice(0, 16);
        const productTitle = item.chinese_name
          ? `<strong>${e(item.chinese_name)}</strong> (${e(item.platform_sku || item.external_product_id || '')})`
          : `<strong>${e(item.platform_sku || item.external_product_id || '未匹配SKU')}</strong> ${e(item.product_name || '')}`;
        const textBlocks = [];
        if (item.original_text) textBlocks.push(`<p>${e(item.original_text)}</p>`);
        if (item.pros_text) textBlocks.push(`<p><strong>优点：</strong>${e(item.pros_text)}</p>`);
        if (item.cons_text) textBlocks.push(`<p><strong>缺点：</strong>${e(item.cons_text)}</p>`);
        if (!textBlocks.length) textBlocks.push('<p class="subtle">（无文字内容）</p>');

        const editable = item.status === 'pending_review' || item.status === 'new' || item.status === 'failed';
        const buyerZhLabel = isReview ? '评价中文翻译' : '提问中文翻译';
        const buyerZhHtml = item.zh_translation
          ? `<div class="interaction-zh"><strong>${buyerZhLabel}：</strong>${e(item.zh_translation)}</div>`
          : `<div class="interaction-zh interaction-zh-empty"><span>暂无${buyerZhLabel}</span><button type="button" class="text-btn cs-translate-zh-btn" data-id="${item.id}" data-mode="buyer">翻译为中文</button></div>`;
        const draftRu = item.ai_draft_ru || '';
        const draftZh = item.ai_draft_zh || item.reply_zh || '';
        const sentZh = item.reply_zh || item.ai_draft_zh || '';
        const rightHtml = editable
          ? `
          <div class="interaction-reply">
            <label>中文答复（输入后点翻译自动生成地道俄语）
              <div class="cs-translate-row">
                <input type="text" class="cs-zh-input" data-id="${item.id}" placeholder="例如：外径92×55cm，承重15kg，0-6个月适用" value="${e(draftZh)}">
                <button type="button" class="secondary cs-translate-btn" data-id="${item.id}">译为俄语</button>
              </div>
            </label>
            <div class="cs-ru-group">
              <div class="cs-label-row">
                <span class="cs-field-label">最终发送给买家的俄语回复（可直接修改）</span>
                <button type="button" class="text-btn cs-translate-zh-btn" data-id="${item.id}" data-mode="reply">译为中文</button>
              </div>
              <textarea rows="3" class="cs-ru-input" data-id="${item.id}" data-translated-ru="${e(draftRu)}" placeholder="请输入或由 AI 生成俄语回复…">${e(draftRu)}</textarea>
            </div>
            <div class="interaction-reply-zh" data-id="${item.id}">${
              draftZh
                ? `<strong>回复中文翻译：</strong><span>${e(draftZh)}</span>`
                : '<span class="subtle">回复中文翻译：生成或填写俄语回复后显示</span>'
            }</div>
            <div class="interaction-actions">
              <button type="button" class="secondary cs-ignore-btn" data-id="${item.id}">忽略</button>
              <button type="button" class="primary cs-send-btn" data-id="${item.id}">确认发送到平台</button>
            </div>
          </div>`
          : `
          <div class="interaction-reply">
            <div class="interaction-meta">
              <span class="badge ${item.status === 'ignored' ? 'warn' : 'good'}">${
                item.status === 'ignored'
                  ? '已忽略'
                  : replySourceLabels[item.reply_source] || '已回复'
              }</span>
              <span class="interaction-time">${e((item.replied_at || item.updated_at || '').replace('T', ' ').slice(0, 16))}</span>
            </div>
            <div class="interaction-sent-box">
              <p>${e(item.reply_text || '（无回复内容）')}</p>
              ${
                item.reply_text
                  ? sentZh
                    ? `<div class="interaction-zh"><strong>回复中文翻译：</strong>${e(sentZh)}</div>`
                    : `<div class="interaction-zh interaction-zh-empty"><span>暂无回复中文翻译</span><button type="button" class="text-btn cs-translate-zh-btn" data-id="${item.id}" data-mode="sent">翻译为中文</button></div>`
                  : ''
              }
            </div>
          </div>`;

        return `
        <article class="interaction-card" data-id="${item.id}">
          <div class="interaction-main">
            <div class="interaction-meta">
              <span class="platform ${e(item.platform)}">${platformName(item.platform)}</span>
              <strong>${e(item.store_name)}</strong>
              ${typeTag}
              <span class="badge ${catCls}">${e(catText)}</span>
              <span class="interaction-time">${e(timeStr)}</span>
            </div>
            <div class="interaction-product">商品：${productTitle}</div>
            <div class="interaction-quote">
              ${textBlocks.join('')}
              ${buyerZhHtml}
            </div>
            <div class="interaction-reason">分类说明：${e(item.ai_reason || '—')}${e(confText)}</div>
            ${item.last_error ? `<div class="interaction-error">${e(item.last_error)}</div>` : ''}
          </div>
          ${rightHtml}
        </article>`;
      })
      .join('');

    $$('.cs-translate-btn').forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        const card = btn.closest('.interaction-card');
        const zhInput = card.querySelector('.cs-zh-input');
        const ruInput = card.querySelector('.cs-ru-input');
        const replyZhBox = card.querySelector('.interaction-reply-zh');
        const zhText = (zhInput.value || '').trim();
        if (!zhText) return toast('请先输入要翻译的中文答复', true);
        btn.disabled = true;
        btn.textContent = '翻译中…';
        try {
          const res = await api(`/api/interactions/${id}/translate`, {
            method: 'POST',
            body: JSON.stringify({ zh_text: zhText }),
          });
          ruInput.value = res.reply_ru || '';
          ruInput.dataset.translatedRu = res.reply_ru || '';
          const replyZh = res.reply_zh || zhText;
          if (replyZhBox) {
            replyZhBox.innerHTML = `<strong>回复中文翻译：</strong><span>${e(replyZh)}</span>`;
            replyZhBox.dataset.replyZh = replyZh;
          }
          toast('已翻译为俄语客服回复，核对后点击发送即可');
        } catch (err) {
          toast(err.message, true);
        } finally {
          btn.disabled = false;
          btn.textContent = '译为俄语';
        }
      };
    });

    $$('.cs-translate-zh-btn').forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        const mode = btn.dataset.mode || 'buyer';
        const card = btn.closest('.interaction-card');
        const ruInput = card.querySelector('.cs-ru-input');
        const body = {};
        if (mode === 'reply' && ruInput) {
          const ruText = (ruInput.value || '').trim();
          if (!ruText) return toast('请先填写或生成俄语回复后再翻译', true);
          body.reply_text = ruText;
        }
        const originalText = btn.textContent;
        btn.disabled = true;
        btn.textContent = '翻译中…';
        try {
          const res = await api(`/api/interactions/${id}/translate-zh`, {
            method: 'POST',
            body: JSON.stringify(body),
          });
          if (mode === 'reply' && ruInput) {
            ruInput.dataset.translatedRu = (ruInput.value || '').trim();
            const replyZhBox = card.querySelector('.interaction-reply-zh');
            const zhInput = card.querySelector('.cs-zh-input');
            if (replyZhBox && res.reply_zh) {
              replyZhBox.innerHTML = `<strong>回复中文翻译：</strong><span>${e(res.reply_zh)}</span>`;
              replyZhBox.dataset.replyZh = res.reply_zh;
            }
            if (zhInput && res.reply_zh) zhInput.value = res.reply_zh;
            toast('俄语回复已翻译为中文');
          } else {
            await loadInteractionsList();
            toast('中文翻译已更新');
          }
        } catch (err) {
          toast(err.message, true);
          btn.disabled = false;
          btn.textContent = originalText;
        }
      };
    });

    $$('.cs-send-btn').forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        const card = btn.closest('.interaction-card');
        const ruInput = card.querySelector('.cs-ru-input');
        const replyZhBox = card.querySelector('.interaction-reply-zh');
        const text = (ruInput.value || '').trim();
        if (text.length < 2) return toast('请先填写回复内容', true);
        const translatedRu = (ruInput.dataset.translatedRu || '').trim();
        const cachedZh =
          replyZhBox?.dataset.replyZh ||
          replyZhBox?.querySelector('span')?.textContent?.trim() ||
          '';
        const payload = { reply_text: text };
        if (cachedZh && translatedRu && text === translatedRu) {
          payload.reply_zh = cachedZh;
        }
        btn.disabled = true;
        btn.textContent = '发送中…';
        try {
          await api(`/api/interactions/${id}/reply`, {
            method: 'POST',
            body: JSON.stringify(payload),
          });
          toast('回复已成功发送至平台');
          await loadInteractionsList();
          renderCsKpis();
        } catch (err) {
          toast(err.message, true);
          btn.disabled = false;
          btn.textContent = '确认发送到平台';
        }
      };
    });

    $$('.cs-ignore-btn').forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        try {
          await api(`/api/interactions/${id}/ignore`, { method: 'POST', body: '{}' });
          toast('已标记为忽略');
          await loadInteractionsList();
          renderCsKpis();
        } catch (err) {
          toast(err.message, true);
        }
      };
    });
  }

  async function loadInteractionsConfig() {
    csState.configPayload = await api('/api/interactions/config');
    renderStorePolicies();
    renderCsKpis();
  }

  async function loadInteractionsList() {
    const q = new URLSearchParams({
      status: csState.status,
      account_id: $('#csAccountFilter')?.value || '',
      item_type: $('#csTypeFilter')?.value || '',
      category: $('#csCategoryFilter')?.value || '',
      search: $('#csSearch')?.value || '',
    });
    const data = await api('/api/interactions?' + q);
    csState.items = data.items || [];
    csState.counts = data.counts || {};
    renderInteractionsList();
    renderCsKpis();
  }

  async function loadInteractionsPage() {
    await Promise.all([loadInteractionsConfig(), loadInteractionsList()]);
  }

  function openCsConfigDialog() {
    const payload = csState.configPayload || {};
    const cfg = payload.config || {};
    $('#csEnabled').checked = cfg.enabled !== false;
    $('#csDryRun').checked = cfg.dry_run !== false;
    $('#csFiveStarTemplate').checked = cfg.auto_template_5star_empty !== false;
    $('#csIntervalMinutes').value = cfg.interval_minutes || 60;
    $('#csMinConfidence').value = cfg.min_confidence ?? 0.85;
    $('#csModel').value = cfg.model || 'gemini-2.5-flash';
    $('#csProxyUrl').value = cfg.proxy_url || '';
    $('#csGeminiApiKey').value = '';
    $('#csGeminiKeyHint').textContent = payload.gemini_configured
      ? '当前状态：已通过 Windows DPAPI 加密保存 Gemini API Key；留空则保持不变。'
      : '当前状态：尚未配置 Gemini API Key。未配置时仍可抓取，所有消息将安全进入待定队列。';
    $('#csConfigDialog').showModal();
  }

  function bindInteractionsEvents() {
    if (!$('#page-interactions')) return;
    $('#openCsConfig').onclick = async () => {
      if (!csState.configPayload) await loadInteractionsConfig();
      openCsConfigDialog();
    };
    $('#csConfigForm').onsubmit = async (ev) => {
      ev.preventDefault();
      const body = {
        enabled: $('#csEnabled').checked,
        dry_run: $('#csDryRun').checked,
        auto_template_5star_empty: $('#csFiveStarTemplate').checked,
        interval_minutes: Number($('#csIntervalMinutes').value || 60),
        min_confidence: Number($('#csMinConfidence').value || 0.85),
        model: $('#csModel').value,
        proxy_url: $('#csProxyUrl').value.trim(),
      };
      const key = $('#csGeminiApiKey').value.trim();
      if (key) body.gemini_api_key = key;
      try {
        csState.configPayload = await api('/api/interactions/config', {
          method: 'PATCH',
          body: JSON.stringify(body),
        });
        $('#csConfigDialog').close();
        renderStorePolicies();
        renderCsKpis();
        toast('AI 客服与自动回复设置已保存');
      } catch (err) {
        toast(err.message, true);
      }
    };

    $('#translateMissingInteractions').onclick = async () => {
      const btn = $('#translateMissingInteractions');
      btn.disabled = true;
      btn.textContent = '批量翻译中…';
      try {
        const res = await api('/api/interactions/translate-missing', {
          method: 'POST',
          body: JSON.stringify({ limit: 80 }),
        });
        await loadInteractionsPage();
        const extra = res.remaining > 0 ? `，还有 ${res.remaining} 条待补全` : '';
        const msg = res.warning
          ? `已翻译 ${res.translated} 条（${res.warning}）`
          : res.translated > 0
            ? `已补全 ${res.translated} 条中文翻译与回复草稿${extra}`
            : '当前全部记录均已有中文翻译';
        toast(msg, Boolean(res.failed));
      } catch (err) {
        toast(err.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = '补全中文翻译';
      }
    };

    $('#syncInteractionsNow').onclick = async () => {
      const btn = $('#syncInteractionsNow');
      btn.disabled = true;
      btn.textContent = '抓取分类中…';
      try {
        const res = await api('/api/interactions/sync', {
          method: 'POST',
          body: JSON.stringify({ wait: true }),
        });
        await loadInteractionsPage();
        const note = res.ai_warning
          ? `抓取 ${res.fetched} 条（${res.ai_warning}）`
          : `完成：新增 ${res.fetched} 条，自动回复 ${res.auto_replied} 条，当前待定 ${res.pending_total} 条`;
        toast(note, Boolean(res.failed));
      } catch (err) {
        toast(err.message, true);
      } finally {
        btn.disabled = false;
        btn.textContent = '立即抓取并分类';
      }
    };

    $$('.cs-tab').forEach((tab) => {
      tab.onclick = () => {
        csState.status = tab.dataset.csStatus;
        $$('.cs-tab').forEach((el) => el.classList.toggle('active', el === tab));
        loadInteractionsList();
      };
    });

    $('#applyCsFilter').onclick = () => loadInteractionsList();
    $('#csAccountFilter').onchange = () => loadInteractionsList();
    $('#csTypeFilter').onchange = () => loadInteractionsList();
    $('#csCategoryFilter').onchange = () => loadInteractionsList();
  }

  window.loadInteractionsPage = loadInteractionsPage;
  window.updateInteractionsBadge = updateInteractionsBadge;
  document.addEventListener('DOMContentLoaded', bindInteractionsEvents);
})();
