// Loading, error and retry blocks.
import { escapeHtml } from '../format.js';
import { loaderHtml } from '../loader.js';

export function crmLoadingHtml(label, compact = false) {
  if (compact) return loaderHtml();
  return `<p class="ld-loading-status" role="status" aria-live="polite">${escapeHtml(label)}</p>${Array.from({ length: 4 }, () => `
    <div class="ld-row ld-skeleton" aria-hidden="true">
      <div class="ld-r1"><span class="ld-skeleton-block ld-skeleton-name"></span><span class="ld-skeleton-block ld-skeleton-date"></span></div>
      <div class="ld-r2"><span class="ld-skeleton-block ld-skeleton-badge"></span><span class="ld-skeleton-block ld-skeleton-badge"></span></div>
      <div class="ld-skeleton-lines"><span class="ld-skeleton-block"></span><span class="ld-skeleton-block"></span></div>
    </div>`).join('')}`;
}

// retryAttribute is a constant supplied by the renderer, never API data.
export function crmErrorHtml(message, retryAttribute) {
  return `<div class="error" role="alert">${escapeHtml(message)}</div><button type="button" class="btn ghost ld-more" ${retryAttribute}>Повторить</button>`;
}
