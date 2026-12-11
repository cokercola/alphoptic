async function loadDashboard() {
  const [data, signalsData] = await Promise.all([
    fetchSiteData(),
    fetch('data/signals.json').then(r => (r.ok ? r.json() : null)).catch(() => null),
  ]);

  setUpdatedAt(data.updated_at);
  const stats = data.summary;
  // When bill data is stale, "this week" and week-over-week deltas would
  // misdescribe old numbers - show the as-of date and no deltas instead.
  const stale = isDataStale(data.updated_at);
  const wow = stale ? {} : (stats.week_over_week || {});
  const billCaption = stale ? `as of ${formatDataDate(data.updated_at)}` : 'this week';

  // Industries flagged (30-day distinct-industry count from
  // signals.json) replaces the old bills.json-sourced "new signals
  // today" figure, which was actually counting classified bills this
  // run, not legislative signals. Falls back gracefully if
  // signals.json hasn't been regenerated with the new fields yet.
  const industriesFlagged = signalsData && signalsData.industries_flagged_month != null
    ? signalsData.industries_flagged_month
    : null;
  const industriesFlaggedDelta = signalsData && signalsData.industries_flagged_month_delta != null
    ? signalsData.industries_flagged_month_delta
    : null;

  document.getElementById('stat-row').innerHTML = `
    ${statCardHTML({
      href: '/bills/index.html',
      label: 'Bills tracked',
      value: stats.bills_tracked.toLocaleString(),
      delta: wow.bills_tracked,
      caption: billCaption,
    })}
    ${statCardHTML({
      href: '/bills/index.html?impact=high',
      label: 'High impact bills',
      value: stats.high_impact,
      valueColor: 'var(--orange)',
      delta: wow.high_impact,
      caption: billCaption,
    })}
    ${statCardHTML({
      href: '/#unusual-attention',
      label: 'Industries flagged',
      value: industriesFlagged != null ? industriesFlagged : '—',
      delta: industriesFlaggedDelta,
      caption: 'this month',
    })}
    ${statCardHTML({
      href: '/industries/index.html',
      label: 'Industries tracked',
      value: stats.industries_affected,
      delta: wow.industries_affected,
      caption: billCaption,
      tooltip: typeof industriesTaxonomyInfoIcon === 'function' ? industriesTaxonomyInfoIcon() : '',
    })}
  `;
  const hasTooltips = typeof infoIcon === 'function' && typeof TOOLTIP_TEXT !== 'undefined';

  renderCommunityHighlight('community-highlight', data, 3);

  // Top company exposures, precomputed by the pipeline (summary.watchlist_preview).
  const preview = Array.isArray(stats.watchlist_preview) ? stats.watchlist_preview : [];
  const watchlist = document.getElementById('watchlist');
  const signFor = (effect) => effect === 'negative' ? '-' : effect === 'positive' ? '+' : '±';
  watchlist.innerHTML = preview.slice(0, 6).map(c => `
    <div class="watch-row">
      <div>
        <div class="watch-ticker">${c.ticker}</div>
        <div class="watch-note">${c.industry || ''}</div>
      </div>
      <span class="exposure-pill ${c.effect || 'mixed'}">${signFor(c.effect)}${Math.abs(Number(c.exposure) || 0)} exposure</span>
    </div>
  `).join('') + '<div class="watchlist-footnote">Exposure scores how much a tracked bill could affect this company if passed — green means the bill would likely help it, red means it would likely hurt it, amber means the effect could cut either way. It\'s a legislative-impact estimate, not a stock price prediction.</div>';
  if (hasTooltips) initInfoTooltips();
}

function statCardHTML({ href, label, value, valueColor, delta, caption, tooltip }) {
  const deltaHTML = (delta === null || delta === undefined)
    ? ''
    : `<span class="stat-delta ${delta > 0 ? 'up' : delta < 0 ? 'down' : 'flat'}">${delta > 0 ? '+' : delta < 0 ? '' : '±'}${delta}</span>`;
  return `
    <a class="stat-card" href="${href}">
      <div class="label-row">
        <span class="label">${label}</span>
        ${tooltip || ''}
      </div>
      <div class="value-row">
        <span class="value"${valueColor ? ` style="color:${valueColor}"` : ''}>${value}</span>
        ${deltaHTML}
      </div>
      <div class="caption">${caption}</div>
    </a>
  `;
}

loadDashboard().catch(err => {
  console.error('Failed to load dashboard data:', err);
});
